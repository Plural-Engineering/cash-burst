use crate::model::{RequestFacts, Usage};
use serde::{Deserialize, Serialize};

/// A compact, privacy-safe accounting record. `session_id` is hashed before it
/// reaches SQLite and is never returned by reporting APIs.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct MetricEvent {
    pub timestamp: i64,
    pub session_id: Option<String>,
    pub provider: String,
    pub model: String,
    pub event_kind: String,
    pub outcome: String,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cache_read_tokens: i64,
    pub cache_write_tokens: i64,
    pub estimated_uncompacted_input_tokens: i64,
    pub estimated_forwarded_input_tokens: i64,
    pub estimated_avoided_tokens: i64,
    pub checkpoint_cost_micro_usd: i64,
    pub estimated_gross_savings_micro_usd: i64,
    pub estimated_net_savings_micro_usd: i64,
    pub counting_method: String,
    pub pricing_profile_version: String,
}

impl MetricEvent {
    pub fn from_usage(f: &RequestFacts, u: Usage) -> Self {
        Self {
            timestamp: std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map_or(0, |d| d.as_secs() as i64),
            session_id: Some(f.session_id.clone()),
            provider: format!("{:?}", f.provider),
            model: f.model.clone(),
            event_kind: "request".into(),
            outcome: "success".into(),
            input_tokens: u.input_tokens,
            output_tokens: u.output_tokens,
            cache_read_tokens: u.cache_read_tokens,
            cache_write_tokens: u.cache_write_tokens,
            counting_method: "provider_reported".into(),
            pricing_profile_version: "unknown".into(),
            ..Self::default()
        }
    }

    pub(crate) fn normalized(mut self) -> Result<Self, String> {
        if [
            self.input_tokens,
            self.output_tokens,
            self.cache_read_tokens,
            self.cache_write_tokens,
            self.estimated_uncompacted_input_tokens,
            self.estimated_forwarded_input_tokens,
            self.estimated_avoided_tokens,
            self.checkpoint_cost_micro_usd,
        ]
        .iter()
        .any(|value| *value < 0)
        {
            return Err("metric values must be non-negative".into());
        }
        if self.provider.is_empty() || self.model.is_empty() {
            return Err("metric provider and model are required".into());
        }
        // Rewriting controls (including native context-management fields) can
        // make the forwarded payload a few bytes larger than the original.
        // Such a request has no gross savings; it must never become a
        // negative savings ledger row or make normalization fail closed.
        if self.estimated_gross_savings_micro_usd < 0 {
            self.estimated_gross_savings_micro_usd = 0;
            self.estimated_net_savings_micro_usd = 0;
        }
        if self.event_kind.is_empty() {
            self.event_kind = "request".into();
        }
        if self.outcome.is_empty() {
            self.outcome = "success".into();
        }
        // Old callers supplied only net. Canonical accounting is always gross
        // minus checkpoint cost, preventing a checkpoint from being deducted twice.
        if self.estimated_gross_savings_micro_usd == 0 && self.estimated_net_savings_micro_usd != 0
        {
            self.estimated_gross_savings_micro_usd = self
                .estimated_net_savings_micro_usd
                .checked_add(self.checkpoint_cost_micro_usd)
                .ok_or("metric value overflow")?
                .max(0);
        }
        self.estimated_net_savings_micro_usd = self
            .estimated_gross_savings_micro_usd
            .checked_sub(self.checkpoint_cost_micro_usd)
            .ok_or("metric value overflow")?;
        Ok(self)
    }
}

#[derive(Debug, Clone, Default)]
pub struct StatsFilter {
    pub since: Option<i64>,
    pub provider: Option<String>,
    pub model: Option<String>,
    /// Plaintext input only. It is converted to a keyed hash before querying.
    pub session: Option<String>,
}
impl StatsFilter {
    pub fn with_since(mut self, since: i64) -> Self {
        self.since = Some(since);
        self
    }
    pub(crate) fn since(&self) -> Option<i64> {
        self.since
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct StatsReport {
    pub schema_version: u8,
    pub event_count: usize,
    pub provider_reported_input_tokens: i64,
    pub provider_reported_output_tokens: i64,
    pub provider_reported_cache_read_tokens: i64,
    pub provider_reported_cache_write_tokens: i64,
    pub estimated_avoided_tokens: i64,
    pub estimated_checkpoint_cost_micro_usd: i64,
    pub estimated_gross_savings_micro_usd: i64,
    pub estimated_net_savings_micro_usd: i64,
    /// Locally derived from provider-reported cache token counters; absent
    /// when neither counter was supplied. This is not provider-reported.
    pub derived_cache_read_ratio: Option<f64>,
    pub provider_model: Vec<ProviderModelStats>,
    pub checkpoint_outcomes: Vec<CheckpointOutcome>,
    /// Background operation attempts grouped by operation and privacy-safe
    /// outcome category. Raw responses and credentials are never persisted.
    pub background_outcomes: Vec<BackgroundOutcome>,
    /// Opaque keyed hashes only; plaintext session ids are never returned.
    pub sessions: Vec<SessionStats>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ProviderModelStats {
    pub provider: String,
    pub model: String,
    pub event_count: usize,
    pub provider_reported_input_tokens: i64,
    pub provider_reported_output_tokens: i64,
    pub provider_reported_cache_read_tokens: i64,
    pub provider_reported_cache_write_tokens: i64,
    pub estimated_net_savings_micro_usd: i64,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CheckpointOutcome {
    pub outcome: String,
    pub event_count: usize,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct BackgroundOutcome {
    pub event_kind: String,
    pub outcome: String,
    pub event_count: usize,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct SessionStats {
    pub session_hash: String,
    pub event_count: usize,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn negative_native_injection_gross_savings_are_clamped() {
        let event = MetricEvent {
            provider: "OpenAiResponses".into(),
            model: "gpt-5.6-terra".into(),
            estimated_gross_savings_micro_usd: -7,
            checkpoint_cost_micro_usd: 3,
            ..MetricEvent::default()
        };
        let normalized = event
            .normalized()
            .expect("negative gross is a valid no-savings row");
        assert_eq!(normalized.estimated_gross_savings_micro_usd, 0);
        assert_eq!(normalized.estimated_net_savings_micro_usd, -3);
    }
}
