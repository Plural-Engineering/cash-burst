use crate::model::{ProviderKind, RequestFacts, Usage};
pub mod anthropic;
pub mod openai;
pub fn validate_session_id(id: &str) -> Result<(), String> {
    if id.is_empty() || id.len() > 256 || id.chars().any(|c| c.is_control()) {
        Err("X-Cash-Burst-Session-Id must be nonblank, at most 256 bytes, and contain no control characters".into())
    } else {
        Ok(())
    }
}
pub fn kind_for_path(path: &str) -> Option<ProviderKind> {
    match path {
        "/v1/responses" => Some(ProviderKind::OpenAiResponses),
        "/v1/chat/completions" => Some(ProviderKind::OpenAiChat),
        "/v1/messages" => Some(ProviderKind::AnthropicMessages),
        _ => None,
    }
}
pub trait ProviderAdapter {
    fn inspect_request(&self, body: &str, session: Option<&str>) -> Result<RequestFacts, String>;
    fn usage_from_json(&self, body: &str) -> Option<Usage>;
}
