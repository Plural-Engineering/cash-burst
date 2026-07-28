use crate::model::{RequestFacts, Usage};
use serde::{Deserialize, Serialize};
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct MetricEvent {
    pub timestamp: i64,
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
impl MetricEvent {
    pub fn from_usage(f: &RequestFacts, u: Usage) -> Self {
        Self {
            timestamp: std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map_or(0, |d| d.as_secs() as i64),
            provider: format!("{:?}", f.provider),
            model: f.model.clone(),
            input_tokens: u.input_tokens,
            output_tokens: u.output_tokens,
            cache_read_tokens: u.cache_read_tokens,
            cache_write_tokens: u.cache_write_tokens,
            ..Self::default()
        }
    }
}
#[derive(Debug, Clone, Default)]
pub struct StatsFilter {
    pub provider: Option<String>,
    pub model: Option<String>,
    pub session: Option<String>,
}
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct StatsReport {
    pub schema_version: u8,
    pub event_count: usize,
    pub provider_reported_input_tokens: i64,
    pub estimated_avoided_tokens: i64,
    pub estimated_net_savings_micro_usd: i64,
}
