use super::{
    NativeCompactionRequest, ProviderAdapter, estimated_tokens, explicit_header, model_profile,
    number, source_lineage, ttl_seconds, unconfigured_profile,
};
use crate::model::{Checkpoint, ProviderKind, RequestFacts, Usage};
use http::HeaderMap;
use serde_json::{Value, json};
pub struct Anthropic;

fn checkpoint_schema() -> Value {
    json!({
        "type": "object",
        "properties": {
            "facts": {"type": "array", "items": {"type": "string"}},
            "decisions": {"type": "array", "items": {"type": "string"}},
            "constraints": {"type": "array", "items": {"type": "string"}},
            "open_tasks": {"type": "array", "items": {"type": "string"}},
            "artifacts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "reference": {"type": "string"},
                        "state": {"type": "string"}
                    },
                    "required": ["name", "reference", "state"],
                    "additionalProperties": false
                }
            },
            "recent_context": {"type": "string"}
        },
        "required": [
            "facts", "decisions", "constraints", "open_tasks", "artifacts", "recent_context"
        ],
        "additionalProperties": false
    })
}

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
        let ttls = cache_marker_ttls(b)?;
        let ttl = ttls.iter().copied().min();
        let mut profile = model_profile(ProviderKind::AnthropicMessages, &model, ttl)
            .unwrap_or_else(|_| unconfigured_profile(&model, ttl.unwrap_or(300)));
        // Anthropic aggregates cache-creation usage even when a request has
        // both 5m and 1h markers.  Schedule by the earliest marker, but do not
        // use the 5m write price when the provider has not split that counter.
        let cache_write_price_known = !(ttls.contains(&300) && ttls.contains(&3600));
        profile.cache_write_price_known = cache_write_price_known;
        let lineage = source_lineage(ProviderKind::AnthropicMessages, b)?;
        let mut facts = RequestFacts {
            provider: ProviderKind::AnthropicMessages,
            model,
            session_id,
            stream: b.get("stream").and_then(Value::as_bool).unwrap_or(false),
            ttl_secs: profile.ttl_secs,
            whole_request_tokens: estimated_tokens(b),
            cacheable_prefix_tokens: 0,
            estimated_compacted_input_tokens: profile.estimated_compacted_input_tokens,
            observed_total_input_tokens: None,
            observed_cache_read_tokens: None,
            observed_cache_write_tokens: None,
            cache_write_price_known,
            profile,
            canonical: b.clone(),
            recent_turns: 2,
            source_lineage: lineage,
            keep_warm_safe: false,
        };
        self.refresh_estimates(&mut facts)?;
        Ok(facts)
    }
    fn usage_from_json(&self, b: &Value) -> Option<Usage> {
        let u = b.get("usage").or_else(|| b.pointer("/message/usage"))?;
        if let Some(iterations) = u.get("iterations").and_then(Value::as_array) {
            if iterations.is_empty() {
                return None;
            }
            let mut aggregate = Usage {
                iteration_count: i64::try_from(iterations.len()).ok()?,
                ..Usage::default()
            };
            for iteration in iterations {
                let input_tokens = number(iteration.get("input_tokens"))?;
                aggregate.input_tokens = aggregate.input_tokens.checked_add(input_tokens)?;
                aggregate.output_tokens = aggregate
                    .output_tokens
                    .checked_add(number(iteration.get("output_tokens")).unwrap_or(0))?;
                if let Some(read) = iteration.get("cache_read_input_tokens") {
                    aggregate.cache_read_reported = true;
                    aggregate.cache_read_tokens = aggregate
                        .cache_read_tokens
                        .checked_add(number(Some(read)).unwrap_or(0))?;
                }
                aggregate.cache_write_tokens = aggregate.cache_write_tokens.checked_add(
                    number(iteration.get("cache_creation_input_tokens")).unwrap_or(0),
                )?;
            }
            return Some(aggregate);
        }
        Some(Usage {
            input_tokens: number(u.get("input_tokens"))?,
            output_tokens: number(u.get("output_tokens")).unwrap_or(0),
            cache_read_tokens: number(u.get("cache_read_input_tokens")).unwrap_or(0),
            cache_write_tokens: number(u.get("cache_creation_input_tokens")).unwrap_or(0),
            cache_read_reported: u.get("cache_read_input_tokens").is_some(),
            iteration_count: 1,
            ..Usage::default()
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
        let output_limit = u64::try_from(f.profile.expected_output_tokens)
            .ok()
            .filter(|limit| *limit > 0)
            .ok_or_else(|| "checkpoint output bound must be positive".to_string())?;
        o.insert("max_tokens".into(), output_limit.into());
        let output_config = o
            .entry("output_config")
            .or_insert_with(|| json!({}))
            .as_object_mut()
            .ok_or_else(|| "Anthropic output_config must be an object".to_string())?;
        output_config.insert(
            "format".into(),
            json!({"type": "json_schema", "schema": checkpoint_schema()}),
        );
        let messages = o
            .get_mut("messages")
            .and_then(Value::as_array_mut)
            .ok_or_else(|| "unsupported conversation shape".to_string())?;
        messages.push(json!({"role":"user","content":[{"type":"text","text":"Return only a JSON object with facts, decisions, constraints, open_tasks, artifacts, recent_context. Never include secrets, credentials, hidden reasoning, or unsupported claims."}]}));
        Ok(v)
    }
    fn rewrite_request(
        &self,
        f: &RequestFacts,
        c: &Checkpoint,
        _checkpoint_source_items: usize,
    ) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let a = v
            .get_mut("messages")
            .and_then(Value::as_array_mut)
            .ok_or_else(|| "unsupported conversation shape".to_string())?;
        if !c.provider_native_output.is_empty() {
            if _checkpoint_source_items == 0 || a.len() <= _checkpoint_source_items {
                return Err("request does not safely extend checkpoint source".into());
            }
            let suffix = a.split_off(_checkpoint_source_items);
            let native_blocks = c.provider_native_output.clone();
            a.clear();
            a.push(json!({"role":"assistant","content":native_blocks}));
            for mut message in suffix {
                if message.get("role").and_then(Value::as_str) == Some("assistant") {
                    if let Some(content) = message.get_mut("content").and_then(Value::as_array_mut)
                    {
                        content.retain(|block| {
                            !c.provider_native_output
                                .iter()
                                .any(|native| native == block)
                        });
                        if content.is_empty() {
                            continue;
                        }
                    }
                }
                a.push(message);
            }
            return Ok(v);
        }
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
    fn prepare_native_compaction(
        &self,
        facts: &RequestFacts,
        headers: &HeaderMap,
    ) -> Result<NativeCompactionRequest, String> {
        // Anthropic's server-side compaction has a documented 50k minimum
        // trigger. Short conversations cannot benefit and must pass through
        // unchanged rather than paying for an avoidable sampling iteration.
        if facts.whole_request_tokens < 50_000 {
            return Ok(NativeCompactionRequest::Unsupported);
        }
        let mut body = facts.canonical.clone();
        let object = body
            .as_object_mut()
            .ok_or_else(|| "Anthropic request must be an object".to_string())?;
        if object.get("context_management").is_some() {
            return Ok(NativeCompactionRequest::CallerConfigured);
        }
        object.insert(
            "context_management".into(),
            json!({"edits":[{"type":"compact_20260112"}]}),
        );
        let mut headers = headers.clone();
        // Add the documented beta only when the caller did not provide one;
        // never replace or silently edit caller-supplied beta flags.
        if !headers.contains_key("anthropic-beta") {
            headers.insert(
                "anthropic-beta",
                http::HeaderValue::from_static("compact-2026-01-12"),
            );
        }
        Ok(NativeCompactionRequest::Injected { body, headers })
    }
    fn native_compaction_observed(&self, body: &Value) -> bool {
        fn walk(value: &Value) -> bool {
            match value {
                Value::Array(values) => values.iter().any(walk),
                Value::Object(map) => {
                    matches!(
                        map.get("type").and_then(Value::as_str),
                        Some("compaction" | "compaction_summary" | "context_compaction")
                    ) || map.values().any(walk)
                }
                _ => false,
            }
        }
        walk(body)
    }
    fn native_compaction_items(&self, body: &Value) -> Result<Option<Vec<Value>>, String> {
        let Some(content) = body.get("content").and_then(Value::as_array) else {
            return Ok(None);
        };
        let mut items = Vec::new();
        for block in content {
            if block.get("type").and_then(Value::as_str) != Some("compaction") {
                continue;
            }
            // Anthropic's compaction block is provider-native state. Require a
            // non-empty summary string and retain only that block; assistant
            // text and the rest of the response are never written locally.
            if block
                .get("content")
                .and_then(Value::as_str)
                .is_none_or(str::is_empty)
            {
                return Err("Anthropic compaction block has no opaque content".into());
            }
            let serialized = serde_json::to_string(block)
                .map_err(|_| "Anthropic compaction block is not serializable")?
                .to_ascii_lowercase();
            if [
                "bearer ",
                "api_key=",
                "api-key=",
                "-----begin private key",
                "sk-",
                "xoxb-",
            ]
            .iter()
            .any(|marker| serialized.contains(marker))
            {
                return Err("Anthropic compaction block contains a credential marker".into());
            }
            if !items.iter().any(|existing| existing == block) {
                items.push(block.clone());
            }
        }
        Ok((!items.is_empty()).then_some(items))
    }
    fn keep_warm_safe(&self, body: &Value) -> bool {
        if body
            .get("tools")
            .is_some_and(|tools| !tools.as_array().is_some_and(Vec::is_empty))
        {
            return false;
        }
        body.get("messages")
            .and_then(Value::as_array)
            .is_some_and(|messages| {
                !messages.iter().any(|message| {
                    message
                        .get("content")
                        .and_then(Value::as_array)
                        .is_some_and(|blocks| {
                            blocks.iter().any(|block| {
                                matches!(
                                    block.get("type").and_then(Value::as_str),
                                    Some(
                                        "tool_use"
                                            | "tool_result"
                                            | "server_tool_use"
                                            | "web_search_tool_result"
                                            | "code_execution_tool_result"
                                    )
                                )
                            })
                        })
                })
            })
    }
}

/// Cache controls are permitted at the request, tool, system, and message
/// content-block levels.  A marker without `ttl` has Anthropic's 5-minute
/// default, so it must participate in the earliest-expiry calculation.
fn cache_marker_ttls(request: &Value) -> Result<Vec<u64>, String> {
    fn marker(value: &Value, ttls: &mut Vec<u64>) -> Result<(), String> {
        let Some(control) = value.get("cache_control") else {
            return Ok(());
        };
        if !control.is_object() {
            return Err("Anthropic cache_control must be an object".into());
        }
        ttls.push(ttl_seconds(control.get("ttl"), ProviderKind::AnthropicMessages)?.unwrap_or(300));
        Ok(())
    }
    let mut ttls = Vec::new();
    marker(request, &mut ttls)?;
    for field in ["tools", "system", "messages"] {
        let Some(items) = request.get(field).and_then(Value::as_array) else {
            continue;
        };
        for item in items {
            marker(item, &mut ttls)?;
            if let Some(blocks) = item.get("content").and_then(Value::as_array) {
                for block in blocks {
                    marker(block, &mut ttls)?;
                }
            }
        }
    }
    Ok(ttls)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::provider::model_profile;
    use http::{HeaderMap, HeaderValue};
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
            whole_request_tokens: 2000,
            cacheable_prefix_tokens: 2000,
            estimated_compacted_input_tokens: 2048,
            observed_total_input_tokens: Some(2000),
            observed_cache_read_tokens: None,
            observed_cache_write_tokens: None,
            cache_write_price_known: true,
            profile: model_profile(
                ProviderKind::AnthropicMessages,
                "claude-sonnet-4-20250514",
                None,
            )
            .unwrap(),
            canonical,
            recent_turns: 1,
            source_lineage: crate::model::SourceLineage {
                digest: [1; 32],
                item_count: 4,
            },
            keep_warm_safe: false,
        };
        let checkpoint = Checkpoint {
            facts: vec![],
            decisions: vec![],
            constraints: vec![],
            open_tasks: vec![],
            artifacts: vec![],
            recent_context: "r".into(),
            provider_native_output: Vec::new(),
        };
        let rewritten = Anthropic.rewrite_request(&facts, &checkpoint, 0).unwrap();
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
    fn all_documented_markers_choose_earliest_and_mixed_writes_fail_closed() {
        let mut headers = HeaderMap::new();
        headers.insert(
            "x-cash-burst-session-id",
            HeaderValue::from_static("session"),
        );
        let request = json!({
            "model":"claude-sonnet-4-6", "tools":[{"name":"tool","cache_control":{"type":"ephemeral","ttl":"1h"}}],
            "system":[{"type":"text","text":"system","cache_control":{"type":"ephemeral","ttl":"1h"}}],
            "messages":[{"role":"user","content":[{"type":"text","text":"question","cache_control":{"type":"ephemeral"}}]}]
        });
        let facts = Anthropic.inspect_request(&request, &headers).unwrap();
        assert_eq!(facts.ttl_secs, 300);
        assert!(!facts.profile.cache_write_price_known);
        assert_eq!(cache_marker_ttls(&request).unwrap(), vec![3600, 3600, 300]);
    }

    #[test]
    fn one_hour_marker_uses_one_hour_write_price() {
        let profile = model_profile(
            ProviderKind::AnthropicMessages,
            "claude-sonnet-4-6",
            Some(3600),
        )
        .unwrap();
        assert_eq!(profile.cache_write_micro_usd_per_million_tokens, 6_000_000);
    }

    #[test]
    fn usage_sums_all_billed_iterations_and_requires_explicit_cache_counter() {
        let usage = Anthropic
            .usage_from_json(&json!({
                "type":"message",
                "usage":{
                    "iterations":[
                        {"input_tokens":100,"output_tokens":5,"cache_read_input_tokens":0,"cache_creation_input_tokens":7},
                        {"input_tokens":50,"output_tokens":3,"cache_read_input_tokens":25,"cache_creation_input_tokens":2}
                    ]
                }
            }))
            .unwrap();
        assert_eq!(usage.input_tokens, 150);
        assert_eq!(usage.output_tokens, 8);
        assert_eq!(usage.cache_read_tokens, 25);
        assert_eq!(usage.cache_write_tokens, 9);
        assert_eq!(usage.iteration_count, 2);
        assert!(usage.cache_read_reported);

        let without_counter = Anthropic
            .usage_from_json(&json!({
                "type":"message",
                "usage":{"input_tokens":100,"output_tokens":5}
            }))
            .unwrap();
        assert!(!without_counter.cache_read_reported);
    }

    #[test]
    fn native_compaction_adds_documented_edit_and_beta_without_overriding_callers() {
        let mut request_headers = HeaderMap::new();
        request_headers.insert(
            "x-cash-burst-session-id",
            HeaderValue::from_static("session"),
        );
        let request = json!({
            "model":"claude-sonnet-4-6",
            "messages":[{"role":"user","content":"x".repeat(160_000)}]
        });
        let facts = Anthropic
            .inspect_request(&request, &request_headers)
            .unwrap();
        let NativeCompactionRequest::Injected { body, headers } = Anthropic
            .prepare_native_compaction(&facts, &HeaderMap::new())
            .unwrap()
        else {
            panic!("long Anthropic requests should support native compaction");
        };
        assert_eq!(
            body["context_management"],
            json!({"edits":[{"type":"compact_20260112"}]})
        );
        assert_eq!(headers.get("anthropic-beta").unwrap(), "compact-2026-01-12");

        let caller = json!({
            "model":"claude-sonnet-4-6",
            "messages":[{"role":"user","content":"x".repeat(160_000)}],
            "context_management":{"edits":[]}
        });
        let caller_facts = Anthropic
            .inspect_request(&caller, &request_headers)
            .unwrap();
        assert_eq!(
            Anthropic
                .prepare_native_compaction(&caller_facts, &HeaderMap::new())
                .unwrap(),
            NativeCompactionRequest::CallerConfigured
        );
        assert!(Anthropic.native_compaction_observed(&json!({
            "type":"message",
            "content":[{"type":"compaction","summary":"opaque"}]
        })));
    }

    #[test]
    fn foreground_native_extraction_keeps_only_safe_compaction_block() {
        let items = Anthropic
            .native_compaction_items(&json!({
                "content":[
                    {"type":"compaction","content":"summary"},
                    {"type":"text","text":"assistant transcript"}
                ]
            }))
            .unwrap()
            .unwrap();
        assert_eq!(
            items,
            vec![json!({"type":"compaction","content":"summary"})]
        );
        assert!(
            Anthropic
                .native_compaction_items(&json!({
                    "content":[{"type":"compaction","content":"Bearer secret"}]
                }))
                .is_err()
        );
        assert!(
            Anthropic
                .native_compaction_items(&json!({
                    "content":[{"type":"compaction","content":null}]
                }))
                .is_err()
        );
    }

    #[test]
    fn checkpoint_appends_after_exact_anthropic_tool_prefix() {
        let mut headers = HeaderMap::new();
        headers.insert(
            "x-cash-burst-session-id",
            HeaderValue::from_static("session"),
        );
        let request = json!({
            "model":"claude-sonnet-4-6",
            "output_config":{"effort":"low"},
            "system":[{"type":"text","text":"stable","cache_control":{"type":"ephemeral"}}],
            "tools":[{"name":"lookup","description":"stable","input_schema":{"type":"object"}}],
            "messages":[
                {"role":"user","content":"question"},
                {"role":"assistant","content":[{"type":"tool_use","id":"call_1","name":"lookup","input":{}}]},
                {"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":"ok"}]}
            ]
        });
        let facts = Anthropic.inspect_request(&request, &headers).unwrap();
        let checkpoint = Anthropic.checkpoint_request(&facts).unwrap();
        assert_eq!(checkpoint["system"], request["system"]);
        assert_eq!(checkpoint["tools"], request["tools"]);
        let original_messages = request["messages"].as_array().unwrap();
        let checkpoint_messages = checkpoint["messages"].as_array().unwrap();
        assert_eq!(
            &checkpoint_messages[..original_messages.len()],
            original_messages.as_slice()
        );
        assert_eq!(checkpoint_messages.len(), original_messages.len() + 1);
        assert_eq!(checkpoint["max_tokens"], 1024);
        assert_eq!(checkpoint["output_config"]["effort"], "low");
        assert_eq!(checkpoint["output_config"]["format"]["type"], "json_schema");
        assert_eq!(
            checkpoint["output_config"]["format"]["schema"]["additionalProperties"],
            false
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
                whole_request_tokens: 2000,
                cacheable_prefix_tokens: 2000,
                estimated_compacted_input_tokens: 2048,
                observed_total_input_tokens: Some(2000),
                observed_cache_read_tokens: None,
                observed_cache_write_tokens: None,
                cache_write_price_known: true,
                profile: model_profile(
                    ProviderKind::AnthropicMessages,
                    "claude-sonnet-4-20250514",
                    None,
                )
                .unwrap(),
                canonical: Value::Null,
                recent_turns: 2,
                source_lineage: crate::model::SourceLineage {
                    digest: [1; 32],
                    item_count: 5,
                },
                keep_warm_safe: false,
            }
        };
        let checkpoint = Checkpoint {
            facts: vec![],
            decisions: vec![],
            constraints: vec![],
            open_tasks: vec![],
            artifacts: vec![],
            recent_context: "r".into(),
            provider_native_output: Vec::new(),
        };
        let messages = Anthropic.rewrite_request(&facts, &checkpoint, 0).unwrap()["messages"]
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
        assert!(Anthropic.rewrite_request(&orphan, &checkpoint, 0).is_err());
    }
}
