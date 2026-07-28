use super::{ProviderAdapter, explicit_header, number, validate_session_id};
use crate::model::{Checkpoint, ProviderKind, RequestFacts, Usage};
use http::HeaderMap;
use serde_json::{Value, json};
pub struct OpenAi {
    pub chat: bool,
    pub allow_prompt_cache_key: bool,
}
impl OpenAi {
    fn key(&self) -> &'static str {
        if self.chat { "messages" } else { "input" }
    }
}
impl ProviderAdapter for OpenAi {
    fn inspect_request(&self, body: &Value, headers: &HeaderMap) -> Result<RequestFacts, String> {
        let header = explicit_header(headers)?;
        let native = if self.allow_prompt_cache_key {
            body.get("prompt_cache_key")
                .and_then(Value::as_str)
                .map(str::to_owned)
        } else {
            None
        };
        if let (Some(a), Some(b)) = (&header, &native) {
            if a != b {
                return Err("conflicting explicit session identities".into());
            }
        }
        let session_id = header
            .or(native)
            .ok_or_else(|| "missing explicit session identity".to_string())?;
        validate_session_id(&session_id)?;
        let model = body
            .get("model")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| "missing model".to_string())?
            .to_owned();
        let ttl = body
            .pointer("/prompt_cache_options/ttl")
            .and_then(Value::as_u64)
            .or_else(|| body.get("prompt_cache_retention").and_then(Value::as_u64))
            .unwrap_or(1800);
        Ok(RequestFacts {
            provider: if self.chat {
                ProviderKind::OpenAiChat
            } else {
                ProviderKind::OpenAiResponses
            },
            model,
            session_id,
            stream: body.get("stream").and_then(Value::as_bool).unwrap_or(false),
            ttl_secs: ttl,
            cacheable_prefix_tokens: number(body.pointer("/cacheable_prefix_tokens")).unwrap_or(0),
            canonical: body.clone(),
            recent_turns: 2,
        })
    }
    fn usage_from_json(&self, body: &Value) -> Option<Usage> {
        let u = body
            .get("usage")
            .or_else(|| body.pointer("/response/usage"))?;
        Some(Usage {
            input_tokens: number(if self.chat {
                u.get("prompt_tokens")
            } else {
                u.get("input_tokens")
            })?,
            output_tokens: number(if self.chat {
                u.get("completion_tokens")
            } else {
                u.get("output_tokens")
            })
            .unwrap_or(0),
            cache_read_tokens: number(u.pointer(if self.chat {
                "/prompt_tokens_details/cached_tokens"
            } else {
                "/input_tokens_details/cached_tokens"
            }))
            .unwrap_or(0),
            cache_write_tokens: number(u.get("cache_write_tokens"))
                .or_else(|| number(u.pointer("/input_tokens_details/cache_write_tokens")))
                .unwrap_or(0),
        })
    }
    fn checkpoint_request(&self, f: &RequestFacts) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let a = v
            .as_object_mut()
            .ok_or_else(|| "request must be object".to_string())?;
        a.insert("stream".into(), Value::Bool(false));
        let instruction = "Return only a JSON object with required fields facts, decisions, constraints, open_tasks, artifacts, recent_context. Do not include credentials, secrets, hidden reasoning, or claims unsupported by the conversation.";
        if self.chat {
            let messages = a
                .get_mut("messages")
                .and_then(Value::as_array_mut)
                .ok_or_else(|| "unsupported conversation shape".to_string())?;
            messages.push(json!({"role":"user","content":instruction}));
            a.insert("response_format".into(), json!({"type":"json_object"}));
        } else {
            a.insert("instructions".into(), Value::String(instruction.into()));
            a.insert("text".into(), json!({"format":{"type":"json_object"}}));
        }
        Ok(v)
    }
    fn rewrite_request(&self, f: &RequestFacts, c: &Checkpoint) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let turns = v
            .get_mut(self.key())
            .and_then(Value::as_array_mut)
            .ok_or_else(|| "unsupported conversation shape".to_string())?;
        if turns.len() <= f.recent_turns {
            return Err("insufficient turns to safely rewrite".into());
        }
        let split = turns.len() - f.recent_turns;
        let tail = turns.split_off(split);
        let checkpoint = serde_json::to_string(c).map_err(|_| "checkpoint serialization")?;
        let item = if self.chat {
            json!({"role":"system","content":format!("[Cash Burst validated checkpoint]\n{checkpoint}")})
        } else {
            json!({"role":"system","content":[{"type":"input_text","text":format!("[Cash Burst validated checkpoint]\\n{checkpoint}")} ]})
        };
        turns.push(item);
        turns.extend(tail);
        Ok(v)
    }
}
