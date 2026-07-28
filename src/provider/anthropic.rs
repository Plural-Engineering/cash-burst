use super::{ProviderAdapter, explicit_header, number};
use crate::model::{Checkpoint, ProviderKind, RequestFacts, Usage};
use http::HeaderMap;
use serde_json::{Value, json};
pub struct Anthropic;
impl ProviderAdapter for Anthropic {
    fn inspect_request(&self, b: &Value, h: &HeaderMap) -> Result<RequestFacts, String> {
        let session_id =
            explicit_header(h)?.ok_or_else(|| "missing explicit session identity".to_string())?;
        let model = b
            .get("model")
            .and_then(Value::as_str)
            .filter(|x| !x.is_empty())
            .ok_or_else(|| "missing model".to_string())?
            .to_owned();
        let ttl = b
            .pointer("/cache_control/ttl")
            .and_then(Value::as_u64)
            .unwrap_or(300);
        Ok(RequestFacts {
            provider: ProviderKind::AnthropicMessages,
            model,
            session_id,
            stream: b.get("stream").and_then(Value::as_bool).unwrap_or(false),
            ttl_secs: ttl,
            cacheable_prefix_tokens: number(b.pointer("/cacheable_prefix_tokens")).unwrap_or(0),
            canonical: b.clone(),
            recent_turns: 2,
        })
    }
    fn usage_from_json(&self, b: &Value) -> Option<Usage> {
        let u = b.get("usage")?;
        Some(Usage {
            input_tokens: number(u.get("input_tokens"))?,
            output_tokens: number(u.get("output_tokens")).unwrap_or(0),
            cache_read_tokens: number(u.get("cache_read_input_tokens")).unwrap_or(0),
            cache_write_tokens: number(u.get("cache_creation_input_tokens")).unwrap_or(0),
        })
    }
    fn checkpoint_request(&self, f: &RequestFacts) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let o = v
            .as_object_mut()
            .ok_or_else(|| "request must be object".to_string())?;
        o.insert("stream".into(), Value::Bool(false));
        o.insert("system".into(),json!([{"type":"text","text":"Return only JSON checkpoint with facts, decisions, constraints, open_tasks, artifacts, recent_context; never secrets or hidden reasoning."}]));
        Ok(v)
    }
    fn rewrite_request(&self, f: &RequestFacts, c: &Checkpoint) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let a = v
            .get_mut("messages")
            .and_then(Value::as_array_mut)
            .ok_or_else(|| "unsupported conversation shape".to_string())?;
        if a.len() <= f.recent_turns {
            return Ok(v);
        }
        let tail = a.split_off(a.len() - f.recent_turns);
        a.push(json!({"role":"user","content":[{"type":"text","text":format!("[Cash Burst validated checkpoint] {}",serde_json::to_string(c).map_err(|_|"checkpoint serialization")?)}]}));
        a.extend(tail);
        Ok(v)
    }
}
