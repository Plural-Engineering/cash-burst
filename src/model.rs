#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProviderKind {
    OpenAiResponses,
    OpenAiChat,
    AnthropicMessages,
}
#[derive(Debug, Clone, Default, PartialEq, Eq)]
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
    pub cacheable_prefix_tokens: i64,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Checkpoint {
    pub facts: Vec<String>,
    pub decisions: Vec<String>,
    pub constraints: Vec<String>,
    pub open_tasks: Vec<String>,
    pub artifacts: Vec<Artifact>,
    pub recent_context: String,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Artifact {
    pub name: String,
    pub reference: String,
    pub state: String,
}
