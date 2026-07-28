use cash_burst::store::{
    Store,
    metrics::{MetricEvent, StatsFilter},
};
#[test]
fn sqlite_records_integer_metrics() {
    let s = Store::memory();
    s.record_usage(MetricEvent {
        input_tokens: 7,
        estimated_avoided_tokens: 4,
        estimated_net_savings_micro_usd: 3,
        ..Default::default()
    })
    .unwrap();
    let r = s.stats(StatsFilter::default()).unwrap();
    assert_eq!((r.event_count, r.provider_reported_input_tokens), (1, 7));
}
