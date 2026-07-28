#[derive(Debug, Clone, Default)]
pub struct MetricEvent {
    pub provider: String,
    pub model: String,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cache_read_tokens: i64,
    pub cache_write_tokens: i64,
    pub estimated_avoided_tokens: i64,
    pub checkpoint_cost_micro_usd: i64,
    pub estimated_net_savings_micro_usd: i64,
}
#[derive(Debug, Clone, Default)]
pub struct StatsReport {
    pub schema_version: u8,
    pub event_count: usize,
    pub provider_reported_input_tokens: i64,
    pub estimated_avoided_tokens: i64,
    pub estimated_net_savings_micro_usd: i64,
}
pub fn rollup(events: &[MetricEvent]) -> StatsReport {
    StatsReport {
        schema_version: 1,
        event_count: events.len(),
        provider_reported_input_tokens: events.iter().map(|e| e.input_tokens).sum(),
        estimated_avoided_tokens: events.iter().map(|e| e.estimated_avoided_tokens).sum(),
        estimated_net_savings_micro_usd: events
            .iter()
            .map(|e| e.estimated_net_savings_micro_usd)
            .sum(),
    }
}
