//! In-process checks of production health routes and their auth policy.
use super::HttpServer;
use crate::Config;
use crate::config::models::provider::ProviderConfig;
use crate::core::models::{ApiKey, Metadata, UsageStats};
use crate::core::net::ProviderEndpointAccess;
use crate::core::router::HealthStatus;
use crate::utils::auth::crypto::keys::{extract_api_key_prefix, hash_api_key};
use actix_web::{http::StatusCode, test, web};
use serde_json::Value;

const VALID_KEY: &str = "gw-health-alias-synthetic-key";
const INVALID_KEY: &str = "gw-health-alias-invalid-key";

#[tokio::test]
async fn health_aliases_match_canonical_routes_and_credentials() {
    let tmp = tempfile::tempdir().expect("isolated synthetic storage");
    let files = tmp.path().join("files");
    let mut config = Config::default();
    config.gateway.auth.enable_api_key = true;
    config.gateway.auth.enable_jwt = false;
    config.gateway.auth.allow_anonymous = false;
    config.gateway.storage.database.enabled = false;
    config.gateway.storage.database.url.clear();
    config.gateway.storage.redis.enabled = false;
    config.gateway.storage.files.local_path = Some(files.to_string_lossy().into_owned());
    config.gateway.storage.request_ledger.enabled = false;
    config.gateway.enterprise.audit_logging = false;
    config.gateway.rate_limit.enabled = false;
    config.gateway.monitoring.metrics.enabled = false;
    config.gateway.router.load_balancer.health_check_enabled = false;
    config.gateway.pricing.source = Some("config/model_prices_extended.json".to_string());
    config.gateway.providers = vec![ProviderConfig {
        name: "health-alias-fixture".to_string(),
        provider_type: "openai".to_string(),
        api_key: "sk-test-local-fixture".to_string(),
        base_url: Some("http://127.0.0.1:9/v1".to_string()),
        endpoint_access: ProviderEndpointAccess::PrivateNetwork,
        models: vec!["gpt-4".to_string()],
        ..ProviderConfig::default()
    }];

    let server = HttpServer::new(&config).await.expect("synthetic state");
    let state = server.state().clone();
    state.storage.migrate().await.expect("in-memory migrations");
    state
        .storage
        .database
        .create_api_key(&ApiKey {
            metadata: Metadata::new(),
            name: "health-alias-only".to_string(),
            key_hash: hash_api_key(VALID_KEY, None),
            key_prefix: extract_api_key_prefix(VALID_KEY),
            user_id: None,
            team_id: None,
            permissions: Vec::new(),
            rate_limits: None,
            expires_at: None,
            is_active: true,
            last_used_at: None,
            usage_stats: UsageStats::default(),
        })
        .await
        .expect("synthetic API key");
    let deployment = state
        .unified_router()
        .get_deployment("health-alias-fixture-gpt-4")
        .expect("synthetic deployment");
    // Mark fixture probe evidence directly; no provider HTTP request or model
    // operation is made. Active probing was disabled above.
    assert!(deployment.publish_probe_health(HealthStatus::Healthy));

    let app = test::init_service(HttpServer::create_app(web::Data::new(state))).await;
    let get = |uri: &str, key: Option<&str>| {
        let mut req = test::TestRequest::get().uri(uri);
        if let Some(value) = key {
            req = req.insert_header(("x-api-key", value));
        }
        req.to_request()
    };
    let canonical_body = |mut body: Value| {
        let data = body["data"].as_object_mut().expect("health response data");
        assert!(data.remove("timestamp").is_some_and(|t| t.is_string()));
        body
    };
    let mut missing_aliases = Vec::new();
    for storage_healthy in [true, false] {
        if !storage_healthy {
            std::fs::remove_dir_all(&files).expect("remove only fixture storage");
        }
        for key in [None, Some(INVALID_KEY), Some(VALID_KEY)] {
            // Liveness ignores supplied credentials, exactly like /health.
            let expected = test::call_service(&app, get("/health", key)).await;
            assert_eq!(expected.status(), StatusCode::OK);
            let body = canonical_body(test::read_body_json(expected).await);
            assert_eq!(body["success"], true);
            assert_eq!(body["data"]["status"], "alive");
            for alias in ["/health/liveness", "/health/liveliness"] {
                let actual = test::call_service(&app, get(alias, key)).await;
                if actual.status() != StatusCode::OK {
                    missing_aliases.push(format!(
                        "{alias}, supplied-key {}: {}",
                        key.is_some(),
                        actual.status()
                    ));
                } else {
                    assert_eq!(canonical_body(test::read_body_json(actual).await), body);
                }
            }

            // Readiness authenticates when a header is supplied, but public
            // probes omit component details (and redact failure reasons).
            let expected = test::call_service(&app, get("/health/ready", key)).await;
            let actual = test::call_service(&app, get("/health/readiness", key)).await;
            if key == Some(INVALID_KEY) {
                assert_eq!(expected.status(), StatusCode::UNAUTHORIZED);
                if actual.status() != StatusCode::UNAUTHORIZED {
                    missing_aliases.push(format!("readiness, invalid key: {}", actual.status()));
                }
                continue;
            }
            let status = if storage_healthy {
                StatusCode::OK
            } else {
                StatusCode::SERVICE_UNAVAILABLE
            };
            assert_eq!(expected.status(), status);
            let body = canonical_body(test::read_body_json(expected).await);
            if actual.status() != status {
                missing_aliases.push(format!(
                    "readiness, storage_healthy={storage_healthy}, supplied-key {}: {}",
                    key.is_some(),
                    actual.status()
                ));
            } else {
                assert_eq!(canonical_body(test::read_body_json(actual).await), body);
            }
            assert_eq!(body["success"], true);
            assert_eq!(body["data"]["ready"], storage_healthy);
            if key.is_none() {
                let reason = if storage_healthy { "ok" } else { "not ready" };
                assert_eq!(body["data"]["reason"], reason);
                assert!(body["data"].get("storage").is_none());
                assert!(body["data"].get("providers").is_none());
            } else {
                let reason = if storage_healthy {
                    "ok"
                } else {
                    "storage unhealthy"
                };
                assert_eq!(body["data"]["reason"], reason);
                assert_eq!(body["data"]["storage"]["overall"], storage_healthy);
                assert_eq!(body["data"]["providers"]["aggregate"], "healthy");
            }
        }
    }

    // No broader health-path exemption: diagnostic and unknown nearby
    // paths still require authentication; none becomes a health alias.
    for path in [
        "/health/detailed",
        "/health/readiness-extra",
        "/health/liveness/",
        "/health/liveliness/private",
        "/health/other",
    ] {
        let response = test::call_service(&app, get(path, None)).await;
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED, "{path}");
    }
    for path in [
        "/health/readiness-extra",
        "/health/liveness/",
        "/health/liveliness/private",
        "/health/other",
    ] {
        let response = test::call_service(&app, get(path, Some(VALID_KEY))).await;
        assert_eq!(response.status(), StatusCode::NOT_FOUND, "{path}");
    }
    for alias in [
        "/health/liveness",
        "/health/liveliness",
        "/health/readiness",
    ] {
        let response =
            test::call_service(&app, test::TestRequest::post().uri(alias).to_request()).await;
        assert!(
            !response.status().is_success(),
            "{alias}: POST must not serve a health check"
        );
    }
    assert!(
        missing_aliases.is_empty(),
        "health alias mismatches: {missing_aliases:?}"
    );
}
