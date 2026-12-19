//! Prompt-length tiers shared by the database and runtime pricing service.

use super::LiteLLMModelInfo;

pub(crate) fn reasoning_cost(
    pricing: &LiteLLMModelInfo,
    prompt_tokens: u32,
    reasoning_tokens: Option<u32>,
) -> f64 {
    let Some(tokens) = reasoning_tokens else {
        return 0.0;
    };
    let base = pricing
        .extra
        .get("output_cost_per_reasoning_token")
        .and_then(serde_json::Value::as_f64)
        .unwrap_or(0.0);
    f64::from(tokens)
        * tiered_cost_per_token(
            pricing,
            base,
            "output_cost_per_reasoning_token_above_",
            prompt_tokens,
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
