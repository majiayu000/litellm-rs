//! Tests for metrics module

#[cfg(test)]
use super::collector::MetricsCollector;
use super::helpers::{calculate_average, calculate_percentile};
use crate::config::models::monitoring::MonitoringConfig;
use std::collections::VecDeque;

#[tokio::test]
async fn cache_rates_reflect_observed_requests() {
    let collector = MetricsCollector::new(&MonitoringConfig::default())
        .await
        .unwrap();
    let rates = || async {
        let metrics = collector.get_performance_metrics().await.unwrap();
        (metrics.cache_hit_rate, metrics.cache_miss_rate)
    };
    assert_eq!(rates().await, (0.0, 0.0));
    collector.record_cache_miss().await.unwrap();
    assert_eq!(rates().await, (0.0, 100.0));
    collector.record_cache_hit().await.unwrap();
    assert_eq!(rates().await, (50.0, 50.0));

    {
        let mut storage = collector.storage.write();
        storage.performance.cache_hits = u64::MAX;
        storage.performance.cache_misses = u64::MAX;
    }
    assert_eq!(rates().await, (50.0, 50.0));
}

#[test]
fn test_calculate_percentile() {
    let values = vec![1.0, 2.0, 3.0, 4.0, 5.0];
    assert_eq!(calculate_percentile(&values, 0.5), 3.0); // 50th percentile
    assert_eq!(calculate_percentile(&values, 0.95), 4.8); // 95th percentile (interpolated)
    assert_eq!(calculate_percentile(&values, 1.0), 5.0); // 100th percentile
    assert_eq!(calculate_percentile(&[], 0.5), 0.0); // empty array
}

#[test]
fn test_calculate_average() {
    let values: VecDeque<f64> = vec![1.0, 2.0, 3.0, 4.0, 5.0].into();
    assert_eq!(calculate_average(&values), 3.0);
    assert_eq!(calculate_average(&VecDeque::new()), 0.0);
}

#[tokio::test]
async fn test_metrics_collector_creation() {
    let config = MonitoringConfig::default();

    let collector = MetricsCollector::new(&config).await.unwrap();
    assert!(!collector.is_active());
}
