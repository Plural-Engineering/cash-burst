use super::{ProviderAdapter, validate_session_id};
use crate::model::{ProviderKind, RequestFacts, Usage};
pub struct Anthropic;
impl ProviderAdapter for Anthropic {
    fn inspect_request(&self, body: &str, session: Option<&str>) -> Result<RequestFacts, String> {
        let id = session.ok_or_else(|| "missing explicit session identity".to_string())?;
        validate_session_id(id)?;
        let model = body
            .split("\"model\"")
            .nth(1)
            .and_then(|x| x.split('"').nth(2))
            .unwrap_or_default()
            .to_string();
        Ok(RequestFacts {
            provider: ProviderKind::AnthropicMessages,
            model,
            session_id: id.into(),
            stream: body.contains("\"stream\":true"),
            ttl_secs: 300,
            cacheable_prefix_tokens: 0,
        })
    }
    fn usage_from_json(&self, _: &str) -> Option<Usage> {
        None
    }
}
