use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Hash, PartialOrd, Ord)]
pub enum ProviderKind {
    OpenAiResponses,
    OpenAiChat,
    AnthropicMessages,
}
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Usage {
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cache_read_tokens: i64,
    pub cache_write_tokens: i64,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RequestFacts {
    pub provider: ProviderKind,
    pub model: String,
    pub session_id: String,
    pub stream: bool,
    pub ttl_secs: u64,
    /// Conservative local estimate; provider counters are recorded separately.
    pub cacheable_prefix_tokens: i64,
    pub profile: ModelProfile,
    pub canonical: serde_json::Value,
    pub recent_turns: usize,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ModelProfile {
    pub name: String,
    pub ttl_secs: u64,
    pub minimum_cacheable_tokens: i64,
    /// Exact micro-USD per million tokens, never a provider-reported value.
    pub input_micro_usd_per_million_tokens: i64,
    pub output_micro_usd_per_million_tokens: i64,
    pub cache_read_micro_usd_per_million_tokens: i64,
    pub cache_write_micro_usd_per_million_tokens: i64,
    pub expected_output_tokens: i64,
    pub expected_resume_cache_reads: i64,
    pub required_savings_micro_usd: i64,
    pub safety_margin_micro_usd: i64,
}
/// A validated checkpoint held only after a successful provider response.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActiveCheckpoint {
    pub generation: u64,
    pub value: Checkpoint,
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Checkpoint {
    pub facts: Vec<String>,
    pub decisions: Vec<String>,
    pub constraints: Vec<String>,
    pub open_tasks: Vec<String>,
    pub artifacts: Vec<Artifact>,
    pub recent_context: String,
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Artifact {
    pub name: String,
    pub reference: String,
    pub state: String,
}
