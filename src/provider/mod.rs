use crate::model::{
    Checkpoint, ModelProfile, ProviderKind, RequestFacts, Usage, UsagePricingSemantics,
};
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
    /// A 2xx HTTP status is not provider success when the JSON body is an
    /// error envelope.  Keep this provider-specific so accounting never turns
    /// an API error into successful activity.
    fn successful_response(&self, body: &Value) -> bool;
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
        // Codex exposes the same current OpenAI cache contract under its
        // routing labels.  Treat those labels as aliases, not unknown models,
        // so authenticated Codex traffic remains fail-closed on every other
        // model name.
        (
            ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat,
            "gpt-5.6" | "gpt-5.6-terra" | "gpt-5.6-sol",
        ) => ModelProfile {
            name: "openai:gpt-5.6:2026-07-29".into(),
            ttl_secs: 1800,
            minimum_cacheable_tokens: 1024,
            pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 2_500_000,
            output_micro_usd_per_million_tokens: 15_000_000,
            cache_read_micro_usd_per_million_tokens: 250_000,
            cache_write_micro_usd_per_million_tokens: 3_125_000,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 256,
            estimated_checkpoint_cache_write_tokens: 256,
            expected_output_tokens: 1024,
            estimated_compacted_input_tokens: 2048,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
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
    use super::ttl_seconds;
    use crate::model::ProviderKind;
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
}
