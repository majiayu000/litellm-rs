use super::{LiteLLMModelInfo, PricingService, PricingUsage};
use chrono::{DateTime, TimeZone, Utc};
use serde_json::json;

fn utc(year: i32, month: u32, day: u32, hour: u32, minute: u32, second: u32) -> DateTime<Utc> {
    Utc.with_ymd_and_hms(year, month, day, hour, minute, second)
        .unwrap()
}

fn scheduled_row() -> LiteLLMModelInfo {
    serde_json::from_value(json!({
        "litellm_provider": "test",
        "mode": "chat",
        "input_cost_per_token": 0.001,
        "output_cost_per_token": 0.002,
        "scheduled_pricing": [{
            "effective_at": "2030-01-01T00:00:00Z",
            "input_cost_per_token": 0.01,
            "output_cost_per_token": 0.02,
        }],
    }))
    .unwrap()
}

#[test]
fn provider_lookup_applies_each_step_of_a_video_schedule() {
    // Upstream folds expired promotions into the base rate on catalog refresh.
    // Pin both transitions here and check the live catalog separately below.
    let rates = [
        ("output_cost_per_second", [0.06, 0.09, 0.12]),
        ("output_cost_per_second_720p", [0.06, 0.09, 0.12]),
        ("output_cost_per_second_1080p", [0.11, 0.165, 0.22]),
        ("output_cost_per_second_2k", [0.14, 0.21, 0.28]),
        ("output_cost_per_second_4k", [0.205, 0.3075, 0.41]),
    ];
    let mut row = json!({
        "litellm_provider": "fal_ai",
        "mode": "video_generation",
        "scheduled_pricing": [
            {"effective_at": "2026-12-23T08:00:00Z"},
            {"effective_at": "2027-01-06T08:00:00Z"},
        ],
    });
    for (key, [base, first, second]) in rates {
        row[key] = json!(base);
        row["scheduled_pricing"][0][key] = json!(first);
        row["scheduled_pricing"][1][key] = json!(second);
    }
    let service = PricingService::new(None);
    let model = "fal_ai/test-video";
    service.add_custom_model(model.into(), serde_json::from_value(row).unwrap());

    for (time, tier) in [
        (utc(2026, 12, 23, 7, 59, 59), 0),
        (utc(2026, 12, 23, 8, 0, 0), 1),
        (utc(2027, 1, 6, 7, 59, 59), 1),
        (utc(2027, 1, 6, 8, 0, 0), 2),
    ] {
        let (_, effective) = service
            .get_model_info_for_provider_at("fal_ai", model, time)
            .unwrap();
        for (key, prices) in rates {
            assert_eq!(effective.extra[key], json!(prices[tier]), "{key} at {time}");
        }
    }
}

#[test]
fn every_embedded_schedule_reaches_the_effective_row() {
    let service = PricingService::with_embedded_default().unwrap();
    let models = crate::core::pricing::embedded_default_pricing_models().unwrap();
    let mut scheduled = 0;
    for (model, info) in &models {
        let Some(steps) = info.extra.get("scheduled_pricing") else {
            continue;
        };
        scheduled += 1;
        let (_, effective) = service
            .get_model_info_for_provider_at(&info.litellm_provider, model, DateTime::<Utc>::MAX_UTC)
            .unwrap_or_else(|| panic!("{model} should resolve"));
        let effective = serde_json::to_value(effective).unwrap();
        let last = steps.as_array().unwrap().last().unwrap();
        for (key, price) in last.as_object().unwrap() {
            if !matches!(key.as_str(), "effective_at" | "source") {
                // Compare values: a price may be spelled 2e-6 or 2e-06.
                assert_eq!(effective[key].as_f64(), price.as_f64(), "{model} {key}");
            }
        }
    }
    assert!(scheduled > 0);
}

#[test]
fn a_snapshot_keeps_the_prices_of_the_request_time() {
    let service = PricingService::new(None);
    service.add_custom_model("model".to_string(), scheduled_row());
    let usage = PricingUsage::new(100, 100);

    for (requested_at, expected) in [
        (utc(2029, 12, 31, 23, 59, 59), 0.3),
        (utc(2030, 1, 1, 0, 0, 0), 3.0),
        (utc(2030, 1, 1, 0, 0, 1), 3.0),
    ] {
        let snapshot = service.snapshot_at(requested_at);
        let reserved = snapshot
            .estimate_loaded_completion_cost_for_provider("test", "model", 100, Some(100))
            .unwrap()
            .max_cost;
        let used = snapshot
            .calculate_loaded_usage_cost_for_provider("test", "model", &usage)
            .unwrap()
            .total_cost;
        let settled = snapshot
            .calculate_loaded_settlement_cost_for_provider("test", "model", &usage)
            .unwrap()
            .total_cost;
        for cost in [reserved, used, settled] {
            assert!((cost - expected).abs() < 1e-12, "{requested_at}: {cost}");
        }
    }
}

#[test]
fn a_malformed_schedule_is_never_priced_at_the_base_rate() {
    let service = PricingService::new(None);
    let mut row = scheduled_row();
    row.extra.insert(
        "scheduled_pricing".into(),
        json!([{"effective_at": "soon"}]),
    );
    service.add_custom_model("model".to_string(), row);

    assert!(service.get_cost_per_token("model").is_none());
    assert!(
        service
            .calculate_loaded_usage_cost_for_provider("test", "model", &PricingUsage::new(1, 1))
            .is_err()
    );
}
