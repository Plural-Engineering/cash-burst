use crate::model::{
    Checkpoint, ModelProfile, ProviderKind, RequestFacts, SourceLineage, Usage,
    UsagePricingSemantics,
};
use http::HeaderMap;
use serde_json::{Map, Value};
pub mod anthropic;
pub mod openai;

/// Result of attempting to arm provider-native compaction on a real
/// foreground request. `CallerConfigured` deliberately leaves the original
/// payload untouched: a transparent proxy must never overwrite a caller's
/// context-management policy.
#[derive(Debug, Clone, PartialEq)]
pub enum NativeCompactionRequest {
    /// This authenticated route has a first-class standalone compaction
    /// endpoint, but its foreground transport cannot return a native item.
    /// Select the standalone endpoint directly after the cache-burst gate;
    /// never spend a client turn on a requested-only negotiation.
    StandaloneOnly,
    Unsupported,
    CallerConfigured,
    Injected {
        body: Value,
        headers: HeaderMap,
    },
}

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
    /// Add provider-native prompt-cache controls to the forwarded request.
    /// Implementations must preserve caller-owned fields and return an error
    /// for malformed/incompatible native values rather than guessing.
    fn prepare_prompt_cache(
        &self,
        _facts: &RequestFacts,
        body: &Value,
        _stable_key: &str,
    ) -> Result<Value, String> {
        Ok(body.clone())
    }
    fn usage_from_json(&self, body: &Value) -> Option<Usage>;
    /// A 2xx HTTP status is not provider success when the JSON body is an
    /// error envelope.  Keep this provider-specific so accounting never turns
    /// an API error into successful activity.
    fn successful_response(&self, body: &Value) -> bool;
    fn checkpoint_request(&self, facts: &RequestFacts) -> Result<Value, String>;
    fn rewrite_request(
        &self,
        facts: &RequestFacts,
        checkpoint: &Checkpoint,
        checkpoint_source_items: usize,
    ) -> Result<Value, String>;
    fn checkpoint_from_json(&self, body: &Value) -> Result<Checkpoint, String>;
    /// Prepare the next genuine foreground request for provider-native
    /// compaction. The default is fail-closed for protocols without a native
    /// compaction contract.
    fn prepare_native_compaction(
        &self,
        _facts: &RequestFacts,
        _headers: &HeaderMap,
    ) -> Result<NativeCompactionRequest, String> {
        Ok(NativeCompactionRequest::Unsupported)
    }
    /// Detect a provider-native compaction item in an unchanged foreground
    /// response. The proxy only records this observation; response bytes are
    /// always passed to the client verbatim.
    fn native_compaction_observed(&self, _body: &Value) -> bool {
        false
    }
    /// Return only validated provider-native compaction blocks from an
    /// unchanged foreground response.  The proxy persists these blocks as
    /// opaque provider state; it never stores the surrounding transcript.
    fn native_compaction_items(&self, _body: &Value) -> Result<Option<Vec<Value>>, String> {
        Ok(None)
    }
    /// Convert a validated native response into the existing checkpoint
    /// envelope.  Keeping this on the adapter prevents the proxy from
    /// interpreting provider-specific opaque state.
    fn native_compaction_checkpoint(&self, body: &Value) -> Result<Option<Checkpoint>, String> {
        let Some(items) = self.native_compaction_items(body)? else {
            return Ok(None);
        };
        if items.is_empty() {
            return Ok(None);
        }
        Ok(Some(Checkpoint {
            facts: Vec::new(),
            decisions: Vec::new(),
            constraints: Vec::new(),
            open_tasks: Vec::new(),
            artifacts: Vec::new(),
            recent_context: String::new(),
            provider_native_output: items,
        }))
    }
    fn keep_warm_safe(&self, _body: &Value) -> bool {
        false
    }
    fn refresh_estimates(&self, facts: &mut RequestFacts) -> Result<(), String> {
        let items = conversation_items(facts.provider, &facts.canonical)?;
        facts.whole_request_tokens = estimated_tokens(&facts.canonical);
        let compactable = items.len().saturating_sub(facts.recent_turns);
        facts.cacheable_prefix_tokens = if compactable == 0 {
            0
        } else {
            estimated_tokens(&lineage_payload(
                facts.provider,
                &facts.canonical,
                compactable,
            )?)
        };
        let empty = Checkpoint {
            facts: Vec::new(),
            decisions: Vec::new(),
            constraints: Vec::new(),
            open_tasks: Vec::new(),
            artifacts: Vec::new(),
            recent_context: String::new(),
            provider_native_output: Vec::new(),
        };
        facts.estimated_compacted_input_tokens = self
            .rewrite_request(facts, &empty, facts.source_lineage.item_count)
            .ok()
            .map(|rewritten| {
                estimated_tokens(&rewritten)
                    .saturating_add(facts.profile.expected_output_tokens)
                    .saturating_add(256)
            })
            // If the shape cannot be safely rewritten, make adaptive
            // compaction uneconomic instead of guessing a small payload.
            .unwrap_or_else(|| {
                facts
                    .whole_request_tokens
                    .saturating_add(facts.profile.expected_output_tokens)
            })
            .max(facts.profile.estimated_compacted_input_tokens);
        facts.keep_warm_safe = self.keep_warm_safe(&facts.canonical);
        Ok(())
    }
}

fn conversation_key(kind: ProviderKind) -> &'static str {
    match kind {
        ProviderKind::OpenAiResponses => "input",
        ProviderKind::OpenAiChat | ProviderKind::AnthropicMessages => "messages",
    }
}

fn conversation_items(kind: ProviderKind, body: &Value) -> Result<&[Value], String> {
    body.get(conversation_key(kind))
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .ok_or_else(|| "unsupported conversation shape".to_string())
}

fn lineage_payload(kind: ProviderKind, body: &Value, item_count: usize) -> Result<Value, String> {
    if kind == ProviderKind::OpenAiResponses {
        let items = body
            .get("input")
            .and_then(Value::as_array)
            .ok_or_else(|| "unsupported conversation shape".to_string())?;
        if item_count > items.len() {
            return Err("lineage item count exceeds request".into());
        }

        // Responses clients legitimately vary output and transport controls
        // between turns (notably `text.format`).  A checkpoint still binds to
        // the exact transcript prefix, but only request fields that can alter
        // its input semantics participate in that binding.
        let mut semantic = Map::new();
        for key in [
            "model",
            "instructions",
            "tools",
            "parallel_tool_calls",
            "reasoning",
        ] {
            if let Some(value) = body.get(key) {
                semantic.insert(key.to_owned(), value.clone());
            }
        }
        semantic.insert("input".into(), Value::Array(items[..item_count].to_vec()));
        if let Some(verbosity) = body.pointer("/text/verbosity") {
            semantic.insert(
                "text".into(),
                Value::Object(Map::from_iter([(
                    String::from("verbosity"),
                    verbosity.clone(),
                )])),
            );
        }
        return Ok(Value::Object(semantic));
    }

    let mut prefix = body.clone();
    let items = prefix
        .get_mut(conversation_key(kind))
        .and_then(Value::as_array_mut)
        .ok_or_else(|| "unsupported conversation shape".to_string())?;
    if item_count > items.len() {
        return Err("lineage item count exceeds request".into());
    }
    items.truncate(item_count);
    Ok(prefix)
}

pub fn source_lineage(kind: ProviderKind, body: &Value) -> Result<SourceLineage, String> {
    let count = conversation_items(kind, body)?.len();
    source_lineage_at(kind, body, count)
}

fn source_lineage_at(
    kind: ProviderKind,
    body: &Value,
    item_count: usize,
) -> Result<SourceLineage, String> {
    let payload = lineage_payload(kind, body, item_count)?;
    let bytes =
        serde_json::to_vec(&payload).map_err(|_| "unable to fingerprint request lineage")?;
    let mut hasher = blake3::Hasher::new();
    hasher.update(b"cash-burst/source-lineage/v1\0");
    hasher.update(format!("{kind:?}\0").as_bytes());
    hasher.update(&bytes);
    Ok(SourceLineage {
        digest: *hasher.finalize().as_bytes(),
        item_count,
    })
}

/// A checkpoint is eligible only when the new client transcript contains the
/// exact hashed source transcript plus at least one appended item. Rewinds,
/// branches, exact replays, changed request settings, and reused session IDs
/// all bypass the checkpoint.
pub fn request_extends_checkpoint(facts: &RequestFacts, checkpoint: &SourceLineage) -> bool {
    let Ok(items) = conversation_items(facts.provider, &facts.canonical) else {
        return false;
    };
    items.len() > checkpoint.item_count
        && source_lineage_at(facts.provider, &facts.canonical, checkpoint.item_count)
            .is_ok_and(|candidate| candidate.digest == checkpoint.digest)
}

/// Returns whether a provider request contains credential- or secret-bearing
/// conversational state. The scan is intentionally protocol aware: only
/// transcript items and their content/tool payloads are inspected. Top-level
/// instructions, tool declarations, function names, and JSON Schema objects
/// are metadata and therefore cannot by themselves disable Adaptive.
///
/// No scanned value is copied into metrics, logs, or a provider request.
pub fn contains_sensitive_state_for_provider(kind: ProviderKind, body: &Value) -> bool {
    body.get(conversation_key(kind))
        .and_then(Value::as_array)
        .is_some_and(|items| items.iter().any(sensitive_conversation_item))
}

/// Provider-agnostic convenience wrapper for callers that do not have an
/// endpoint kind. It recognizes only the three supported transcript keys and
/// never falls back to walking arbitrary request metadata.
pub fn contains_sensitive_state(value: &Value) -> bool {
    [
        ProviderKind::OpenAiResponses,
        ProviderKind::OpenAiChat,
        ProviderKind::AnthropicMessages,
    ]
    .into_iter()
    .any(|kind| contains_sensitive_state_for_provider(kind, value))
}

fn normalize_sensitive_key(key: &str) -> String {
    key.chars()
        .filter(|character| character.is_ascii_alphanumeric())
        .flat_map(char::to_lowercase)
        .collect()
}

fn sensitive_key(key: &str) -> bool {
    let key = normalize_sensitive_key(key);
    const EXACT: &[&str] = &[
        "password",
        "passwd",
        "passphrase",
        "secret",
        "credential",
        "credentials",
        "apikey",
        "accesskey",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "authtoken",
        "apitoken",
        "bearertoken",
        "sessiontoken",
        "oauthtoken",
        "privatekey",
        "sshkey",
        "username",
    ];
    EXACT.iter().any(|term| key == *term || key.ends_with(term))
        || key == "token"
        || key.ends_with("token")
}

fn sensitive_text(text: &str) -> bool {
    let text = text.to_ascii_lowercase();
    const MARKERS: &[&str] = &[
        "password",
        "passwd",
        "passphrase",
        "secret",
        "credential",
        "username",
        "api key",
        "api_key",
        "access token",
        "access_token",
        "refresh token",
        "refresh_token",
        "client secret",
        "client_secret",
        "private key",
        "private_key",
    ];

    for marker in MARKERS {
        let mut search_from = 0;
        while let Some(found) = text[search_from..].find(marker) {
            let start = search_from + found;
            let end = start + marker.len();
            let rest = text[end..].trim_start();
            for prefix in [":", "=", " is ", " was ", " -> "] {
                if let Some(value) = rest.strip_prefix(prefix) {
                    if has_value_fragment(value) {
                        return true;
                    }
                    break;
                }
            }
            search_from = end;
            if search_from >= text.len() {
                break;
            }
        }
    }

    // A bare bearer credential is meaningful only when an actual token value
    // follows it. "Use the bearer token" is an instruction, not a secret.
    text.find("bearer ")
        .and_then(|start| text.get(start + "bearer ".len()..))
        .is_some_and(has_value_fragment)
        || text
            .find("authorization:")
            .and_then(|start| text.get(start + "authorization:".len()..))
            .is_some_and(|rest| {
                let rest = rest.trim_start();
                rest.strip_prefix("bearer ").is_some_and(has_value_fragment)
                    || has_value_fragment(rest)
            })
}

fn has_value_fragment(value: &str) -> bool {
    let value = value
        .trim()
        .trim_matches(|character: char| {
            character.is_ascii_punctuation() && !matches!(character, '_' | '-' | '+')
        })
        .trim();
    let first = value.split_whitespace().next().unwrap_or_default();
    !first.is_empty()
        && !matches!(
            first,
            "token"
                | "secret"
                | "credential"
                | "credentials"
                | "value"
                | "here"
                | "required"
                | "optional"
                | "provided"
                | "missing"
                | "unset"
                | "unknown"
                | "redacted"
                | "placeholder"
                | "..."
        )
}

fn known_conversational_field(key: &str) -> bool {
    matches!(
        normalize_sensitive_key(key).as_str(),
        "content"
            | "text"
            | "input"
            | "output"
            | "arguments"
            | "toolcalls"
            | "toolcall"
            | "functioncall"
            | "function"
            | "tooluse"
            | "toolresult"
            | "message"
            | "messages"
    )
}

fn looks_like_json_schema(object: &Map<String, Value>) -> bool {
    object.contains_key("properties")
        && (object.contains_key("type")
            || object.contains_key("required")
            || object.contains_key("additionalProperties"))
}

fn has_secret_value(value: &Value) -> bool {
    match value {
        Value::String(text) => !text.trim().is_empty(),
        Value::Number(_) | Value::Bool(_) => true,
        Value::Array(values) => values.iter().any(has_secret_value),
        Value::Object(object) => object.values().any(has_secret_value),
        Value::Null => false,
    }
}

fn sensitive_payload(value: &Value) -> bool {
    match value {
        Value::Object(object) => {
            // A schema can be included in a transcript as documentation. Its
            // property names are not live arguments and must not trigger the
            // gate. Explicit examples/defaults remain data and are checked.
            if looks_like_json_schema(object) {
                return ["example", "examples", "default", "const"]
                    .iter()
                    .filter_map(|key| object.get(*key))
                    .any(sensitive_payload);
            }
            object.iter().any(|(key, value)| {
                (sensitive_key(key) && has_secret_value(value)) || sensitive_payload(value)
            })
        }
        Value::Array(values) => values.iter().any(sensitive_payload),
        Value::String(text) => {
            sensitive_text(text)
                || serde_json::from_str::<Value>(text)
                    .ok()
                    .is_some_and(|parsed| sensitive_payload(&parsed))
        }
        Value::Bool(_) | Value::Number(_) | Value::Null => false,
    }
}

fn sensitive_conversation_item(value: &Value) -> bool {
    match value {
        Value::Object(object) => object
            .iter()
            .filter(|(key, _)| known_conversational_field(key))
            .any(|(_, value)| sensitive_payload(value)),
        Value::Array(values) => values.iter().any(sensitive_conversation_item),
        Value::String(text) => sensitive_text(text),
        Value::Bool(_) | Value::Number(_) | Value::Null => false,
    }
}

pub fn model_profile(
    kind: ProviderKind,
    model: &str,
    ttl_override: Option<u64>,
) -> Result<ModelProfile, String> {
    let profile = match (kind, model) {
        // Codex exposes the same current OpenAI cache contract under its
        // routing labels.  Treat those labels as aliases, not unknown models,
        // so authenticated Codex traffic remains fail-closed on every other
        // model name.
        (ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat, "gpt-5.6-terra") => {
            ModelProfile {
                name: "openai:gpt-5.6-terra:2026-08-05".into(),
                ttl_secs: 1800,
                minimum_cacheable_tokens: 1024,
                pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                pricing_known: true,
                input_micro_usd_per_million_tokens: 2_000_000,
                output_micro_usd_per_million_tokens: 12_000_000,
                cache_read_micro_usd_per_million_tokens: 200_000,
                cache_write_micro_usd_per_million_tokens: 2_500_000,
                cache_write_price_known: true,
                estimated_checkpoint_uncached_input_tokens: 256,
                estimated_checkpoint_cache_write_tokens: 256,
                expected_output_tokens: 1024,
                estimated_compacted_input_tokens: 2048,
                expected_resume_cache_reads: 1,
                required_savings_micro_usd: 0,
                safety_margin_micro_usd: 0,
            }
        }
        (ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat, "gpt-5.6" | "gpt-5.6-sol") => {
            ModelProfile {
                name: "openai:gpt-5.6-sol:2026-07-29".into(),
                ttl_secs: 1800,
                minimum_cacheable_tokens: 1024,
                pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                pricing_known: true,
                input_micro_usd_per_million_tokens: 5_000_000,
                output_micro_usd_per_million_tokens: 30_000_000,
                cache_read_micro_usd_per_million_tokens: 500_000,
                cache_write_micro_usd_per_million_tokens: 6_250_000,
                cache_write_price_known: true,
                estimated_checkpoint_uncached_input_tokens: 256,
                estimated_checkpoint_cache_write_tokens: 256,
                expected_output_tokens: 1024,
                estimated_compacted_input_tokens: 2048,
                expected_resume_cache_reads: 1,
                required_savings_micro_usd: 0,
                safety_margin_micro_usd: 0,
            }
        }
        (ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat, "gpt-4.1") => ModelProfile {
            name: "openai:gpt-4.1:2026-07-29".into(),
            // Legacy in-memory retention is generally 5-10 minutes.  An
            // absent field therefore uses the earliest documented bound.
            ttl_secs: 300,
            minimum_cacheable_tokens: 1024,
            pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 2_000_000,
            output_micro_usd_per_million_tokens: 8_000_000,
            cache_read_micro_usd_per_million_tokens: 500_000,
            cache_write_micro_usd_per_million_tokens: 2_500_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 2048,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        (ProviderKind::AnthropicMessages, "claude-fable-5") => ModelProfile {
            name: "anthropic:claude-fable-5:2026-07-29".into(),
            ttl_secs: 300,
            minimum_cacheable_tokens: 512,
            pricing_semantics: UsagePricingSemantics::Disjoint,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 10_000_000,
            output_micro_usd_per_million_tokens: 50_000_000,
            cache_read_micro_usd_per_million_tokens: 1_000_000,
            cache_write_micro_usd_per_million_tokens: 12_500_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 2048,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        (ProviderKind::AnthropicMessages, "claude-opus-5") => ModelProfile {
            name: "anthropic:claude-opus-5:2026-07-29".into(),
            ttl_secs: 300,
            minimum_cacheable_tokens: 1024,
            pricing_semantics: UsagePricingSemantics::Disjoint,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 5_000_000,
            output_micro_usd_per_million_tokens: 25_000_000,
            cache_read_micro_usd_per_million_tokens: 500_000,
            cache_write_micro_usd_per_million_tokens: 6_250_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 2048,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        (ProviderKind::AnthropicMessages, "claude-opus-4-8") => ModelProfile {
            name: "anthropic:claude-opus-4-8:2026-07-29".into(),
            ttl_secs: 300,
            minimum_cacheable_tokens: 1024,
            pricing_semantics: UsagePricingSemantics::Disjoint,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 5_000_000,
            output_micro_usd_per_million_tokens: 25_000_000,
            cache_read_micro_usd_per_million_tokens: 500_000,
            cache_write_micro_usd_per_million_tokens: 6_250_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 2048,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        (ProviderKind::AnthropicMessages, "claude-sonnet-4-6") => ModelProfile {
            name: "anthropic:claude-sonnet-4-6:2026-07-29".into(),
            ttl_secs: 300,
            minimum_cacheable_tokens: 1024,
            pricing_semantics: UsagePricingSemantics::Disjoint,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 3_000_000,
            output_micro_usd_per_million_tokens: 15_000_000,
            cache_read_micro_usd_per_million_tokens: 300_000,
            cache_write_micro_usd_per_million_tokens: 3_750_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 2048,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        (ProviderKind::AnthropicMessages, "claude-haiku-4-5") => ModelProfile {
            name: "anthropic:claude-haiku-4-5:2026-07-29".into(),
            ttl_secs: 300,
            minimum_cacheable_tokens: 4096,
            pricing_semantics: UsagePricingSemantics::Disjoint,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 1_000_000,
            output_micro_usd_per_million_tokens: 5_000_000,
            cache_read_micro_usd_per_million_tokens: 100_000,
            cache_write_micro_usd_per_million_tokens: 1_250_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 4096,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        (ProviderKind::AnthropicMessages, "claude-sonnet-4-20250514") => ModelProfile {
            name: "anthropic:claude-sonnet-4:2026-07-29".into(),
            ttl_secs: 300,
            minimum_cacheable_tokens: 1024,
            pricing_semantics: UsagePricingSemantics::Disjoint,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 3_000_000,
            output_micro_usd_per_million_tokens: 15_000_000,
            cache_read_micro_usd_per_million_tokens: 300_000,
            cache_write_micro_usd_per_million_tokens: 3_750_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 2048,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        (ProviderKind::AnthropicMessages, "claude-opus-4-20250514") => ModelProfile {
            name: "anthropic:claude-opus-4:2026-07-29".into(),
            ttl_secs: 300,
            minimum_cacheable_tokens: 1024,
            pricing_semantics: UsagePricingSemantics::Disjoint,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 15_000_000,
            output_micro_usd_per_million_tokens: 75_000_000,
            cache_read_micro_usd_per_million_tokens: 1_500_000,
            cache_write_micro_usd_per_million_tokens: 18_750_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 2048,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        _ => return Err("unknown model requires an explicit configured profile".into()),
    };
    let mut profile = ModelProfile {
        ttl_secs: ttl_override.unwrap_or(profile.ttl_secs),
        ..profile
    };
    if matches!(kind, ProviderKind::AnthropicMessages) && ttl_override == Some(3600) {
        profile.cache_write_micro_usd_per_million_tokens = profile
            .input_micro_usd_per_million_tokens
            .checked_mul(2)
            .ok_or("Anthropic cache write price overflow")?;
    }
    Ok(profile)
}
/// Only used while decoding a request; `Config::model_profile` replaces this
/// before any upstream request or economic decision is made.
pub(crate) fn unconfigured_profile(model: &str, ttl_secs: u64) -> ModelProfile {
    ModelProfile {
        name: format!("unconfigured:{model}"),
        ttl_secs,
        minimum_cacheable_tokens: 1,
        pricing_semantics: UsagePricingSemantics::Disjoint,
        pricing_known: false,
        input_micro_usd_per_million_tokens: 0,
        output_micro_usd_per_million_tokens: 0,
        cache_read_micro_usd_per_million_tokens: 0,
        cache_write_micro_usd_per_million_tokens: 0,
        // Unknown models are rejected unless a configured economics profile
        // replaces this decoder-only placeholder; the marker layout itself is
        // still priceable when it is not mixed.
        cache_write_price_known: true,
        estimated_checkpoint_uncached_input_tokens: 1,
        estimated_checkpoint_cache_write_tokens: 1,
        expected_output_tokens: 1,
        estimated_compacted_input_tokens: 1,
        expected_resume_cache_reads: 1,
        required_savings_micro_usd: 0,
        safety_margin_micro_usd: 0,
    }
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
/// Provider TTL fields are intentionally parsed strictly: accepting an unknown
/// spelling and silently using a model default could schedule after expiry.
pub(crate) fn ttl_seconds(
    value: Option<&Value>,
    provider: ProviderKind,
) -> Result<Option<u64>, String> {
    let Some(value) = value else { return Ok(None) };
    let Some(text) = value.as_str() else {
        return Err("cache TTL must be a documented string".into());
    };
    let seconds = match (provider, text) {
        (ProviderKind::AnthropicMessages, "5m") => 300,
        (ProviderKind::AnthropicMessages, "1h") => 3600,
        // OpenAI's prompt-cache retention values are named retention modes.
        (ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat, "in_memory") => 300,
        (ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat, "24h") => 86_400,
        _ => return Err("unsupported cache TTL/retention value".into()),
    };
    Ok(Some(seconds))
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

#[cfg(test)]
mod tests {
    use super::{
        contains_sensitive_state_for_provider, model_profile, request_extends_checkpoint,
        source_lineage, ttl_seconds,
    };
    use crate::{
        model::{ProviderKind, RequestFacts},
        provider::openai::OpenAi,
    };
    use http::{HeaderMap, HeaderValue};
    use serde_json::json;
    #[test]
    fn documented_ttl_strings_are_strict() {
        assert_eq!(
            ttl_seconds(Some(&json!("5m")), ProviderKind::AnthropicMessages).unwrap(),
            Some(300)
        );
        assert_eq!(
            ttl_seconds(Some(&json!("1h")), ProviderKind::AnthropicMessages).unwrap(),
            Some(3600)
        );
        assert_eq!(
            ttl_seconds(Some(&json!("in_memory")), ProviderKind::OpenAiResponses).unwrap(),
            Some(300)
        );
        assert_eq!(
            ttl_seconds(Some(&json!("24h")), ProviderKind::OpenAiResponses).unwrap(),
            Some(86400)
        );
        assert!(ttl_seconds(Some(&json!("forever")), ProviderKind::OpenAiResponses).is_err());
    }

    #[test]
    fn sol_alias_and_terra_use_distinct_current_prices() {
        let terra = model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap();
        let sol = model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-sol", None).unwrap();
        let alias = model_profile(ProviderKind::OpenAiResponses, "gpt-5.6", None).unwrap();
        assert_eq!(terra.name, "openai:gpt-5.6-terra:2026-08-05");
        assert_eq!(
            (
                terra.input_micro_usd_per_million_tokens,
                terra.cache_read_micro_usd_per_million_tokens,
                terra.output_micro_usd_per_million_tokens,
                terra.cache_write_micro_usd_per_million_tokens,
            ),
            (2_000_000, 200_000, 12_000_000, 2_500_000)
        );
        assert_eq!(
            (
                sol.input_micro_usd_per_million_tokens,
                sol.cache_read_micro_usd_per_million_tokens,
                sol.output_micro_usd_per_million_tokens,
                sol.cache_write_micro_usd_per_million_tokens,
            ),
            (5_000_000, 500_000, 30_000_000, 6_250_000)
        );
        assert_eq!(alias, sol);
    }

    #[test]
    fn responses_lineage_ignores_output_controls_but_binds_input_semantics() {
        use super::ProviderAdapter;
        let mut headers = HeaderMap::new();
        headers.insert(
            "x-cash-burst-session-id",
            HeaderValue::from_static("lineage"),
        );
        let adapter = OpenAi {
            chat: false,
            allow_prompt_cache_key: false,
        };
        let base = json!({
            "model":"gpt-5.6-terra",
            "instructions":"stable instructions",
            "tools":[{"type":"function","name":"lookup"}],
            "parallel_tool_calls":true,
            "reasoning":{"effort":"medium"},
            "text":{"verbosity":"low","format":{"type":"json_schema","name":"plan"}},
            "store":false,
            "stream":false,
            "include":["reasoning.encrypted_content"],
            "tool_choice":"auto",
            "service_tier":"default",
            "prompt_cache_key":"lineage",
            "client_metadata":{"turn":"plan"},
            "context_management":{"mode":"auto"},
            "max_output_tokens":1024,
            "input":[{"role":"user","content":"base"}]
        });
        let checkpoint = source_lineage(ProviderKind::OpenAiResponses, &base).unwrap();
        let facts = |body| -> RequestFacts {
            adapter
                .inspect_request(&body, &headers)
                .expect("valid facts")
        };
        assert!(request_extends_checkpoint(
            &facts(json!({
                "model":"gpt-5.6-terra",
                "instructions":"stable instructions",
                "tools":[{"type":"function","name":"lookup"}],
                "parallel_tool_calls":true,
                "reasoning":{"effort":"medium"},
                "text":{"verbosity":"low","format":{"type":"json_schema","name":"action"}},
                "store":true,
                "stream":true,
                "include":["reasoning.summary"],
                "tool_choice":{"type":"function","name":"lookup"},
                "service_tier":"flex",
                "prompt_cache_key":"different-turn-key",
                "client_metadata":{"turn":"action"},
                "context_management":{"mode":"compact"},
                "max_output_tokens":64,
                "input":[
                    {"role":"user","content":"base"},
                    {"role":"assistant","content":"extension"}
                ]
            })),
            &checkpoint
        ));
        for stale in [
            json!({
                "model":"gpt-5.6-terra",
                "instructions":"stable instructions",
                "tools":[{"type":"function","name":"lookup"}],
                "parallel_tool_calls":true,
                "reasoning":{"effort":"medium"},
                "text":{"verbosity":"low"},
                "input":[
                    {"role":"user","content":"different"},
                    {"role":"assistant","content":"extension"}
                ]
            }),
            json!({
                "model":"gpt-5.6-sol",
                "instructions":"stable instructions",
                "tools":[{"type":"function","name":"lookup"}],
                "parallel_tool_calls":true,
                "reasoning":{"effort":"medium"},
                "text":{"verbosity":"low"},
                "input":[
                    {"role":"user","content":"base"},
                    {"role":"assistant","content":"extension"}
                ]
            }),
            json!({
                "model":"gpt-5.6-terra",
                "instructions":"changed instructions",
                "tools":[{"type":"function","name":"lookup"}],
                "parallel_tool_calls":true,
                "reasoning":{"effort":"medium"},
                "text":{"verbosity":"low"},
                "input":[
                    {"role":"user","content":"base"},
                    {"role":"assistant","content":"extension"}
                ]
            }),
            json!({
                "model":"gpt-5.6-terra",
                "instructions":"stable instructions",
                "tools":[{"type":"function","name":"changed"}],
                "parallel_tool_calls":false,
                "reasoning":{"effort":"high"},
                "text":{"verbosity":"high"},
                "input":[
                    {"role":"user","content":"base"},
                    {"role":"assistant","content":"extension"}
                ]
            }),
        ] {
            assert!(!request_extends_checkpoint(&facts(stale), &checkpoint));
        }
    }

    #[test]
    fn sensitivity_scan_ignores_inert_declarations_and_instructions() {
        let schema = json!({
            "model": "gpt-5.6-terra",
            "instructions": "The password field is required by the API.",
            "tools": [{
                "type": "function",
                "name": "create_ticket",
                "description": "Accept a username and password.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "username": {"type": "string"},
                        "password": {"type": "string"}
                    }
                }
            }]
        });
        assert!(!contains_sensitive_state_for_provider(
            ProviderKind::OpenAiResponses,
            &schema
        ));
        assert!(!contains_sensitive_state_for_provider(
            ProviderKind::OpenAiChat,
            &json!({
                "tools": [{
                    "type": "function",
                    "function": {"name": "login", "parameters": {
                        "type": "object",
                        "properties": {"password": {"type": "string"}}
                    }}
                }],
                "messages": [{"role": "user", "content": "How do password fields work?"}]
            })
        ));
        assert!(!contains_sensitive_state_for_provider(
            ProviderKind::AnthropicMessages,
            &json!({
                "system": "Never expose a client secret.",
                "tools": [{"name": "login", "input_schema": {
                    "type": "object",
                    "properties": {"client_secret": {"type": "string"}}
                }}],
                "messages": [{"role": "user", "content": "Please explain login."}]
            })
        ));
    }

    #[test]
    fn sensitivity_scan_detects_messages_and_tool_payloads_for_all_protocols() {
        assert!(contains_sensitive_state_for_provider(
            ProviderKind::OpenAiResponses,
            &json!({
                "input": [
                    {"type": "message", "role": "user", "content": [{
                        "type": "input_text", "text": "username is user123"
                    }]},
                    {"type": "function_call", "arguments": "{\"password\":\"12345\"}"},
                    {"type": "function_call_output", "output": "{\"access_token\":\"tok_live\"}"}
                ]
            })
        ));
        assert!(contains_sensitive_state_for_provider(
            ProviderKind::OpenAiChat,
            &json!({
                "messages": [
                    {"role": "user", "content": "password=12345"},
                    {"role": "assistant", "tool_calls": [{
                        "type": "function",
                        "function": {"name": "login", "arguments": "{\"api_key\":\"key_live\"}"}
                    }]},
                    {"role": "tool", "content": "{\"refresh_token\":\"refresh_live\"}"}
                ]
            })
        ));
        assert!(contains_sensitive_state_for_provider(
            ProviderKind::AnthropicMessages,
            &json!({
                "messages": [{
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "login", "input": {
                            "username": "user123",
                            "password": "12345"
                        }},
                        {"type": "tool_result", "content": "{\"session_token\":\"sess_live\"}"}
                    ]
                }]
            })
        ));
    }
}
