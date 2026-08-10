use super::{
    NativeCompactionRequest, ProviderAdapter, estimated_tokens, explicit_header, model_profile,
    number, source_lineage, ttl_seconds, unconfigured_profile, validate_session_id,
};
use crate::model::{Checkpoint, ProviderKind, RequestFacts, Usage, UsagePricingSemantics};
use http::HeaderMap;
use serde_json::{Value, json};

const CHECKPOINT_INSTRUCTION: &str = "Return only a JSON object with required fields facts, decisions, constraints, open_tasks, artifacts, recent_context. Do not include credentials, secrets, hidden reasoning, or claims unsupported by the conversation.";

fn is_gpt_5_6(model: &str) -> bool {
    matches!(model, "gpt-5.6-terra" | "gpt-5.6-sol" | "gpt-5.6")
}

fn validate_prompt_cache_key(value: Option<&Value>) -> Result<Option<&str>, String> {
    let Some(value) = value else { return Ok(None) };
    let key = value
        .as_str()
        .filter(|key| !key.is_empty())
        .ok_or("prompt_cache_key must be a non-empty string")?;
    if key.len() > 64
        || !key
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
    {
        return Err(
            "prompt_cache_key must use at most 64 ASCII letters, digits, '_' or '-'".into(),
        );
    }
    Ok(Some(key))
}

fn validate_prompt_cache_options(
    value: Option<&Value>,
    model: &str,
) -> Result<Option<String>, String> {
    let Some(value) = value else { return Ok(None) };
    if !is_gpt_5_6(model) {
        return Err("prompt_cache_options is supported only for GPT-5.6".into());
    }
    let options = value
        .as_object()
        .ok_or("prompt_cache_options must be an object")?;
    if options
        .keys()
        .any(|key| !matches!(key.as_str(), "mode" | "ttl"))
    {
        return Err("prompt_cache_options contains an unsupported field".into());
    }
    if let Some(ttl) = options.get("ttl") {
        if ttl.as_str() != Some("30m") {
            return Err("GPT-5.6 prompt_cache_options.ttl must be 30m".into());
        }
    }
    let mode = options.get("mode").map(|mode| {
        mode.as_str()
            .ok_or("prompt_cache_options.mode must be implicit or explicit")
    });
    let mode = match mode {
        None => None,
        Some(Ok(mode @ ("implicit" | "explicit"))) => Some(mode.to_owned()),
        Some(Ok(_)) => return Err("prompt_cache_options.mode must be implicit or explicit".into()),
        Some(Err(error)) => return Err(error.into()),
    };
    Ok(mode)
}

fn validate_prompt_cache_breakpoints(value: &Value) -> Result<bool, String> {
    match value {
        Value::Array(values) => values.iter().try_fold(false, |found, value| {
            Ok(found || validate_prompt_cache_breakpoints(value)?)
        }),
        Value::Object(object) => {
            let own = if let Some(breakpoint) = object.get("prompt_cache_breakpoint") {
                let breakpoint = breakpoint
                    .as_object()
                    .ok_or("prompt_cache_breakpoint must be an object")?;
                if breakpoint.keys().any(|key| key != "mode")
                    || breakpoint.get("mode").and_then(Value::as_str) != Some("explicit")
                {
                    return Err(
                        "prompt_cache_breakpoint.mode must be explicit and contain no other fields"
                            .into(),
                    );
                }
                true
            } else {
                false
            };
            object.values().try_fold(own, |found, value| {
                Ok(found || validate_prompt_cache_breakpoints(value)?)
            })
        }
        _ => Ok(false),
    }
}

fn breakpoint_supported(value: &Value) -> bool {
    matches!(
        value.get("type").and_then(Value::as_str),
        Some(
            "input_text"
                | "input_image"
                | "input_file"
                | "text"
                | "image_url"
                | "input_audio"
                | "audio"
                | "file"
        )
    )
}

fn mark_breakpoint(value: &mut Value) -> bool {
    if let Some(content) = value.get_mut("content") {
        if let Some(parts) = content.as_array_mut() {
            if let Some(part) = parts
                .iter_mut()
                .rev()
                .find(|part| breakpoint_supported(part))
            {
                part["prompt_cache_breakpoint"] = json!({"mode": "explicit"});
                return true;
            }
        }
    }
    if breakpoint_supported(value) {
        value["prompt_cache_breakpoint"] = json!({"mode": "explicit"});
        return true;
    }
    false
}

fn is_native_compaction_item(item: &Value) -> bool {
    matches!(
        item.get("type").and_then(Value::as_str),
        Some("compaction" | "compaction_summary" | "context_compaction")
    ) && item
        .get("encrypted_content")
        .and_then(Value::as_str)
        .is_some_and(|content| !content.is_empty())
}

fn native_compaction_kind(value: &Value) -> bool {
    matches!(
        value.get("type").and_then(Value::as_str),
        Some("compaction" | "compaction_summary" | "context_compaction")
    )
}

fn responses_output(body: &Value) -> Option<&[Value]> {
    body.get("output")
        .and_then(Value::as_array)
        .or_else(|| body.pointer("/response/output").and_then(Value::as_array))
        .map(Vec::as_slice)
}

/// Extract only opaque native items from the provider's output list. The
/// caller narrows envelopes to `output` (or an SSE `item`) first; deliberately
/// do not recurse through arbitrary transcript fields.
fn collect_native_compaction_items(body: &Value) -> Result<Vec<Value>, String> {
    let mut output = Vec::new();
    let candidates: Vec<&Value> = match body {
        Value::Array(values) => values.iter().collect(),
        Value::Object(_) => vec![body],
        _ => return Ok(output),
    };
    for item in candidates {
        if !native_compaction_kind(item) {
            continue;
        }
        if !is_native_compaction_item(item) {
            return Err("native compaction item is missing opaque encrypted_content".into());
        }
        if !output.iter().any(|existing| existing == item) {
            output.push(item.clone());
        }
    }
    Ok(output)
}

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
            "facts",
            "decisions",
            "constraints",
            "open_tasks",
            "artifacts",
            "recent_context"
        ],
        "additionalProperties": false
    })
}

fn chat_checkpoint_format() -> Value {
    json!({
        "type": "json_schema",
        "json_schema": {
            "name": "cash_burst_checkpoint",
            "strict": true,
            "schema": checkpoint_schema()
        }
    })
}

fn rewrite_chat_messages(
    messages: &mut Vec<Value>,
    recent_turns: usize,
    checkpoint: &Checkpoint,
) -> Result<(), String> {
    if messages.len() <= recent_turns {
        return Err("insufficient turns to safely rewrite".into());
    }
    let mut uses = std::collections::BTreeMap::new();
    let mut results = std::collections::BTreeMap::new();
    for (turn_index, message) in messages.iter().enumerate() {
        if message.get("function_call").is_some()
            || message.get("role").and_then(Value::as_str) == Some("function")
        {
            return Err("legacy Chat function transactions cannot be safely rewritten".into());
        }
        match message.get("role").and_then(Value::as_str) {
            Some("assistant") if message.get("tool_calls").is_some() => {
                let calls = message
                    .get("tool_calls")
                    .and_then(Value::as_array)
                    .ok_or("Chat tool_calls must be an array")?;
                for call in calls {
                    let id = call
                        .get("id")
                        .and_then(Value::as_str)
                        .filter(|id| !id.is_empty())
                        .ok_or("Chat tool call missing id")?;
                    if uses.insert(id.to_owned(), turn_index).is_some() {
                        return Err("duplicate Chat tool call".into());
                    }
                }
            }
            Some("tool") => {
                let id = message
                    .get("tool_call_id")
                    .and_then(Value::as_str)
                    .filter(|id| !id.is_empty())
                    .ok_or("Chat tool result missing tool_call_id")?;
                if results.insert(id.to_owned(), turn_index).is_some() {
                    return Err("duplicate Chat tool result".into());
                }
            }
            _ => {}
        }
    }
    if uses.len() != results.len() || uses.keys().any(|id| !results.contains_key(id)) {
        return Err("orphaned Chat tool transaction".into());
    }
    let mut tail_start = messages.len() - recent_turns;
    let mut protected = vec![false; messages.len()];
    for (id, use_turn) in uses {
        let result_turn = results[&id];
        if result_turn <= use_turn {
            return Err("invalid Chat tool transaction order".into());
        }
        if use_turn < tail_start && result_turn >= tail_start {
            tail_start = use_turn;
        }
        for retained in &mut protected[use_turn..=result_turn] {
            *retained = true;
        }
    }
    let tail = messages.split_off(tail_start);
    let kept = messages
        .drain(..)
        .enumerate()
        .filter_map(|(index, turn)| {
            let stable_role = matches!(
                turn.get("role").and_then(Value::as_str),
                Some("system" | "developer")
            );
            (stable_role || protected[index]).then_some(turn)
        })
        .collect();
    *messages = kept;
    messages.push(json!({
        "role": "system",
        "content": format!(
            "[Cash Burst validated checkpoint]\n{}",
            serde_json::to_string(checkpoint).map_err(|_| "checkpoint serialization")?
        )
    }));
    messages.extend(tail);
    Ok(())
}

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
        let native_value = validate_prompt_cache_key(body.get("prompt_cache_key"))?;
        let native = self
            .allow_prompt_cache_key
            .then(|| native_value.map(str::to_owned))
            .flatten();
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
        let kind = if self.chat {
            ProviderKind::OpenAiChat
        } else {
            ProviderKind::OpenAiResponses
        };
        if !self.chat
            && (body.get("previous_response_id").is_some() || body.get("conversation").is_some())
        {
            // Prefix lineage is stateless: a provider-side ancestor could add
            // input semantics we cannot bind to the client transcript.
            return Err(
                "Responses previous_response_id and conversation state are unsupported".into(),
            );
        }
        let current_options = body.get("prompt_cache_options");
        let legacy_retention = body.get("prompt_cache_retention");
        if current_options.is_some() && legacy_retention.is_some() {
            return Err("prompt_cache_options and prompt_cache_retention are incompatible".into());
        }
        let is_gpt_5_6 = is_gpt_5_6(&model);
        let ttl = if current_options.is_some() {
            validate_prompt_cache_options(current_options, &model)?;
            Some(1800)
        } else if let Some(retention) = legacy_retention {
            if is_gpt_5_6 {
                return Err("prompt_cache_retention is not supported for GPT-5.6".into());
            }
            ttl_seconds(Some(retention), kind)?
        } else {
            None
        };
        let profile = model_profile(kind, &model, ttl)
            .unwrap_or_else(|_| unconfigured_profile(&model, ttl.unwrap_or(1800)));
        let lineage = source_lineage(kind, body)?;
        let mut facts = RequestFacts {
            provider: kind,
            model,
            session_id,
            stream: body.get("stream").and_then(Value::as_bool).unwrap_or(false),
            ttl_secs: profile.ttl_secs,
            whole_request_tokens: estimated_tokens(body),
            cacheable_prefix_tokens: 0,
            estimated_compacted_input_tokens: profile.estimated_compacted_input_tokens,
            observed_total_input_tokens: None,
            observed_cache_read_tokens: None,
            observed_cache_write_tokens: None,
            cache_write_price_known: true,
            profile,
            canonical: body.clone(),
            recent_turns: 2,
            source_lineage: lineage,
            keep_warm_safe: false,
        };
        self.refresh_estimates(&mut facts)?;
        Ok(facts)
    }
    fn prepare_prompt_cache(
        &self,
        facts: &RequestFacts,
        body: &Value,
        stable_key: &str,
    ) -> Result<Value, String> {
        // GPT-5.6 is the only supported model family with explicit cache
        // controls. Older models keep their caller-owned wire shape intact.
        if !is_gpt_5_6(&facts.model) {
            return Ok(body.clone());
        }
        validate_prompt_cache_key(body.get("prompt_cache_key"))?;
        if stable_key.is_empty()
            || stable_key.len() > 64
            || !stable_key
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
        {
            return Err("derived prompt cache key is invalid".into());
        }
        let caller_options_present = body.get("prompt_cache_options").is_some();
        let caller_mode =
            validate_prompt_cache_options(body.get("prompt_cache_options"), &facts.model)?;
        let mut prepared = body.clone();
        let object = prepared
            .as_object_mut()
            .ok_or("OpenAI request must be an object")?;
        if !object.contains_key("prompt_cache_key") {
            object.insert("prompt_cache_key".into(), Value::String(stable_key.into()));
        }

        let (existing_breakpoint, marked) = {
            let input = object
                .get_mut(self.key())
                .ok_or("OpenAI request is missing conversation input")?;
            let existing_breakpoint = validate_prompt_cache_breakpoints(input)?;
            // Caller-owned options/breakpoints are never overwritten.  In
            // particular, implicit mode remains implicit: adding a breakpoint
            // there would create an extra paid cache write and change semantics.
            if caller_options_present
                || caller_mode.is_some()
                || existing_breakpoint
                || facts.cacheable_prefix_tokens < facts.profile.minimum_cacheable_tokens
            {
                (existing_breakpoint, false)
            } else {
                let items = input
                    .as_array_mut()
                    .ok_or("OpenAI conversation input must be an array")?;
                let tail = facts.recent_turns.min(items.len());
                if items.len() <= tail {
                    (existing_breakpoint, false)
                } else {
                    let stable_index = items.len() - tail - 1;
                    (
                        existing_breakpoint,
                        mark_breakpoint(&mut items[stable_index]),
                    )
                }
            }
        };
        // Caller-owned options/breakpoints are never overwritten.  In
        // particular, implicit mode remains implicit: adding a breakpoint
        // there would create an extra paid cache write and change semantics.
        if caller_options_present || caller_mode.is_some() || existing_breakpoint || !marked {
            return Ok(prepared);
        }
        object.insert(
            "prompt_cache_options".into(),
            json!({"mode": "explicit", "ttl": "30m"}),
        );
        Ok(prepared)
    }
    fn usage_from_json(&self, body: &Value) -> Option<Usage> {
        let u = body
            .get("usage")
            .or_else(|| body.pointer("/response/usage"))?;
        let cached = u.pointer(if self.chat {
            "/prompt_tokens_details/cached_tokens"
        } else {
            "/input_tokens_details/cached_tokens"
        });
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
            cache_read_tokens: number(cached).unwrap_or(0),
            cache_write_tokens: number(u.get("cache_write_tokens"))
                .or_else(|| number(u.pointer("/input_tokens_details/cache_write_tokens")))
                .unwrap_or(0),
            cache_read_reported: cached.is_some(),
            iteration_count: 1,
            pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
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
        if !self.chat {
            let source = f
                .canonical
                .as_object()
                .ok_or_else(|| "request must be object".to_string())?;
            const ALLOWED: &[&str] = &[
                "model",
                "input",
                "instructions",
                "tools",
                "parallel_tool_calls",
                "reasoning",
                "service_tier",
                "prompt_cache_key",
                "prompt_cache_options",
                "text",
            ];
            let mut compact = serde_json::Map::new();
            for key in ALLOWED {
                if let Some(value) = source.get(*key) {
                    compact.insert((*key).to_owned(), value.clone());
                }
            }
            if !compact.contains_key("model") || !compact.contains_key("input") {
                return Err("unsupported conversation shape".into());
            }
            if let Some(text) = compact.get_mut("text") {
                text.as_object_mut()
                    .ok_or_else(|| "Responses text configuration must be an object".to_string())?
                    .remove("format");
            }
            return Ok(Value::Object(compact));
        }
        let mut v = f.canonical.clone();
        let a = v
            .as_object_mut()
            .ok_or_else(|| "request must be object".to_string())?;
        // ChatGPT Codex is SSE-first.  Preserve the request's transport mode
        // and let the background consumer validate its native terminal event.
        a.insert("stream".into(), Value::Bool(f.stream));
        let output_limit = u64::try_from(f.profile.expected_output_tokens)
            .ok()
            .filter(|limit| *limit > 0)
            .ok_or_else(|| "checkpoint output bound must be positive".to_string())?;
        if self.chat {
            let messages = a
                .get_mut("messages")
                .and_then(Value::as_array_mut)
                .ok_or_else(|| "unsupported conversation shape".to_string())?;
            messages.push(json!({"role":"user","content":CHECKPOINT_INSTRUCTION}));
            a.insert("response_format".into(), chat_checkpoint_format());
            a.insert("max_completion_tokens".into(), output_limit.into());
        }
        Ok(v)
    }
    fn rewrite_request(
        &self,
        f: &RequestFacts,
        c: &Checkpoint,
        checkpoint_source_items: usize,
    ) -> Result<Value, String> {
        let mut v = f.canonical.clone();
        let turns = v
            .get_mut(self.key())
            .and_then(Value::as_array_mut)
            .ok_or_else(|| "unsupported conversation shape".to_string())?;
        if self.chat {
            rewrite_chat_messages(turns, f.recent_turns, c)?;
            return Ok(v);
        }
        if !c.provider_native_output.is_empty() {
            // A native compaction result is the provider's canonical next
            // context window.  It replaces the checkpoint source exactly;
            // only client items appended after that source may follow it.
            // Session admission has already cryptographically bound this
            // source count to the request lineage.
            if checkpoint_source_items == 0 || turns.len() <= checkpoint_source_items {
                return Err("request does not safely extend checkpoint source".into());
            }
            let suffix = turns.split_off(checkpoint_source_items);
            turns.clear();
            turns.extend(c.provider_native_output.iter().cloned());
            // A conforming stateless client may already have appended the
            // provider response (including the compaction item) to its local
            // input. Do not send that opaque item twice; preserve every other
            // client-owned suffix item verbatim.
            turns.extend(
                suffix
                    .into_iter()
                    .filter(|item| !c.provider_native_output.iter().any(|native| native == item)),
            );
            return Ok(v);
        }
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
        turns.push(json!({"role":"system","content":[{"type":"input_text","text":format!("[Cash Burst validated checkpoint]\\n{checkpoint}")} ]}));
        turns.extend(tail);
        Ok(v)
    }
    fn checkpoint_from_json(&self, body: &Value) -> Result<Checkpoint, String> {
        if !self.chat {
            let output = body
                .get("output")
                .and_then(Value::as_array)
                .filter(|output| !output.is_empty())
                .or_else(|| {
                    body.pointer("/response/output")
                        .and_then(Value::as_array)
                        .filter(|output| !output.is_empty())
                })
                .ok_or("checkpoint response missing provider-native output")?;
            if !output.iter().all(Value::is_object) || !output.iter().any(is_native_compaction_item)
            {
                return Err(
                    "checkpoint response contains unsupported provider-native output".into(),
                );
            }
            return Ok(Checkpoint {
                facts: Vec::new(),
                decisions: Vec::new(),
                constraints: Vec::new(),
                open_tasks: Vec::new(),
                artifacts: Vec::new(),
                recent_context: String::new(),
                provider_native_output: output.to_vec(),
            });
        }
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
    fn prepare_native_compaction(
        &self,
        facts: &RequestFacts,
        headers: &HeaderMap,
    ) -> Result<NativeCompactionRequest, String> {
        // Native context management is a Responses API feature. Chat
        // Completions has no equivalent wire contract, so it fails closed.
        if self.chat || !matches!(facts.provider, ProviderKind::OpenAiResponses) {
            return Ok(NativeCompactionRequest::Unsupported);
        }
        // The ChatGPT OAuth backend is a distinct Responses route. The
        // recorded native probe returned `unsupported_value` for
        // `compact_threshold`, so this route has no usable foreground native
        // contract. Do not spend a real user turn on a requested-only
        // negotiation: the supported provider compaction endpoint is selected
        // after the same cache-burst evidence.
        // The account-id header is the explicit route discriminator already
        // required by `openai_route`; it never contains a credential value.
        if headers.contains_key("chatgpt-account-id") {
            return Ok(NativeCompactionRequest::StandaloneOnly);
        }
        // Native foreground compaction is stateless only. A provider-owned
        // ancestor/conversation cannot be cryptographically associated with
        // the local transcript, so leave stateful requests byte-for-byte
        // untouched rather than guessing how to install a compacted item.
        if facts.canonical.get("previous_response_id").is_some()
            || facts.canonical.get("conversation").is_some()
        {
            return Ok(NativeCompactionRequest::Unsupported);
        }
        let mut body = facts
            .canonical
            .clone()
            .as_object()
            .cloned()
            .map(Value::Object)
            .ok_or_else(|| "Responses request must be an object".to_string())?;
        if body.get("context_management").is_some() {
            return Ok(NativeCompactionRequest::CallerConfigured);
        }
        // The threshold is intentionally tied to the last provider-observed
        // context size. The next appended foreground turn crosses it in the
        // normal transcript flow; this is only an admission hint and never a
        // promise about provider cache retention.
        let threshold = facts
            .observed_total_input_tokens
            .unwrap_or(facts.whole_request_tokens)
            .max(1);
        body["context_management"] = json!([{
            "type": "compaction",
            "compact_threshold": threshold
        }]);
        // The ChatGPT OAuth Responses-lite backend rejects server-side
        // compaction negotiation.  Remove only this backend selector when we
        // explicitly inject the native Responses compaction contract.  The
        // caller's configured/unsupported requests return before this point,
        // so their forwarded headers remain byte-for-byte untouched.
        let mut forwarded_headers = headers.clone();
        forwarded_headers.remove("x-openai-internal-codex-responses-lite");
        Ok(NativeCompactionRequest::Injected {
            body,
            headers: forwarded_headers,
        })
    }
    fn native_compaction_observed(&self, body: &Value) -> bool {
        fn walk(value: &Value) -> bool {
            match value {
                Value::Array(values) => values.iter().any(walk),
                Value::Object(map) => {
                    let native = matches!(
                        map.get("type").and_then(Value::as_str),
                        Some("compaction" | "compaction_summary" | "context_compaction")
                    );
                    native || map.values().any(walk)
                }
                _ => false,
            }
        }
        !self.chat && walk(body)
    }
    fn native_compaction_items(&self, body: &Value) -> Result<Option<Vec<Value>>, String> {
        if self.chat {
            return Ok(None);
        }
        // Only Responses payloads have this contract.  Chat Completions and
        // arbitrary nested client content must never be persisted as native
        // state merely because a string happens to contain "compaction".
        let source = if let Some(output) = responses_output(body) {
            Value::Array(output.to_vec())
        } else if body.get("item").is_some_and(native_compaction_kind) {
            body.get("item").cloned().unwrap_or(Value::Null)
        } else {
            return Ok(None);
        };
        let items = collect_native_compaction_items(&source)?;
        Ok((!items.is_empty()).then_some(items))
    }
    fn keep_warm_safe(&self, body: &Value) -> bool {
        if body.get("store").and_then(Value::as_bool) != Some(false)
            || body.get("previous_response_id").is_some()
            || body.get("conversation").is_some()
            || body.get("background").and_then(Value::as_bool) == Some(true)
            || body
                .get("tools")
                .is_some_and(|tools| !tools.as_array().is_some_and(Vec::is_empty))
        {
            return false;
        }
        body.get(self.key())
            .and_then(Value::as_array)
            .is_some_and(|items| {
                !items.iter().any(|item| {
                    item.get("role").and_then(Value::as_str) == Some("tool")
                        || matches!(
                            item.get("type").and_then(Value::as_str),
                            Some(
                                "function_call"
                                    | "function_call_output"
                                    | "computer_call"
                                    | "computer_call_output"
                                    | "custom_tool_call"
                                    | "custom_tool_call_output"
                            )
                        )
                        || item.get("tool_calls").is_some()
                })
            })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use http::{HeaderMap, HeaderValue};
    use serde_json::json;

    fn headers() -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert(
            "x-cash-burst-session-id",
            HeaderValue::from_static("session"),
        );
        headers
    }

    #[test]
    fn gpt_5_6_accepts_only_current_30_minute_option() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request =
            json!({"model":"gpt-5.6-terra","input":[],"prompt_cache_options":{"ttl":"30m"}});
        assert_eq!(
            adapter
                .inspect_request(&request, &headers())
                .unwrap()
                .ttl_secs,
            1800
        );
        for request in [
            json!({"model":"gpt-5.6-terra","input":[],"prompt_cache_options":{"ttl":"1h"}}),
            json!({"model":"gpt-5.6-terra","input":[],"prompt_cache_retention":"in_memory"}),
            json!({"model":"gpt-4.1","input":[],"prompt_cache_options":{"ttl":"30m"}}),
            json!({"model":"gpt-5.6-terra","input":[],"prompt_cache_options":{"ttl":"30m"},"prompt_cache_retention":"24h"}),
        ] {
            assert!(adapter.inspect_request(&request, &headers()).is_err());
        }
    }

    #[test]
    fn gpt_5_6_injects_stable_key_and_explicit_prefix_breakpoint() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({
            "model":"gpt-5.6-terra",
            "input":[
                {"role":"user","content":[{"type":"input_text","text":"x".repeat(5000)}]},
                {"role":"assistant","content":[{"type":"output_text","text":"old"}]},
                {"role":"user","content":[{"type":"input_text","text":"changing suffix"}]}
            ]
        });
        let facts = adapter.inspect_request(&request, &headers()).unwrap();
        let prepared = adapter
            .prepare_prompt_cache(&facts, &request, "stable-session-key")
            .unwrap();
        assert_eq!(prepared["prompt_cache_key"], "stable-session-key");
        assert_eq!(
            prepared["prompt_cache_options"],
            json!({"mode":"explicit", "ttl":"30m"})
        );
        assert_eq!(
            prepared["input"][0]["content"][0]["prompt_cache_breakpoint"],
            json!({"mode":"explicit"})
        );
        assert!(
            prepared["input"][2]["content"][0]
                .get("prompt_cache_breakpoint")
                .is_none()
        );
        assert_eq!(
            prepared["input"][2]["content"][0]["text"],
            "changing suffix"
        );
    }

    #[test]
    fn gpt_5_6_preserves_caller_cache_controls_and_rejects_incompatible_fields() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let caller = json!({
            "model":"gpt-5.6-terra",
            "prompt_cache_key":"caller-key",
            "prompt_cache_options":{"mode":"implicit","ttl":"30m"},
            "input":[
                {"role":"user","content":[{"type":"input_text","text":"x".repeat(5000),"prompt_cache_breakpoint":{"mode":"explicit"}}]},
                {"role":"assistant","content":[{"type":"output_text","text":"old"}]},
                {"role":"user","content":[{"type":"input_text","text":"suffix"}]}
            ]
        });
        let facts = adapter.inspect_request(&caller, &headers()).unwrap();
        let prepared = adapter
            .prepare_prompt_cache(&facts, &caller, "derived-key")
            .unwrap();
        assert_eq!(prepared, caller);
        assert!(
            adapter
                .inspect_request(
                    &json!({
                        "model":"gpt-5.6-terra",
                        "prompt_cache_options":{"mode":"explicit","unexpected":true},
                        "input":[]
                    }),
                    &headers()
                )
                .is_err()
        );
        let malformed_breakpoint = json!({
            "model":"gpt-5.6-terra",
            "input":[
                {"role":"user","content":[{"type":"input_text","text":"x".repeat(5000),"prompt_cache_breakpoint":{"mode":"implicit"}}]},
                {"role":"assistant","content":[{"type":"output_text","text":"old"}]},
                {"role":"user","content":[{"type":"input_text","text":"suffix"}]}
            ]
        });
        let malformed_facts = adapter
            .inspect_request(&malformed_breakpoint, &headers())
            .unwrap();
        assert!(
            adapter
                .prepare_prompt_cache(&malformed_facts, &malformed_breakpoint, "derived-key")
                .is_err()
        );
    }

    #[test]
    fn legacy_default_uses_earliest_in_memory_bound() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({"model":"gpt-4.1","input":[]});
        assert_eq!(
            adapter
                .inspect_request(&request, &headers())
                .unwrap()
                .ttl_secs,
            300
        );
    }

    #[test]
    fn responses_native_compaction_is_injected_without_overwriting_callers() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({
            "model":"gpt-5.6-terra",
            "input":[{"role":"user","content":"history"}],
            "stream":true
        });
        let mut facts = adapter.inspect_request(&request, &headers()).unwrap();
        facts.observed_total_input_tokens = Some(12_345);
        let NativeCompactionRequest::Injected {
            body,
            headers: forwarded_headers,
        } = adapter
            .prepare_native_compaction(&facts, &HeaderMap::new())
            .unwrap()
        else {
            panic!("Responses should support native compaction");
        };
        assert_eq!(
            body["context_management"],
            json!([{
                "type":"compaction",
                "compact_threshold":12_345
            }])
        );
        assert!(forwarded_headers.is_empty());

        let caller = json!({
            "model":"gpt-5.6-terra",
            "input":[],
            "context_management":{"mode":"caller-owned"}
        });
        let caller_facts = adapter.inspect_request(&caller, &headers()).unwrap();
        assert_eq!(
            adapter
                .prepare_native_compaction(&caller_facts, &HeaderMap::new())
                .unwrap(),
            NativeCompactionRequest::CallerConfigured
        );
        assert_eq!(
            OpenAi {
                chat: true,
                allow_prompt_cache_key: false
            }
            .prepare_native_compaction(&facts, &HeaderMap::new())
            .unwrap(),
            NativeCompactionRequest::Unsupported
        );
    }

    #[test]
    fn responses_native_compaction_drops_only_codex_responses_lite_header_when_injected() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({
            "model":"gpt-5.6-terra",
            "input":[{"role":"user","content":"history"}]
        });
        let facts = adapter.inspect_request(&request, &headers()).unwrap();
        let mut request_headers = HeaderMap::new();
        request_headers.insert(
            "x-openai-internal-codex-responses-lite",
            HeaderValue::from_static("1"),
        );
        request_headers.insert(
            "authorization",
            HeaderValue::from_static("Bearer opaque-test-token"),
        );
        request_headers.insert("x-request-trace", HeaderValue::from_static("trace-1"));
        let NativeCompactionRequest::Injected {
            headers: forwarded, ..
        } = adapter
            .prepare_native_compaction(&facts, &request_headers)
            .unwrap()
        else {
            panic!("Responses should support native compaction");
        };
        assert!(!forwarded.contains_key("x-openai-internal-codex-responses-lite"));
        assert_eq!(
            forwarded.get("authorization"),
            request_headers.get("authorization")
        );
        assert_eq!(
            forwarded.get("x-request-trace"),
            request_headers.get("x-request-trace")
        );
    }

    #[test]
    fn chatgpt_oauth_route_fails_closed_to_real_compaction_endpoint() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({
            "model":"gpt-5.6-terra",
            "input":[{"role":"user","content":"history"}]
        });
        let facts = adapter.inspect_request(&request, &headers()).unwrap();
        let mut route_headers = HeaderMap::new();
        route_headers.insert(
            "chatgpt-account-id",
            HeaderValue::from_static("account-id-not-a-credential"),
        );
        route_headers.insert(
            "authorization",
            HeaderValue::from_static("Bearer opaque-test-token"),
        );
        assert_eq!(
            adapter
                .prepare_native_compaction(&facts, &route_headers)
                .unwrap(),
            NativeCompactionRequest::StandaloneOnly
        );
    }

    #[test]
    fn responses_native_compaction_preserves_headers_when_not_injected() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let mut request_headers = HeaderMap::new();
        request_headers.insert(
            "x-openai-internal-codex-responses-lite",
            HeaderValue::from_static("1"),
        );
        request_headers.insert("x-request-trace", HeaderValue::from_static("trace-2"));
        let original_headers = request_headers.clone();

        let caller = json!({
            "model":"gpt-5.6-terra",
            "input":[],
            "context_management":{"mode":"caller-owned"}
        });
        let caller_facts = adapter.inspect_request(&caller, &headers()).unwrap();
        assert_eq!(
            adapter
                .prepare_native_compaction(&caller_facts, &request_headers)
                .unwrap(),
            NativeCompactionRequest::CallerConfigured
        );
        assert_eq!(request_headers, original_headers);

        let chat = OpenAi {
            chat: true,
            allow_prompt_cache_key: false,
        };
        let unsupported = json!({
            "model":"gpt-5.6-terra",
            "messages":[{"role":"user","content":"history"}]
        });
        let unsupported_facts = chat.inspect_request(&unsupported, &headers()).unwrap();
        assert_eq!(
            chat.prepare_native_compaction(&unsupported_facts, &request_headers)
                .unwrap(),
            NativeCompactionRequest::Unsupported
        );
        assert_eq!(request_headers, original_headers);
    }

    #[test]
    fn responses_native_compaction_observation_is_read_only() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        assert!(adapter.native_compaction_observed(&json!({
            "type":"response.completed",
            "output":[{"type":"compaction","encrypted_content":"opaque"}]
        })));
        assert!(!adapter.native_compaction_observed(&json!({
            "type":"response.completed",
            "output":[{"type":"message","content":"normal"}]
        })));
    }

    #[test]
    fn responses_compact_request_is_unary_and_allowlisted() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({
            "model": "gpt-5.6-terra",
            "instructions": "stable developer instructions",
            "input": [
                {"role":"user","content":[{"type":"input_text","text":"first"}]},
                {"role":"assistant","content":[{"type":"output_text","text":"second"}]}
            ],
            "text": {"verbosity": "low", "format": {"type": "text"}},
            "prompt_cache_key":"session",
            "prompt_cache_options":{"mode":"explicit","ttl":"30m"},
            "stream":true,
            "store":false,
            "include":["reasoning.encrypted_content"],
            "tool_choice":"auto",
            "client_metadata":{"private":"no"}
        });
        let facts = adapter.inspect_request(&request, &headers()).unwrap();
        let checkpoint = adapter.checkpoint_request(&facts).unwrap();
        assert_eq!(checkpoint["instructions"], request["instructions"]);
        assert_eq!(checkpoint["input"], request["input"]);
        assert_eq!(checkpoint["text"]["verbosity"], "low");
        assert!(checkpoint["text"].get("format").is_none());
        assert_eq!(
            checkpoint["prompt_cache_options"],
            request["prompt_cache_options"]
        );
        for forbidden in [
            "stream",
            "store",
            "include",
            "tool_choice",
            "client_metadata",
        ] {
            assert!(checkpoint.get(forbidden).is_none());
        }
    }

    #[test]
    fn responses_rejects_server_side_conversation_ancestors() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        for request in [
            json!({
                "model":"gpt-5.6-terra",
                "previous_response_id":"resp_ancestor",
                "input":[]
            }),
            json!({
                "model":"gpt-5.6-terra",
                "conversation":"conv_ancestor",
                "input":[]
            }),
        ] {
            assert!(adapter.inspect_request(&request, &headers()).is_err());
        }
    }

    #[test]
    fn responses_compaction_output_is_replayed_verbatim() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({"model":"gpt-5.6-terra","input":[
            {"role":"user","content":"old"}, {"role":"assistant","content":"old answer"},
            {"role":"user","content":"tail"}
        ]});
        let mut facts = adapter.inspect_request(&request, &headers()).unwrap();
        facts.recent_turns = 1;
        let checkpoint = adapter
            .checkpoint_from_json(
                &json!({"output":[{"type":"compaction","encrypted_content":"opaque"}]}),
            )
            .unwrap();
        let rewritten = adapter.rewrite_request(&facts, &checkpoint, 2).unwrap();
        assert_eq!(
            rewritten["input"],
            json!([
                {"type":"compaction","encrypted_content":"opaque"},
                {"role":"user","content":"tail"}
            ])
        );
        let canonical = adapter
            .checkpoint_from_json(&json!({"output":[
                {"type":"message","id":"item_1","content":"canonical context"},
                {"type":"compaction","encrypted_content":"opaque"}
            ]}))
            .unwrap();
        let canonical_rewrite = adapter.rewrite_request(&facts, &canonical, 2).unwrap();
        assert_eq!(
            canonical_rewrite["input"],
            json!([
                {"type":"message","id":"item_1","content":"canonical context"},
                {"type":"compaction","encrypted_content":"opaque"},
                {"role":"user","content":"tail"}
            ])
        );
        assert!(adapter.rewrite_request(&facts, &canonical, 3).is_err());
        assert!(
            adapter
                .checkpoint_from_json(&json!({
                    "output": [],
                    "response": {"output": canonical.provider_native_output}
                }))
                .is_ok()
        );
        assert!(
            adapter
                .checkpoint_from_json(
                    &json!({"output":[{"type":"message","content":"raw history"}]})
                )
                .is_err()
        );
    }

    #[test]
    fn responses_accepts_official_native_compaction_variants_with_encryption() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        for kind in ["compaction", "compaction_summary", "context_compaction"] {
            let output = json!([
                {"type":"message","id":"item_1","content":"canonical context"},
                {"type":kind,"encrypted_content":"opaque"}
            ]);
            let checkpoint = adapter
                .checkpoint_from_json(&json!({"output": output}))
                .unwrap();
            assert_eq!(Value::Array(checkpoint.provider_native_output), output);
        }
        for output in [
            json!([{"type":"unknown_compaction","encrypted_content":"opaque"}]),
            json!([{"type":"context_compaction"}]),
            json!([{"type":"compaction_summary","encrypted_content":""}]),
        ] {
            assert!(
                adapter
                    .checkpoint_from_json(&json!({"output": output}))
                    .is_err()
            );
        }
    }

    #[test]
    fn foreground_native_extraction_drops_response_transcript_and_rejects_bad_items() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let items = adapter
            .native_compaction_items(&json!({
                "output":[
                    {"type":"message","content":"do not persist"},
                    {"type":"compaction","encrypted_content":"opaque"}
                ]
            }))
            .unwrap()
            .unwrap();
        assert_eq!(
            items,
            vec![json!({"type":"compaction","encrypted_content":"opaque"})]
        );
        assert!(
            adapter
                .native_compaction_items(&json!({
                    "output":[{"type":"compaction","encrypted_content":""}]
                }))
                .is_err()
        );
        assert!(
            adapter
                .native_compaction_items(&json!({
                    "output":[],
                    "input":[{"type":"compaction","encrypted_content":"client"}]
                }))
                .unwrap()
                .is_none()
        );
    }

    #[test]
    fn chat_checkpoint_and_rewrite_preserve_complete_tool_transactions() {
        let adapter = OpenAi {
            chat: true,
            allow_prompt_cache_key: false,
        };
        let request = json!({
            "model":"gpt-5.6-terra",
            "messages":[
                {"role":"system","content":"stable"},
                {"role":"user","content":"old"},
                {"role":"assistant","tool_calls":[
                    {"id":"call_1","type":"function","function":{"name":"lookup","arguments":"{}"}}
                ]},
                {"role":"tool","tool_call_id":"call_1","content":"ok"},
                {"role":"user","content":"tail"}
            ],
            "prompt_cache_options":{"ttl":"30m"}
        });
        let mut facts = adapter.inspect_request(&request, &headers()).unwrap();
        let checkpoint_request = adapter.checkpoint_request(&facts).unwrap();
        let original_messages = request["messages"].as_array().unwrap();
        let checkpoint_messages = checkpoint_request["messages"].as_array().unwrap();
        assert_eq!(
            &checkpoint_messages[..original_messages.len()],
            original_messages.as_slice()
        );
        assert_eq!(checkpoint_request["response_format"]["type"], "json_schema");
        assert_eq!(checkpoint_request["max_completion_tokens"], 1024);

        facts.recent_turns = 1;
        let checkpoint = Checkpoint {
            facts: vec![],
            decisions: vec![],
            constraints: vec![],
            open_tasks: vec![],
            artifacts: vec![],
            recent_context: "state".into(),
            provider_native_output: Vec::new(),
        };
        let rewritten = adapter.rewrite_request(&facts, &checkpoint, 0).unwrap();
        let rewritten_messages = rewritten["messages"].as_array().unwrap();
        let use_index = rewritten_messages
            .iter()
            .position(|message| message.get("tool_calls").is_some())
            .unwrap();
        let result_index = rewritten_messages
            .iter()
            .position(|message| message["role"] == "tool")
            .unwrap();
        let checkpoint_index = rewritten_messages
            .iter()
            .position(|message| {
                message["content"]
                    .as_str()
                    .is_some_and(|content| content.starts_with("[Cash Burst"))
            })
            .unwrap();
        assert!(use_index < result_index && result_index < checkpoint_index);

        facts.canonical = json!({
            "model":"gpt-5.6-terra",
            "messages":[
                {"role":"assistant","tool_calls":[
                    {"id":"orphan","type":"function","function":{"name":"lookup","arguments":"{}"}}
                ]},
                {"role":"user","content":"tail"}
            ]
        });
        assert!(adapter.rewrite_request(&facts, &checkpoint, 0).is_err());

        facts.canonical = json!({
            "model":"gpt-5.6-terra",
            "messages":[
                {"role":"assistant","function_call":{"name":"lookup","arguments":"{}"}},
                {"role":"function","name":"lookup","content":"ok"},
                {"role":"user","content":"tail"}
            ]
        });
        assert!(adapter.rewrite_request(&facts, &checkpoint, 0).is_err());
    }

    #[test]
    fn adaptive_shape_separates_prefix_whole_and_bounded_rewrite() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({
            "model":"gpt-5.6-terra",
            "store":false,
            "instructions":"stable",
            "input":[
                {"role":"user","content":"x".repeat(30_000)},
                {"role":"assistant","content":"old answer"},
                {"role":"user","content":"recent"},
                {"role":"assistant","content":"tail"}
            ]
        });
        let facts = adapter.inspect_request(&request, &headers()).unwrap();
        assert!(facts.cacheable_prefix_tokens > 0);
        assert!(facts.cacheable_prefix_tokens < facts.whole_request_tokens);
        assert!(
            facts.estimated_compacted_input_tokens >= facts.profile.expected_output_tokens,
            "summary output cap must be included in the compacted upper bound"
        );
        assert!(facts.estimated_compacted_input_tokens < facts.whole_request_tokens);
    }

    #[test]
    fn adaptive_rejects_unmodeled_long_context_price_tier() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let request = json!({
            "model":"gpt-5.6-sol",
            "store":false,
            "input":[
                {"role":"user","content":"x".repeat(900_000)},
                {"role":"assistant","content":"old"},
                {"role":"user","content":"recent"},
                {"role":"assistant","content":"tail"}
            ]
        });
        let facts = adapter.inspect_request(&request, &headers()).unwrap();
        assert!(facts.whole_request_tokens > 272_000);
        assert!(crate::checkpoint::request_economic_decision(&facts).is_none());
    }

    #[test]
    fn keep_warm_requires_explicit_stateless_tool_free_request() {
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let safe = json!({
            "model":"gpt-5.6-terra",
            "store":false,
            "input":[{"role":"user","content":"safe eval"}]
        });
        assert!(adapter.keep_warm_safe(&safe));
        for unsafe_request in [
            json!({"model":"gpt-5.6-terra","input":[]}),
            json!({"model":"gpt-5.6-terra","store":true,"input":[]}),
            json!({"model":"gpt-5.6-terra","store":false,"previous_response_id":"r","input":[]}),
            json!({"model":"gpt-5.6-terra","store":false,"tools":[{"type":"web_search"}],"input":[]}),
            json!({"model":"gpt-5.6-terra","store":false,"input":[{"type":"function_call","call_id":"c"}]}),
        ] {
            assert!(!adapter.keep_warm_safe(&unsafe_request));
        }
    }
}
