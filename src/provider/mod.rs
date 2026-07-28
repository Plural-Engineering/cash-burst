use crate::model::{Checkpoint, ProviderKind, RequestFacts, Usage};
use http::HeaderMap;
use serde_json::Value;
pub mod anthropic;
pub mod openai;

pub fn validate_session_id(id: &str) -> Result<(), String> {
    if id.trim().is_empty() || id.len() > 256 || id.chars().any(char::is_control) {
        Err("session identity must be nonblank, at most 256 bytes, and contain no control characters".into())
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
pub trait ProviderAdapter: Send + Sync {
    fn inspect_request(&self, body: &Value, headers: &HeaderMap) -> Result<RequestFacts, String>;
    fn usage_from_json(&self, body: &Value) -> Option<Usage>;
    fn checkpoint_request(&self, facts: &RequestFacts) -> Result<Value, String>;
    fn rewrite_request(
        &self,
        facts: &RequestFacts,
        checkpoint: &Checkpoint,
    ) -> Result<Value, String>;
}
pub fn adapter(kind: ProviderKind, codex: bool) -> Box<dyn ProviderAdapter> {
    match kind {
        ProviderKind::OpenAiResponses => Box::new(openai::OpenAi {
            chat: false,
            allow_prompt_cache_key: codex,
        }),
        ProviderKind::OpenAiChat => Box::new(openai::OpenAi {
            chat: true,
            allow_prompt_cache_key: codex,
        }),
        ProviderKind::AnthropicMessages => Box::new(anthropic::Anthropic),
    }
}
pub(crate) fn number(v: Option<&Value>) -> Option<i64> {
    v?.as_u64().and_then(|n| i64::try_from(n).ok())
}
pub(crate) fn explicit_header(h: &HeaderMap) -> Result<Option<String>, String> {
    let v = h
        .get("x-cash-burst-session-id")
        .map(|x| {
            x.to_str()
                .map(str::to_owned)
                .map_err(|_| "invalid session header".to_string())
        })
        .transpose()?;
    if let Some(v) = &v {
        validate_session_id(v)?;
    }
    Ok(v)
}
