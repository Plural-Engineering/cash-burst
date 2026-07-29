use super::{
    ProviderAdapter, estimated_tokens, explicit_header, model_profile, number, ttl_seconds,
    unconfigured_profile,
};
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
        let mut ttls = Vec::new();
        if let Some(v) = b.pointer("/cache_control/ttl") {
            ttls.push(ttl_seconds(Some(v), ProviderKind::AnthropicMessages)?);
        }
        if let Some(items) = b.get("system").and_then(Value::as_array) {
            for item in items {
                if let Some(v) = item.pointer("/cache_control/ttl") {
                    ttls.push(ttl_seconds(Some(v), ProviderKind::AnthropicMessages)?);
                }
            }
        }
        let ttl = ttls.into_iter().flatten().min();
        let profile = model_profile(ProviderKind::AnthropicMessages, &model, ttl)
            .unwrap_or_else(|_| unconfigured_profile(&model, ttl.unwrap_or(300)));
        Ok(RequestFacts {
            provider: ProviderKind::AnthropicMessages,
            model,
            session_id,
            stream: b.get("stream").and_then(Value::as_bool).unwrap_or(false),
            ttl_secs: profile.ttl_secs,
            cacheable_prefix_tokens: estimated_tokens(b),
            profile,
            canonical: b.clone(),
            recent_turns: 2,
        })
    }
    fn usage_from_json(&self, b: &Value) -> Option<Usage> {
        let u = b.get("usage").or_else(|| b.pointer("/message/usage"))?;
        Some(Usage {
            input_tokens: number(u.get("input_tokens"))?,
            output_tokens: number(u.get("output_tokens")).unwrap_or(0),
            cache_read_tokens: number(u.get("cache_read_input_tokens")).unwrap_or(0),
            cache_write_tokens: number(u.get("cache_creation_input_tokens")).unwrap_or(0),
        })
    }
    fn successful_response(&self, body: &Value) -> bool {
        body.get("error").is_none()
            && body.get("type").and_then(Value::as_str) == Some("message")
            && body.get("content").is_some_and(Value::is_array)
    }
    fn checkpoint_request(&self, f: &RequestFacts) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let o = v
            .as_object_mut()
            .ok_or_else(|| "request must be object".to_string())?;
        o.insert("stream".into(), Value::Bool(f.stream));
        let messages = o
            .get_mut("messages")
            .and_then(Value::as_array_mut)
            .ok_or_else(|| "unsupported conversation shape".to_string())?;
        messages.push(json!({"role":"user","content":[{"type":"text","text":"Return only a JSON object with facts, decisions, constraints, open_tasks, artifacts, recent_context. Never include secrets, credentials, hidden reasoning, or unsupported claims."}]}));
        Ok(v)
    }
    fn rewrite_request(&self, f: &RequestFacts, c: &Checkpoint) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let a = v
            .get_mut("messages")
            .and_then(Value::as_array_mut)
            .ok_or_else(|| "unsupported conversation shape".to_string())?;
        if a.len() <= f.recent_turns {
            return Err("insufficient turns to safely rewrite".into());
        }
        // A tool transaction is protocol state, not conversational text.  It
        // includes every turn from the assistant's use through its matching
        // user result; moving the tail boundary back prevents the checkpoint
        // from being inserted inside that interval.
        let mut uses = std::collections::BTreeMap::new();
        let mut results = std::collections::BTreeMap::new();
        for (turn_index, turn) in a.iter().enumerate() {
            let role = turn.get("role").and_then(Value::as_str);
            let Some(blocks) = turn.get("content").and_then(Value::as_array) else {
                continue;
            };
            for block in blocks {
                match block.get("type").and_then(Value::as_str) {
                    Some("tool_use") => {
                        let id = block
                            .get("id")
                            .and_then(Value::as_str)
                            .filter(|id| !id.is_empty())
                            .ok_or("tool_use missing id")?;
                        if role != Some("assistant")
                            || uses.insert(id.to_owned(), turn_index).is_some()
                        {
                            return Err("invalid or duplicate tool_use".into());
                        }
                    }
                    Some("tool_result") => {
                        let id = block
                            .get("tool_use_id")
                            .and_then(Value::as_str)
                            .filter(|id| !id.is_empty())
                            .ok_or("tool_result missing tool_use_id")?;
                        if role != Some("user")
                            || results.insert(id.to_owned(), turn_index).is_some()
                        {
                            return Err("invalid or duplicate tool_result".into());
                        }
                    }
                    _ => {}
                }
            }
        }
        if uses.len() != results.len() || uses.keys().any(|id| !results.contains_key(id)) {
            return Err("orphaned Anthropic tool transaction".into());
        }
        let mut tail_start = a.len() - f.recent_turns;
        let mut protected = vec![false; a.len()];
        for (id, use_turn) in uses {
            let result_turn = results[&id];
            if result_turn <= use_turn {
                return Err("invalid Anthropic tool transaction order".into());
            }
            if use_turn < tail_start && result_turn >= tail_start {
                tail_start = use_turn;
            }
            for retained in &mut protected[use_turn..=result_turn] {
                *retained = true;
            }
        }
        let tail = a.split_off(tail_start);
        let kept = a
            .drain(..)
            .enumerate()
            .filter_map(|(index, turn)| protected[index].then_some(turn))
            .collect();
        *a = kept;
        a.push(json!({"role":"user","content":[{"type":"text","text":format!("[Cash Burst validated checkpoint] {}",serde_json::to_string(c).map_err(|_|"checkpoint serialization")?)}]}));
        a.extend(tail);
        Ok(v)
    }
    fn checkpoint_from_json(&self, body: &Value) -> Result<Checkpoint, String> {
        let text = body
            .pointer("/content/0/text")
            .and_then(Value::as_str)
            .ok_or("checkpoint response missing structured output")?;
        serde_json::from_str(text).map_err(|_| "checkpoint response schema invalid".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::provider::model_profile;
    #[test]
    fn rewrite_keeps_anthropic_user_tool_results_with_tool_uses() {
        let canonical = json!({"model":"claude-sonnet-4-20250514","messages":[
          {"role":"user","content":"question"},
          {"role":"assistant","content":[{"type":"tool_use","id":"call_1","name":"lookup","input":{}}]},
          {"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":"ok"}]},
          {"role":"user","content":"continue"}
        ]});
        let facts = RequestFacts {
            provider: ProviderKind::AnthropicMessages,
            model: "claude-sonnet-4-20250514".into(),
            session_id: "s".into(),
            stream: false,
            ttl_secs: 300,
            cacheable_prefix_tokens: 2000,
            profile: model_profile(
                ProviderKind::AnthropicMessages,
                "claude-sonnet-4-20250514",
                None,
            )
            .unwrap(),
            canonical,
            recent_turns: 1,
        };
        let checkpoint = Checkpoint {
            facts: vec![],
            decisions: vec![],
            constraints: vec![],
            open_tasks: vec![],
            artifacts: vec![],
            recent_context: "r".into(),
        };
        let rewritten = Anthropic.rewrite_request(&facts, &checkpoint).unwrap();
        let messages = rewritten["messages"].as_array().unwrap();
        assert!(
            messages
                .iter()
                .any(|m| m.pointer("/content/0/type").and_then(Value::as_str) == Some("tool_use"))
        );
        assert!(
            messages.iter().any(
                |m| m.pointer("/content/0/type").and_then(Value::as_str) == Some("tool_result")
            )
        );
    }
    #[test]
    fn rewrite_preserves_complete_multi_tool_transactions_without_checkpoint_split() {
        let canonical = json!({"model":"claude-sonnet-4-20250514","messages":[
          {"role":"user","content":"old"},
          {"role":"assistant","content":[{"type":"text","text":"calling"},{"type":"tool_use","id":"a","name":"one","input":{}},{"type":"tool_use","id":"b","name":"two","input":{}}]},
          {"role":"user","content":[{"type":"tool_result","tool_use_id":"a","content":"A"},{"type":"text","text":"between"},{"type":"tool_result","tool_use_id":"b","content":"B"}]},
          {"role":"assistant","content":"tail"}, {"role":"user","content":"last"}
        ]});
        let facts = RequestFacts {
            canonical,
            recent_turns: 2,
            ..RequestFacts {
                provider: ProviderKind::AnthropicMessages,
                model: "claude-sonnet-4-20250514".into(),
                session_id: "s".into(),
                stream: false,
                ttl_secs: 300,
                cacheable_prefix_tokens: 2000,
                profile: model_profile(
                    ProviderKind::AnthropicMessages,
                    "claude-sonnet-4-20250514",
                    None,
                )
                .unwrap(),
                canonical: Value::Null,
                recent_turns: 2,
            }
        };
        let checkpoint = Checkpoint {
            facts: vec![],
            decisions: vec![],
            constraints: vec![],
            open_tasks: vec![],
            artifacts: vec![],
            recent_context: "r".into(),
        };
        let messages = Anthropic.rewrite_request(&facts, &checkpoint).unwrap()["messages"]
            .as_array()
            .unwrap()
            .clone();
        let checkpoint_index = messages
            .iter()
            .position(|m| {
                m["content"][0]["text"]
                    .as_str()
                    .is_some_and(|s| s.starts_with("[Cash Burst"))
            })
            .unwrap();
        let uses: Vec<_> = messages
            .iter()
            .enumerate()
            .flat_map(|(i, m)| {
                m["content"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter(move |b| b["type"] == "tool_use")
                    .map(move |b| (i, b["id"].as_str().unwrap().to_owned()))
            })
            .collect();
        let results: Vec<_> = messages
            .iter()
            .enumerate()
            .flat_map(|(i, m)| {
                m["content"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter(move |b| b["type"] == "tool_result")
                    .map(move |b| (i, b["tool_use_id"].as_str().unwrap().to_owned()))
            })
            .collect();
        assert_eq!(uses, vec![(0, "a".into()), (0, "b".into())]);
        assert_eq!(results, vec![(1, "a".into()), (1, "b".into())]);
        assert!(checkpoint_index > 1);
        let orphan = RequestFacts {
            canonical: json!({"model":"claude-sonnet-4-20250514","messages":[{"role":"assistant","content":[{"type":"tool_use","id":"lost","name":"x","input":{}}]},{"role":"user","content":"tail"}]}),
            recent_turns: 1,
            ..facts
        };
        assert!(Anthropic.rewrite_request(&orphan, &checkpoint).is_err());
    }
}
