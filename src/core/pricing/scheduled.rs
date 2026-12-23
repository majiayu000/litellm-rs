//! Announced price changes declared on a catalog row (`scheduled_pricing`).
//!
//! The row's own prices are the ones in force before the first step. Following
//! upstream LiteLLM, every step whose `effective_at` has passed replaces the
//! prices it names, oldest first, so a later step wins and a price it does not
//! name keeps its previous value. A `null` price removes that price.

use std::borrow::Cow;
use std::sync::LazyLock;

use chrono::{DateTime, Utc};
use regex::Regex;
use serde_json::Value;

use super::LiteLLMModelInfo;
use super::time_of_use::TIME_OF_USE_PRICING_KEY;

pub(crate) const SCHEDULED_PRICING_KEY: &str = "scheduled_pricing";

/// Scalar price names upstream accepts in a step, so that a misspelled price is
/// rejected instead of being stored under a name nothing reads.
static PRICE_KEY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"^(",
        r"input_cost_per_((audio_|image_|video_)?token|character|image|pixel|query|request|second|text_message|audio_per_second|video_per_second(_above_\d+s_interval)?)",
        r"|output_cost_per_((audio_|image_|video_|reasoning_)?token|character|image(_\d+(\.\d+)?K?)?|pixel|second(_\d+[pk])?|video|video_per_second|billable_unit)",
        r"|cache_read_input_(audio_|image_|video_)?token_cost",
        r"|explicit_cache_read_input_token_cost",
        r"|cache_creation_input_(audio_|image_|video_)?token_cost(_above_1hr|_above_12hr)?",
        r"|annotation_cost_per_page|citation_cost_per_token|code_interpreter_cost_per_session",
        r"|google_maps_grounding_cost_per_query|ocr_cost_per_credit|ocr_cost_per_page|cost_per_second",
        r"|browser_open_cost_per_request|cost_per_additional_result",
        r")(_above_\d+k?_tokens)?(_(priority|flex|ultrafast|balanced|batches|decisions))?$",
    ))
    .expect("scheduled price key pattern should compile")
});

struct PriceStep<'a> {
    effective_at: DateTime<Utc>,
    prices: Vec<(&'a str, &'a Value)>,
}

/// Validate an optional price schedule without selecting a price.
pub(crate) fn validate_scheduled_pricing(model_info: &LiteLLMModelInfo) -> Result<(), String> {
    price_steps(model_info).map(|_| ())
}

/// Return the row with every price change due at `at` applied.
pub(crate) fn scheduled_model_info_at(
    model_info: &LiteLLMModelInfo,
    at: DateTime<Utc>,
) -> Result<Cow<'_, LiteLLMModelInfo>, String> {
    let mut effective = Cow::Borrowed(model_info);
    for step in price_steps(model_info)? {
        if step.effective_at > at {
            break;
        }
        let row = effective.to_mut();
        for (key, price) in step.prices {
            set_price(row, key, price);
        }
    }
    Ok(effective)
}

/// Return the instant of the row's first announced price change, if any.
pub(crate) fn first_price_change(
    model_info: &LiteLLMModelInfo,
) -> Result<Option<DateTime<Utc>>, String> {
    Ok(price_steps(model_info)?
        .first()
        .map(|step| step.effective_at))
}

fn set_price(row: &mut LiteLLMModelInfo, key: &str, price: &Value) {
    match key {
        "input_cost_per_token" => row.input_cost_per_token = price.as_f64(),
        "output_cost_per_token" => row.output_cost_per_token = price.as_f64(),
        "input_cost_per_character" => row.input_cost_per_character = price.as_f64(),
        "output_cost_per_character" => row.output_cost_per_character = price.as_f64(),
        "cost_per_second" => row.cost_per_second = price.as_f64(),
        _ if price.is_null() => {
            row.extra.remove(key);
        }
        _ => {
            row.extra.insert(key.to_string(), price.clone());
        }
    }
}

/// Parse every step, oldest first. Steps sharing an instant keep their order.
fn price_steps(model_info: &LiteLLMModelInfo) -> Result<Vec<PriceStep<'_>>, String> {
    let Some(value) = model_info.extra.get(SCHEDULED_PRICING_KEY) else {
        return Ok(Vec::new());
    };
    let mut steps = value
        .as_array()
        .ok_or_else(|| format!("{SCHEDULED_PRICING_KEY} must be an array"))?
        .iter()
        .enumerate()
        .map(|(index, step)| {
            parse_step(step)
                .map_err(|message| format!("invalid {SCHEDULED_PRICING_KEY}[{index}]: {message}"))
        })
        .collect::<Result<Vec<_>, _>>()?;

    // Peak windows replace these rates, so a step could never take effect there.
    if model_info.extra.contains_key(TIME_OF_USE_PRICING_KEY)
        && let Some((key, _)) = steps.iter().flat_map(|step| &step.prices).find(|(key, _)| {
            matches!(
                *key,
                "input_cost_per_token" | "output_cost_per_token" | "cache_read_input_token_cost"
            )
        })
    {
        return Err(format!(
            "{SCHEDULED_PRICING_KEY} cannot change {key} on a row with {TIME_OF_USE_PRICING_KEY}"
        ));
    }

    steps.sort_by_key(|step| step.effective_at);
    Ok(steps)
}

fn parse_step(step: &Value) -> Result<PriceStep<'_>, String> {
    let fields = step.as_object().ok_or("step must be an object")?;
    let written = fields
        .get("effective_at")
        .and_then(Value::as_str)
        .ok_or("effective_at must be a string")?;
    let effective_at = DateTime::parse_from_rfc3339(written)
        .map_err(|error| {
            format!("effective_at {written:?} must be a timestamp with Z or a UTC offset: {error}")
        })?
        .with_timezone(&Utc);
    if fields
        .get("source")
        .is_some_and(|source| !source.is_string())
    {
        return Err("source must be a string".to_string());
    }

    let prices = fields
        .iter()
        .filter(|(key, _)| !matches!(key.as_str(), "effective_at" | "source"))
        .map(|(key, price)| {
            validate_price(key, price)?;
            Ok((key.as_str(), price))
        })
        .collect::<Result<Vec<_>, String>>()?;
    if prices.is_empty() {
        return Err("step must change at least one price".to_string());
    }
    Ok(PriceStep {
        effective_at,
        prices,
    })
}

fn validate_price(key: &str, price: &Value) -> Result<(), String> {
    let is_rate = |value: &Value| value.as_f64().is_some_and(|rate| rate >= 0.0);
    let is_valid = match key {
        "search_context_cost_per_query" | "web_search_tool_cost_per_query" => {
            price.as_object().is_some_and(|sizes| {
                !sizes.is_empty()
                    && sizes.iter().all(|(size, rate)| {
                        matches!(
                            size.as_str(),
                            "search_context_size_low"
                                | "search_context_size_medium"
                                | "search_context_size_high"
                        ) && is_rate(rate)
                    })
            })
        }
        _ if PRICE_KEY.is_match(key) => is_rate(price),
        _ => return Err(format!("unsupported field {key}")),
    };
    if is_valid || price.is_null() {
        Ok(())
    } else {
        Err(format!("{key} must be a non-negative price or null"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::TimeZone;
    use serde_json::json;

    fn model_info(schedule: Value) -> LiteLLMModelInfo {
        serde_json::from_value(json!({
            "litellm_provider": "test",
            "mode": "chat",
            "input_cost_per_token": 1.0,
            "output_cost_per_token": 2.0,
            "cache_read_input_token_cost": 0.1,
            "input_cost_per_token_priority": 3.0,
            "scheduled_pricing": schedule,
        }))
        .unwrap()
    }

    fn at(hour: u32, minute: u32, second: u32) -> DateTime<Utc> {
        Utc.with_ymd_and_hms(2027, 1, 1, hour, minute, second)
            .unwrap()
    }

    #[test]
    fn applies_every_price_in_a_step_from_its_instant_on() {
        let info = model_info(json!([{
            "effective_at": "2027-01-01T00:00:00-08:00",
            "source": "https://example.com/pricing",
            "input_cost_per_token": 10.0,
            "output_cost_per_token": 20.0,
            "cache_read_input_token_cost": 0.5,
            "input_cost_per_token_priority": null,
        }]));

        let before = scheduled_model_info_at(&info, at(7, 59, 59)).unwrap();
        assert!(matches!(before, Cow::Borrowed(_)));
        assert_eq!(before.input_cost_per_token, Some(1.0));

        for time in [at(8, 0, 0), at(8, 0, 1)] {
            let after = scheduled_model_info_at(&info, time).unwrap();
            assert_eq!(after.input_cost_per_token, Some(10.0));
            assert_eq!(after.output_cost_per_token, Some(20.0));
            assert_eq!(after.extra["cache_read_input_token_cost"], json!(0.5));
            assert!(!after.extra.contains_key("input_cost_per_token_priority"));
            assert!(!after.extra.contains_key("source"));
        }
    }

    #[test]
    fn later_steps_win_and_keep_prices_they_do_not_name() {
        let info = model_info(json!([
            {"effective_at": "2027-01-01T12:00:00Z", "input_cost_per_token": 30.0},
            {
                "effective_at": "2027-01-01T06:00:00Z",
                "input_cost_per_token": 10.0,
                "output_cost_per_token": 20.0
            },
        ]));

        for (time, input, output) in [
            (at(5, 59, 59), 1.0, 2.0),
            (at(6, 0, 0), 10.0, 20.0),
            (at(11, 59, 59), 10.0, 20.0),
            (at(12, 0, 0), 30.0, 20.0),
        ] {
            let effective = scheduled_model_info_at(&info, time).unwrap();
            assert_eq!(effective.input_cost_per_token, Some(input), "{time}");
            assert_eq!(effective.output_cost_per_token, Some(output), "{time}");
        }
        assert_eq!(first_price_change(&info).unwrap(), Some(at(6, 0, 0)));
    }

    #[test]
    fn a_row_without_a_schedule_never_changes() {
        let mut info = model_info(json!([]));
        info.extra.remove(SCHEDULED_PRICING_KEY);
        for time in [DateTime::<Utc>::MIN_UTC, DateTime::<Utc>::MAX_UTC] {
            assert!(matches!(
                scheduled_model_info_at(&info, time).unwrap(),
                Cow::Borrowed(_)
            ));
        }
        assert_eq!(first_price_change(&info).unwrap(), None);
    }

    #[test]
    fn rejects_malformed_schedules() {
        let step = |key: &str, value: Value| {
            let mut step = json!({
                "effective_at": "2027-01-01T00:00:00Z",
                "input_cost_per_token": 1.0,
            });
            step[key] = value;
            json!([step])
        };
        for (schedule, expected) in [
            (json!({}), "must be an array"),
            (json!(null), "must be an array"),
            (json!(["2027-01-01T00:00:00Z"]), "must be an object"),
            (json!([{"input_cost_per_token": 1.0}]), "effective_at"),
            (step("effective_at", json!(1_798_761_600)), "effective_at"),
            (step("effective_at", json!("2027-01-01")), "effective_at"),
            (
                step("effective_at", json!("2027-01-01T00:00:00")),
                "effective_at",
            ),
            (
                step("effective_at", json!("2027-02-30T00:00:00Z")),
                "effective_at",
            ),
            (step("source", json!(1)), "source"),
            (step("input_cost_per_token", json!(-1.0)), "non-negative"),
            (step("input_cost_per_token", json!("1.0")), "non-negative"),
            (step("input_cost_per_token", json!(true)), "non-negative"),
            (step("input_cost_per_tokne", json!(1.0)), "unsupported"),
            (step("max_tokens", json!(5)), "unsupported"),
            (step("tiered_pricing", json!([])), "unsupported"),
            (
                step(
                    "search_context_cost_per_query",
                    json!({"search_context_size_huge": 1.0}),
                ),
                "search_context_cost_per_query",
            ),
            (
                json!([{"effective_at": "2027-01-01T00:00:00Z", "source": "x"}]),
                "at least one price",
            ),
        ] {
            let info = model_info(schedule.clone());
            let error = validate_scheduled_pricing(&info).unwrap_err();
            assert!(error.contains(SCHEDULED_PRICING_KEY), "{schedule}: {error}");
            assert!(error.contains(expected), "{schedule}: {error}");
            assert!(scheduled_model_info_at(&info, at(0, 0, 0)).is_err());
        }
    }

    #[test]
    fn rejects_a_step_that_peak_windows_would_override() {
        let mut info = model_info(json!([{
            "effective_at": "2027-01-01T00:00:00Z",
            "output_cost_per_token": 4.0,
        }]));
        assert!(validate_scheduled_pricing(&info).is_ok());
        info.extra
            .insert(TIME_OF_USE_PRICING_KEY.to_string(), json!({}));
        let error = validate_scheduled_pricing(&info).unwrap_err();
        assert!(error.contains(TIME_OF_USE_PRICING_KEY), "{error}");
    }
    #[test]
    fn catalog_parsing_rejects_a_malformed_step() {
        for (effective_at, is_valid) in [("2027-01-01T00:00:00Z", true), ("2027-01-01", false)] {
            let content = json!({"dated-model": {
                "litellm_provider": "test",
                "scheduled_pricing": [
                    {"effective_at": effective_at, "input_cost_per_token": 1.0}
                ],
            }})
            .to_string();
            match crate::core::pricing::parse_litellm_pricing_json(&content) {
                Ok(_) => assert!(is_valid, "{effective_at}"),
                Err(error) => {
                    assert!(!is_valid, "{error}");
                    assert!(error.to_string().contains("dated-model"), "{error}");
                    assert!(error.to_string().contains(SCHEDULED_PRICING_KEY), "{error}");
                }
            }
        }
    }

    #[test]
    fn database_and_cost_adapters_follow_the_schedule() {
        let model = "gemini/gemini-3.7-flash";
        let usage = crate::core::pricing::Usage::new(1_000, 1_000);
        for (time, expected) in [(at(7, 59, 59), 0.0045), (at(8, 0, 0), 0.009)] {
            let database = crate::core::pricing::get_pricing_db();
            let cost = database.calculate_at(model, &usage, time);
            assert!((cost - expected).abs() < 1e-12, "{time}: {cost}");

            let pricing =
                crate::core::cost::calculator::get_model_pricing_at(model, "gemini", time).unwrap();
            let per_1k = pricing.input_cost_per_1k_tokens + pricing.output_cost_per_1k_tokens;
            assert!((per_1k - expected).abs() < 1e-12, "{time}: {per_1k}");
        }
    }
}
