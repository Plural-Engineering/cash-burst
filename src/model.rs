use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Hash)]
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
    pub name: &'static str,
    pub ttl_secs: u64,
    pub minimum_cacheable_tokens: i64,
    pub input_micro_usd_per_token: i64,
    pub output_micro_usd_per_token: i64,
    pub cache_read_micro_usd_per_token: i64,
    pub cache_write_micro_usd_per_token: i64,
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
