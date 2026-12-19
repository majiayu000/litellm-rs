//! Prompt-length tiers shared by the database and runtime pricing service.

use super::LiteLLMModelInfo;

/// Split output and reasoning charges using the catalog row's provider contract.
pub(crate) fn completion_costs(
    pricing: &LiteLLMModelInfo,
    prompt_tokens: u32,
    completion_tokens: u32,
    reasoning_tokens: Option<u32>,
    output_rate: f64,
) -> (f64, f64) {
    let reasoning = reasoning_tokens.unwrap_or(0);
    if reasoning == 0 {
        return (f64::from(completion_tokens) * output_rate, 0.0);
    }
    // DashScope and its brand aliases include reasoning in completion_tokens.
    let provider = super::normalize_pricing_provider(&pricing.litellm_provider);
    let (ordinary, fallback) = match provider.as_str() {
        "dashscope" | "qwencloud" | "qwen_ai_platform" => {
            (completion_tokens.saturating_sub(reasoning), output_rate)
        }
        _ => (completion_tokens, 0.0),
    };
    let base = pricing
        .extra
        .get("output_cost_per_reasoning_token")
        .and_then(serde_json::Value::as_f64)
        .unwrap_or(fallback);
    let reasoning_rate = tiered_cost_per_token(
        pricing,
        base,
        "output_cost_per_reasoning_token_above_",
        prompt_tokens,
    );
    (
        f64::from(ordinary) * output_rate,
        f64::from(reasoning) * reasoning_rate,
    )
}

pub(crate) fn tiered_cost_per_token(
    pricing: &LiteLLMModelInfo,
    base_cost: f64,
    key_prefix: &str,
    prompt_tokens: u32,
) -> f64 {
    pricing
        .extra
        .iter()
        .filter_map(|(key, value)| {
            let suffix = key.strip_prefix(key_prefix)?;
            if suffix.contains("_above_") {
                return None;
            }
            let threshold = extract_tier_threshold(key)?;
            if prompt_tokens > threshold {
                value.as_f64().map(|cost| (threshold, cost))
            } else {
                None
            }
        })
        .max_by_key(|(threshold, _)| *threshold)
        .map(|(_, cost)| cost)
        .unwrap_or(base_cost)
}

/// Match plain thresholds only. Named service tiers such as `_tokens_batches`
/// must not compete with standard token rates.
pub(crate) fn extract_tier_threshold(key: &str) -> Option<u32> {
    let threshold = key.rsplit_once("_above_")?.1.strip_suffix("_tokens")?;
    if let Some(number) = threshold.strip_suffix('k') {
        number.parse::<u32>().ok()?.checked_mul(1000)
    } else {
        threshold.parse::<u32>().ok()
    }
}

#[cfg(test)]
mod tests {
    use super::extract_tier_threshold;

    #[test]
    fn completion_breakdown_follows_provider_contract() {
        for (provider, rate, expected) in [
            ("dashscope", None, (12.0, 8.0)),
            ("DashScope", Some(3.0), (12.0, 12.0)),
            ("qwencloud", Some(3.0), (12.0, 12.0)),
            ("qwen_ai_platform", Some(0.0), (12.0, 0.0)),
            ("Qwen-AI-Platform", Some(3.0), (12.0, 12.0)),
            ("other", Some(3.0), (20.0, 12.0)),
        ] {
            let pricing = serde_json::from_value(serde_json::json!({
                "litellm_provider": provider,
                "output_cost_per_reasoning_token": rate,
            }))
            .unwrap();
            assert_eq!(
                super::completion_costs(&pricing, 1, 10, Some(4), 2.0),
                expected
            );
        }
    }

    #[test]
    fn oversized_k_threshold_does_not_wrap_to_a_lower_tier() {
        assert_eq!(
            extract_tier_threshold("input_cost_per_token_above_4294967k_tokens"),
            Some(4_294_967_000)
        );
        assert_eq!(
            extract_tier_threshold("input_cost_per_token_above_4294968k_tokens"),
            None
        );
    }
}
