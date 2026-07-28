use super::{ProviderAdapter, validate_session_id};
use crate::model::{ProviderKind, RequestFacts, Usage};
pub struct OpenAi {
    pub chat: bool,
    pub allow_prompt_cache_key: bool,
}
fn field(body: &str, key: &str) -> Option<String> {
    let marker = format!("\"{key}\"");
    let (_, rest) = body.split_once(&marker)?;
    let (_, rest) = rest.split_once(':')?;
    let rest = rest.trim_start();
    if let Some(value) = rest.strip_prefix('"') {
        Some(value.split('"').next()?.to_string())
    } else {
        None
    }
}
impl ProviderAdapter for OpenAi {
    fn inspect_request(&self, body: &str, session: Option<&str>) -> Result<RequestFacts, String> {
        let native = if self.allow_prompt_cache_key {
            field(body, "prompt_cache_key")
        } else {
            None
        };
        if session.is_some() && native.is_some() && session != native.as_deref() {
            return Err("conflicting explicit session identities".into());
        };
        let id = session
            .map(str::to_string)
            .or(native)
            .ok_or_else(|| "missing explicit session identity".to_string())?;
        validate_session_id(&id)?;
        Ok(RequestFacts {
            provider: if self.chat {
                ProviderKind::OpenAiChat
            } else {
                ProviderKind::OpenAiResponses
            },
            model: field(body, "model").unwrap_or_default(),
            session_id: id,
            stream: body.contains("\"stream\":true"),
            ttl_secs: 1800,
            cacheable_prefix_tokens: 0,
        })
    }
    fn usage_from_json(&self, body: &str) -> Option<Usage> {
        let input = if self.chat {
            field(body, "prompt_tokens")
        } else {
            field(body, "input_tokens")
        }?;
        Some(Usage {
            input_tokens: input.parse().ok()?,
            ..Usage::default()
        })
    }
}
