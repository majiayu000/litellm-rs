#![cfg(feature = "providers-extra")]

use litellm_rs::core::providers::azure::{AzureChatHandler, AzureConfig};
use serde_json::{Value, json};

fn response(usage: Value) -> Value {
    json!({
        "id": "synthetic-azure",
        "created": 1,
        "choices": [{
            "index": 0,
            "message": { "role": "assistant", "content": "offline fixture" },
            "finish_reason": "stop"
        }],
        "system_fingerprint": "fixture",
        "usage": usage
    })
}

#[test]
fn azure_unary_preserves_valid_optional_reasoning_usage_only() {
    // No API credentials, requests, provider execution or network needed:
    // exercise only the actual public unary response transformer.
    let handler = AzureChatHandler::new(
        AzureConfig::new().with_azure_endpoint("https://test.openai.azure.com".to_owned()),
    )
    .unwrap();

    let ordinary = json!({"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140});
    let cached = json!({
        "prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140,
        "prompt_tokens_details": {"cached_tokens": 30}
    });
    let zero_completion = json!({"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10});
    let wide = u64::from(u32::MAX) + 1;
    let wide_completion =
        json!({"prompt_tokens": 1, "completion_tokens": wide, "total_tokens": wide + 1});

    let cases = [
        (
            "positive",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": 7})),
            Some(7),
        ),
        (
            "explicit zero",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": 0})),
            Some(0),
        ),
        (
            "equal to completion",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": 40})),
            Some(40),
        ),
        (
            "with unrelated audio",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": 12, "audio_tokens": "ignored"})),
            Some(12),
        ),
        (
            "with cache",
            cached.clone(),
            Some(json!({"reasoning_tokens": 7})),
            Some(7),
        ),
        (
            "zero completion",
            zero_completion.clone(),
            Some(json!({"reasoning_tokens": 0})),
            Some(0),
        ),
        (
            "wide completion",
            wide_completion.clone(),
            Some(json!({"reasoning_tokens": u32::MAX})),
            Some(u32::MAX),
        ),
        ("absent details", ordinary.clone(), None, None),
        ("empty details", ordinary.clone(), Some(json!({})), None),
        ("null details", ordinary.clone(), Some(Value::Null), None),
        (
            "null count",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": null})),
            None,
        ),
        (
            "negative",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": -1})),
            None,
        ),
        (
            "fraction",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": 1.5})),
            None,
        ),
        (
            "float integer",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": 7.0})),
            None,
        ),
        (
            "string",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": "7"})),
            None,
        ),
        (
            "boolean",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": true})),
            None,
        ),
        (
            "array",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": [7]})),
            None,
        ),
        (
            "wrong details shape",
            ordinary.clone(),
            Some(json!([{"reasoning_tokens": 7}])),
            None,
        ),
        (
            "too many",
            ordinary.clone(),
            Some(json!({"reasoning_tokens": 41})),
            None,
        ),
        (
            "overflow",
            wide_completion.clone(),
            Some(json!({"reasoning_tokens": wide})),
            None,
        ),
        (
            "bad with cache",
            cached.clone(),
            Some(json!({"reasoning_tokens": 41})),
            None,
        ),
        (
            "bad with zero completion",
            zero_completion,
            Some(json!({"reasoning_tokens": 1})),
            None,
        ),
    ];

    let mut mismatches = Vec::new();
    for (label, base, details, expected) in cases {
        let reference = handler
            .transform_response(response(base.clone()), "fixture-model")
            .unwrap();
        assert!(reference.usage.is_some(), "{label}: base usage is valid");
        let mut payload = base;
        if let Some(details) = details {
            payload["completion_tokens_details"] = details;
        }
        let actual = handler
            .transform_response(response(payload), "fixture-model")
            .unwrap();
        let usage = actual
            .usage
            .as_ref()
            .expect("optional details must not erase base usage");
        assert!(usage.thinking_usage.is_none(), "{label}");
        assert!(usage.cost.is_none(), "{label}");
        let mut expected_json = serde_json::to_value(reference).unwrap();
        if let Some(tokens) = expected {
            expected_json["usage"]["completion_tokens_details"] =
                json!({"reasoning_tokens": tokens, "audio_tokens": null});
        }
        if usage.thinking_tokens() != expected
            || serde_json::to_value(actual).unwrap() != expected_json
        {
            mismatches.push(label);
        }
    }

    // The strict trust checks remain authoritative, even with valid detail.
    for invalid in [
        json!({"prompt_tokens":100, "completion_tokens":40, "total_tokens":139}),
        json!({"prompt_tokens":100, "completion_tokens":40, "total_tokens":140,
               "prompt_tokens_details":{"cached_tokens":101}}),
        json!({"prompt_tokens":100, "completion_tokens":"40", "total_tokens":140}),
        json!({"prompt_tokens":0, "completion_tokens":0, "total_tokens":0}),
    ] {
        let mut payload = invalid.clone();
        payload["completion_tokens_details"] = json!({"reasoning_tokens": 7});
        let reference = handler
            .transform_response(response(invalid), "fixture-model")
            .unwrap();
        let actual = handler
            .transform_response(response(payload), "fixture-model")
            .unwrap();
        assert!(actual.usage.is_none());
        assert_eq!(
            serde_json::to_value(actual).unwrap(),
            serde_json::to_value(reference).unwrap()
        );
    }
    assert!(
        mismatches.is_empty(),
        "reasoning metadata mismatches: {mismatches:?}"
    );
}
