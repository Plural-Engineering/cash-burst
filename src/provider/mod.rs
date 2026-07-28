use crate::model::{Checkpoint, ModelProfile, ProviderKind, RequestFacts, Usage};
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
    fn checkpoint_from_json(&self, body: &Value) -> Result<Checkpoint, String>;
}
pub fn model_profile(
    kind: ProviderKind,
    model: &str,
    ttl_override: Option<u64>,
) -> Result<ModelProfile, String> {
    let profile = match (kind, model) {
        (ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat, "gpt-5.6") => ModelProfile {
            name: "openai:gpt-5.6",
            ttl_secs: 1800,
            minimum_cacheable_tokens: 1024,
            input_micro_usd_per_token: 2_500_000,
            output_micro_usd_per_token: 15_000_000,
            cache_read_micro_usd_per_token: 625_000,
            cache_write_micro_usd_per_token: 3_125_000,
        },
        (ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat, "gpt-4.1") => ModelProfile {
            name: "openai:gpt-4.1",
            ttl_secs: 600,
            minimum_cacheable_tokens: 1024,
            input_micro_usd_per_token: 2_000_000,
            output_micro_usd_per_token: 8_000_000,
            cache_read_micro_usd_per_token: 500_000,
            cache_write_micro_usd_per_token: 2_500_000,
        },
        (ProviderKind::AnthropicMessages, "claude-sonnet-4-20250514") => ModelProfile {
            name: "anthropic:claude-sonnet-4",
            ttl_secs: 300,
            minimum_cacheable_tokens: 1024,
            input_micro_usd_per_token: 3_000_000,
            output_micro_usd_per_token: 15_000_000,
            cache_read_micro_usd_per_token: 300_000,
            cache_write_micro_usd_per_token: 3_750_000,
        },
        (ProviderKind::AnthropicMessages, "claude-opus-4-20250514") => ModelProfile {
            name: "anthropic:claude-opus-4",
            ttl_secs: 300,
            minimum_cacheable_tokens: 1024,
            input_micro_usd_per_token: 15_000_000,
            output_micro_usd_per_token: 75_000_000,
            cache_read_micro_usd_per_token: 1_500_000,
            cache_write_micro_usd_per_token: 18_750_000,
        },
        _ => return Err("unknown model requires an explicit configured profile".into()),
    };
    Ok(ModelProfile {
        ttl_secs: ttl_override.unwrap_or(profile.ttl_secs),
        ..profile
    })
}
pub(crate) fn estimated_tokens(value: &Value) -> i64 {
    // Named conservative estimator; exact provider tokenizers are unavailable in this binary.
    i64::try_from(serde_json::to_vec(value).map_or(0, |b| b.len().div_ceil(3))).unwrap_or(i64::MAX)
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
