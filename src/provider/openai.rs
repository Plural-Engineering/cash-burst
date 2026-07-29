use super::{
    ProviderAdapter, estimated_tokens, explicit_header, model_profile, number, ttl_seconds,
    unconfigured_profile, validate_session_id,
};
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
        let ttl = match body.pointer("/prompt_cache_options/ttl") {
            Some(value) => ttl_seconds(
                Some(value),
                if self.chat {
                    ProviderKind::OpenAiChat
                } else {
                    ProviderKind::OpenAiResponses
                },
            )?,
            None => ttl_seconds(
                body.get("prompt_cache_retention"),
                if self.chat {
                    ProviderKind::OpenAiChat
                } else {
                    ProviderKind::OpenAiResponses
                },
            )?,
        };
        let kind = if self.chat {
            ProviderKind::OpenAiChat
        } else {
            ProviderKind::OpenAiResponses
        };
        let profile = model_profile(kind, &model, ttl)
            .unwrap_or_else(|_| unconfigured_profile(&model, ttl.unwrap_or(1800)));
        Ok(RequestFacts {
            provider: kind,
            model,
            session_id,
            stream: body.get("stream").and_then(Value::as_bool).unwrap_or(false),
            ttl_secs: profile.ttl_secs,
            cacheable_prefix_tokens: estimated_tokens(body),
            profile,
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
    fn successful_response(&self, body: &Value) -> bool {
        let response = body.get("response");
        if [Some(body), response].into_iter().flatten().any(|value| {
            value.get("error").is_some_and(|error| !error.is_null())
                || matches!(value.get("object").and_then(Value::as_str), Some("error"))
                || matches!(
                    value.get("type").and_then(Value::as_str),
                    Some("error" | "response.failed")
                )
                || value.get("status").and_then(Value::as_str) == Some("failed")
        }) {
            return false;
        }
        if self.chat {
            body.get("choices").is_some_and(Value::is_array)
        } else {
            body.get("output").is_some_and(Value::is_array)
                || body.get("output_text").is_some()
                // ChatGPT Codex's SSE terminal envelope can carry a compact
                // completed response with usage but no output array.
                || body.get("status").and_then(Value::as_str) == Some("completed")
                || body.get("type").and_then(Value::as_str) == Some("response.completed")
                // The non-SSE Codex replay response is wrapped in a native
                // response envelope. Only its documented terminal fields are
                // accepted; arbitrary nested JSON is not a success.
                || response.is_some_and(|value| {
                    value.get("output").is_some_and(Value::is_array)
                        || value.get("status").and_then(Value::as_str) == Some("completed")
                })
                // Codex can return a bounded non-SSE JSON acknowledgement
                // containing only provider usage. A structurally valid
                // Responses usage envelope is terminal only after the root
                // and wrapped error checks above.
                || self.usage_from_json(body).is_some()
        }
    }
    fn checkpoint_request(&self, f: &RequestFacts) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let a = v
            .as_object_mut()
            .ok_or_else(|| "request must be object".to_string())?;
        // ChatGPT Codex is SSE-first.  Preserve the request's transport mode
        // and let the background consumer validate its native terminal event.
        a.insert("stream".into(), Value::Bool(f.stream));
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
        let tail = turns.split_off(turns.len() - f.recent_turns);
        // Responses input also contains provider-native function/tool items that
        // have no `role`; those are stable protocol data, never conversation to
        // summarize. Keep their JSON values untouched.
        turns.retain(|turn| match turn.get("role").and_then(Value::as_str) {
            Some("user" | "assistant") => false,
            Some("system" | "developer" | "tool") | None => true,
            Some(_) => false,
        });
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
    fn checkpoint_from_json(&self, body: &Value) -> Result<Checkpoint, String> {
        let text = if self.chat {
            body.pointer("/choices/0/message/content")
        } else {
            body.pointer("/output/0/content/0/text")
                .or_else(|| body.pointer("/output_text"))
                .or_else(|| body.pointer("/response/output/0/content/0/text"))
                .or_else(|| body.pointer("/response/output_text"))
        };
        let value = text
            .and_then(Value::as_str)
            .ok_or("checkpoint response missing structured output")?;
        serde_json::from_str(value).map_err(|_| "checkpoint response schema invalid".into())
    }
}
