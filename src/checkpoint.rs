use crate::model::{
    Checkpoint, ModelProfile, ProviderKind, RequestFacts, Usage, UsagePricingSemantics,
};
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EconomicDecision {
    pub estimated: bool,
    pub prefix_tokens: i64,
    pub checkpoint_cache_read_tokens: i64,
    pub checkpoint_uncached_input_tokens: i64,
    pub checkpoint_cache_write_tokens: i64,
    pub checkpoint_output_tokens: i64,
    pub estimated_compacted_input_tokens: i64,
    pub checkpoint_cost_micro_usd: i64,
    pub expired_input_cost_micro_usd: i64,
    pub compacted_input_cost_micro_usd: i64,
    pub per_resume_savings_micro_usd: i64,
    pub expected_resume_cache_reads: i64,
    pub total_savings_micro_usd: i64,
    /// Conservative raw input+output tokens saved across the observed
    /// resumes, after paying the standalone checkpoint request once.
    pub total_raw_tokens_saved: i64,
    pub per_resume_raw_tokens_saved: i64,
    pub required_savings_micro_usd: i64,
    pub safety_margin_micro_usd: i64,
    pub accepted: bool,
}

/// Price one adaptive decision from a single, consistent token basis.
///
/// `cacheable_prefix_tokens` is deliberately used only as an eligibility
/// constraint.  The provider-visible checkpoint request and both future
/// resume requests are priced from their complete input payloads instead of
/// treating the cacheable prefix as the whole request.
fn economic_decision_for_requests(
    cacheable_prefix_tokens: i64,
    checkpoint_input_tokens: i64,
    uncompacted_input_tokens: i64,
    compacted_input_tokens: i64,
    profile: &ModelProfile,
    observed_cache_read_tokens: Option<i64>,
    observed_cache_write_tokens: Option<i64>,
) -> Option<EconomicDecision> {
    if cacheable_prefix_tokens < 0
        || checkpoint_input_tokens <= 0
        || uncompacted_input_tokens <= 0
        || compacted_input_tokens <= 0
        || profile.minimum_cacheable_tokens <= 0
        || profile.expected_output_tokens <= 0
        || profile.estimated_checkpoint_uncached_input_tokens < 0
        || profile.estimated_checkpoint_cache_write_tokens < 0
        || profile.expected_resume_cache_reads <= 0
        || profile.required_savings_micro_usd < 0
        || profile.safety_margin_micro_usd < 0
        || !profile.pricing_known
        || !profile.cache_write_price_known
        || [
            profile.input_micro_usd_per_million_tokens,
            profile.output_micro_usd_per_million_tokens,
            profile.cache_read_micro_usd_per_million_tokens,
            profile.cache_write_micro_usd_per_million_tokens,
        ]
        .iter()
        .any(|price| *price < 0)
        || observed_cache_read_tokens.is_some_and(|tokens| tokens < 0)
        || observed_cache_write_tokens.is_some_and(|tokens| tokens < 0)
    {
        return None;
    }

    let resume_usage = |input_tokens: i64| {
        let cache_read_tokens = observed_cache_read_tokens.unwrap_or(0);
        let cache_write_tokens = observed_cache_write_tokens.unwrap_or(0);
        if cache_read_tokens
            .checked_add(cache_write_tokens)
            .is_none_or(|cached| cached > input_tokens)
        {
            return None;
        }
        let input_tokens = match profile.pricing_semantics {
            UsagePricingSemantics::Disjoint => input_tokens
                .checked_sub(cache_read_tokens)?
                .checked_sub(cache_write_tokens)?,
            UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => input_tokens,
        };
        Some(Usage {
            input_tokens,
            cache_read_tokens,
            cache_write_tokens,
            cache_read_reported: observed_cache_read_tokens.is_some(),
            pricing_semantics: profile.pricing_semantics,
            ..Usage::default()
        })
    };

    // Admission is intentionally conservative: the scheduled checkpoint may
    // not hit a provider cache at all, so every input token in its actual
    // provider-visible request is charged at the ordinary input rate.  The
    // provider's later usage counters remain authoritative for the ledger.
    let checkpoint_uncached_input_tokens =
        checkpoint_input_tokens.checked_add(profile.estimated_checkpoint_uncached_input_tokens)?;
    let checkpoint_billed_input_tokens = match profile.pricing_semantics {
        UsagePricingSemantics::Disjoint => checkpoint_uncached_input_tokens,
        UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => checkpoint_uncached_input_tokens
            .checked_add(profile.estimated_checkpoint_cache_write_tokens)?,
    };
    let checkpoint_cost = checkpoint_cost_micro_usd(
        &Usage {
            input_tokens: checkpoint_billed_input_tokens,
            output_tokens: profile.expected_output_tokens,
            cache_write_tokens: profile.estimated_checkpoint_cache_write_tokens,
            pricing_semantics: profile.pricing_semantics,
            ..Usage::default()
        },
        profile,
    )?;
    let expired_input_cost_micro_usd =
        checkpoint_cost_micro_usd(&resume_usage(uncompacted_input_tokens)?, profile)?;
    // A rewritten compacted request has a new cache lineage. Do not carry the
    // old prefix's cache-read bin into it; its retained context is priced as a
    // fresh provider request until a later response proves a new hit.
    let compacted_input_cost_micro_usd = checkpoint_cost_micro_usd(
        &Usage {
            input_tokens: compacted_input_tokens,
            pricing_semantics: profile.pricing_semantics,
            ..Usage::default()
        },
        profile,
    )?;
    let per_resume_savings_micro_usd = expired_input_cost_micro_usd
        .checked_sub(compacted_input_cost_micro_usd)?
        .max(0);
    let total_savings_micro_usd =
        per_resume_savings_micro_usd.checked_mul(profile.expected_resume_cache_reads)?;
    let checkpoint_raw_tokens =
        checkpoint_uncached_input_tokens.checked_add(profile.expected_output_tokens)?;
    let per_resume_raw_tokens_saved = uncompacted_input_tokens
        .checked_sub(compacted_input_tokens)?
        .max(0);
    let total_raw_tokens_saved = per_resume_raw_tokens_saved
        .checked_mul(profile.expected_resume_cache_reads)?
        .checked_sub(checkpoint_raw_tokens)?;
    let hurdle = checkpoint_cost
        .checked_add(profile.required_savings_micro_usd)?
        .checked_add(profile.safety_margin_micro_usd)?;

    Some(EconomicDecision {
        estimated: true,
        prefix_tokens: cacheable_prefix_tokens,
        checkpoint_cache_read_tokens: 0,
        // This field is an estimate of the complete uncached checkpoint input
        // now, rather than only the non-prefix bins from the profile.
        checkpoint_uncached_input_tokens,
        checkpoint_cache_write_tokens: profile.estimated_checkpoint_cache_write_tokens,
        checkpoint_output_tokens: profile.expected_output_tokens,
        estimated_compacted_input_tokens: compacted_input_tokens,
        checkpoint_cost_micro_usd: checkpoint_cost,
        expired_input_cost_micro_usd,
        compacted_input_cost_micro_usd,
        per_resume_savings_micro_usd,
        expected_resume_cache_reads: profile.expected_resume_cache_reads,
        total_savings_micro_usd,
        total_raw_tokens_saved,
        per_resume_raw_tokens_saved,
        required_savings_micro_usd: profile.required_savings_micro_usd,
        safety_margin_micro_usd: profile.safety_margin_micro_usd,
        // A zero (or negative, after clamping) per-resume saving must never
        // admit paid background work, even when a caller supplied no hurdle.
        accepted: cacheable_prefix_tokens >= profile.minimum_cacheable_tokens
            && per_resume_savings_micro_usd > 0
            && total_savings_micro_usd > hurdle
            && total_raw_tokens_saved > 0,
    })
}

pub fn economic_decision(prefix: i64, profile: &ModelProfile) -> Option<EconomicDecision> {
    if prefix < 0
        || profile.minimum_cacheable_tokens <= 0
        || profile.expected_output_tokens <= 0
        || profile.estimated_compacted_input_tokens <= 0
        || profile.estimated_checkpoint_uncached_input_tokens < 0
        || profile.estimated_checkpoint_cache_write_tokens < 0
        || profile.expected_resume_cache_reads <= 0
        || profile.required_savings_micro_usd < 0
        || profile.safety_margin_micro_usd < 0
        || !profile.pricing_known
        || !profile.cache_write_price_known
        || [
            profile.input_micro_usd_per_million_tokens,
            profile.output_micro_usd_per_million_tokens,
            profile.cache_read_micro_usd_per_million_tokens,
            profile.cache_write_micro_usd_per_million_tokens,
        ]
        .iter()
        .any(|price| *price < 0)
    {
        return None;
    }
    // A scheduled checkpoint has no provider response yet.  In particular,
    // OpenAI's prefix-cache routing and retention are not a promise that this
    // background request will read the prefix.  Price every provider-visible
    // prefix token as ordinary input at admission time.  If the provider later
    // reports an actual cache read, metrics record that measured counter and
    // its exact price separately.
    let checkpoint_input_tokens = match profile.pricing_semantics {
        UsagePricingSemantics::Disjoint => {
            prefix.checked_add(profile.estimated_checkpoint_uncached_input_tokens)?
        }
        UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => prefix
            .checked_add(profile.estimated_checkpoint_uncached_input_tokens)?
            .checked_add(profile.estimated_checkpoint_cache_write_tokens)?,
    };
    let checkpoint_cost = checkpoint_cost_micro_usd(
        &Usage {
            input_tokens: checkpoint_input_tokens,
            output_tokens: profile.expected_output_tokens,
            cache_read_tokens: 0,
            cache_write_tokens: profile.estimated_checkpoint_cache_write_tokens,
            pricing_semantics: profile.pricing_semantics,
            ..Usage::default()
        },
        profile,
    )?;
    let expired_input_cost_micro_usd = checkpoint_cost_micro_usd(
        &Usage {
            input_tokens: prefix,
            pricing_semantics: profile.pricing_semantics,
            ..Usage::default()
        },
        profile,
    )?;
    let compacted_input_cost_micro_usd = checkpoint_cost_micro_usd(
        &Usage {
            input_tokens: profile.estimated_compacted_input_tokens,
            pricing_semantics: profile.pricing_semantics,
            ..Usage::default()
        },
        profile,
    )?;
    let per_resume_savings_micro_usd = expired_input_cost_micro_usd
        .checked_sub(compacted_input_cost_micro_usd)?
        .max(0);
    let total_savings_micro_usd =
        per_resume_savings_micro_usd.checked_mul(profile.expected_resume_cache_reads)?;
    let checkpoint_raw_tokens = profile
        .estimated_checkpoint_uncached_input_tokens
        .checked_add(profile.expected_output_tokens)?;
    let per_resume_raw_tokens_saved = prefix
        .checked_sub(profile.estimated_compacted_input_tokens)?
        .max(0);
    let total_raw_tokens_saved = per_resume_raw_tokens_saved
        .checked_mul(profile.expected_resume_cache_reads)?
        .checked_sub(checkpoint_raw_tokens)?;
    let hurdle = checkpoint_cost
        .checked_add(profile.required_savings_micro_usd)?
        .checked_add(profile.safety_margin_micro_usd)?;
    Some(EconomicDecision {
        estimated: true,
        prefix_tokens: prefix,
        checkpoint_cache_read_tokens: 0,
        checkpoint_uncached_input_tokens: profile.estimated_checkpoint_uncached_input_tokens,
        checkpoint_cache_write_tokens: profile.estimated_checkpoint_cache_write_tokens,
        checkpoint_output_tokens: profile.expected_output_tokens,
        estimated_compacted_input_tokens: profile.estimated_compacted_input_tokens,
        checkpoint_cost_micro_usd: checkpoint_cost,
        expired_input_cost_micro_usd,
        compacted_input_cost_micro_usd,
        per_resume_savings_micro_usd,
        expected_resume_cache_reads: profile.expected_resume_cache_reads,
        total_savings_micro_usd,
        total_raw_tokens_saved,
        per_resume_raw_tokens_saved,
        required_savings_micro_usd: profile.required_savings_micro_usd,
        safety_margin_micro_usd: profile.safety_margin_micro_usd,
        accepted: prefix >= profile.minimum_cacheable_tokens
            && total_savings_micro_usd > hurdle
            && total_raw_tokens_saved > 0,
    })
}

pub fn request_economic_decision(facts: &RequestFacts) -> Option<EconomicDecision> {
    let observed_input = facts
        .observed_total_input_tokens
        .filter(|tokens| *tokens > 0)?;
    let expected_semantics = match facts.provider {
        ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat => {
            UsagePricingSemantics::OpenAiInputIncludesCacheSubsets
        }
        ProviderKind::AnthropicMessages => UsagePricingSemantics::Disjoint,
    };
    let observed_context_tokens = facts.whole_request_tokens.max(observed_input);
    let unmodeled_long_context_tier = match facts.provider {
        ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat => {
            matches!(
                facts.model.as_str(),
                "gpt-5.6" | "gpt-5.6-sol" | "gpt-5.6-terra"
            ) && observed_context_tokens > 272_000
        }
        ProviderKind::AnthropicMessages => observed_context_tokens > 200_000,
    };
    if facts.whole_request_tokens <= 0
        || facts.cacheable_prefix_tokens <= 0
        || facts.cacheable_prefix_tokens > facts.whole_request_tokens
        || facts.estimated_compacted_input_tokens < facts.profile.expected_output_tokens
        || facts.profile.pricing_semantics != expected_semantics
        || facts.profile.cache_write_price_known != facts.cache_write_price_known
        || unmodeled_long_context_tier
    {
        return None;
    }

    // Build the exact provider request that the checkpoint path will send and
    // estimate that full payload.  This matters for native OpenAI Responses:
    // the compaction endpoint receives the complete canonical request, not
    // just the cacheable prefix.  A request-shape failure is an economic
    // unknown and therefore rejects adaptive admission.
    let checkpoint_request = crate::provider::adapter(facts.provider, false)
        .checkpoint_request(facts)
        .ok()?;
    let checkpoint_request_tokens = crate::provider::estimated_tokens(&checkpoint_request);
    if checkpoint_request_tokens <= 0 {
        return None;
    }

    // The provider-reported foreground usage is authoritative when available;
    // retain the larger local estimate as a conservative floor for the full
    // request because the checkpoint adds provider-specific controls.  The
    // future uncompacted and compacted requests are then compared on this same
    // whole-request basis.
    let uncompacted_input_tokens = facts.whole_request_tokens.max(observed_input);
    let checkpoint_input_tokens = checkpoint_request_tokens.max(uncompacted_input_tokens);
    let mut profile = facts.profile.clone();
    profile.estimated_compacted_input_tokens = facts
        .estimated_compacted_input_tokens
        .max(profile.estimated_compacted_input_tokens);
    economic_decision_for_requests(
        facts.cacheable_prefix_tokens.min(observed_input),
        checkpoint_input_tokens,
        uncompacted_input_tokens,
        profile.estimated_compacted_input_tokens,
        &profile,
        facts.observed_cache_read_tokens,
        facts.observed_cache_write_tokens,
    )
}

/// Computes an adaptive decision only from completed, provider-accounted
/// post-idle resumes observed in this exact local session.  Configured resume
/// counts are intentionally not an input: they are planning hints, not proof
/// that a future user turn will arrive.
pub fn observed_reuse_economic_decision(
    facts: &RequestFacts,
    observed_post_idle_reuses: i64,
) -> Option<EconomicDecision> {
    if observed_post_idle_reuses <= 0 || facts.observed_cache_read_tokens.is_none() {
        // A completed provider call without an explicit cache-read bin is not
        // evidence that a future resume will be discounted. Fail closed
        // rather than valuing a guessed uncached request as a cache benefit.
        return None;
    }
    let mut profile = facts.profile.clone();
    profile.expected_resume_cache_reads = observed_post_idle_reuses;
    let mut observed_facts = facts.clone();
    observed_facts.profile = profile;
    request_economic_decision(&observed_facts)
}
pub fn economic_gate(cost: i64, savings: i64, resumes: i64, prefix: i64, minimum: i64) -> bool {
    prefix >= minimum
        && minimum > 0
        && cost >= 0
        && savings >= 0
        && resumes > 0
        && savings
            .checked_mul(resumes)
            .is_some_and(|total| cost < total)
}
pub fn checkpoint_cost_micro_usd(usage: &Usage, profile: &ModelProfile) -> Option<i64> {
    if [
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    ]
    .iter()
    .any(|tokens| *tokens < 0)
        || [
            profile.input_micro_usd_per_million_tokens,
            profile.output_micro_usd_per_million_tokens,
            profile.cache_read_micro_usd_per_million_tokens,
            profile.cache_write_micro_usd_per_million_tokens,
        ]
        .iter()
        .any(|price| *price < 0)
    {
        return None;
    }
    if usage.cache_write_tokens > 0 && !profile.cache_write_price_known {
        return None;
    }
    let priced_input_tokens = match usage.pricing_semantics {
        UsagePricingSemantics::Disjoint => usage.input_tokens,
        UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => usage
            .input_tokens
            .checked_sub(usage.cache_read_tokens)?
            .checked_sub(usage.cache_write_tokens)?,
    };
    if priced_input_tokens < 0 {
        return None;
    }
    // Prices are integer micro-USD per million tokens.  This represents values
    // such as $0.30/M exactly without floats and rounds only the final ledger
    // amount up to its documented whole-micro-USD storage unit.
    let units = i128::from(priced_input_tokens)
        .checked_mul(i128::from(profile.input_micro_usd_per_million_tokens))?
        .checked_add(
            i128::from(usage.output_tokens)
                .checked_mul(i128::from(profile.output_micro_usd_per_million_tokens))?,
        )?
        .checked_add(
            i128::from(usage.cache_read_tokens)
                .checked_mul(i128::from(profile.cache_read_micro_usd_per_million_tokens))?,
        )?
        .checked_add(
            i128::from(usage.cache_write_tokens)
                .checked_mul(i128::from(profile.cache_write_micro_usd_per_million_tokens))?,
        )?;
    if units < 0 {
        return None;
    }
    i64::try_from(units.checked_add(999_999)?.checked_div(1_000_000)?).ok()
}

/// Price a local foreground estimate using the same provider-bin semantics as
/// adaptive admission. `cache_aware` is true only for the exact source
/// lineage whose provider response supplied a cache-read counter; a rewritten
/// compacted lineage must pass false until it proves a new hit.
pub fn estimated_request_cost_micro_usd(
    facts: &RequestFacts,
    input_tokens: i64,
    cache_aware: bool,
) -> Option<i64> {
    if input_tokens < 0
        || !facts.profile.pricing_known
        || !facts.profile.cache_write_price_known
        || !facts.cache_write_price_known
    {
        return None;
    }
    let cache_read_tokens = if cache_aware {
        facts.observed_cache_read_tokens?
    } else {
        0
    };
    let cache_write_tokens = if cache_aware {
        facts.observed_cache_write_tokens.unwrap_or(0)
    } else {
        0
    };
    if cache_read_tokens < 0
        || cache_write_tokens < 0
        || cache_read_tokens
            .checked_add(cache_write_tokens)
            .is_none_or(|cached| cached > input_tokens)
    {
        return None;
    }
    let billed_input_tokens = match facts.profile.pricing_semantics {
        UsagePricingSemantics::Disjoint => input_tokens
            .checked_sub(cache_read_tokens)?
            .checked_sub(cache_write_tokens)?,
        UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => input_tokens,
    };
    checkpoint_cost_micro_usd(
        &Usage {
            input_tokens: billed_input_tokens,
            cache_read_tokens,
            cache_write_tokens,
            cache_read_reported: cache_aware,
            pricing_semantics: facts.profile.pricing_semantics,
            ..Usage::default()
        },
        &facts.profile,
    )
}

/// Price the raw tokens avoided by one completed foreground request.
///
/// This deliberately uses the provider usage that completed the request,
/// rather than cache bins retained on the session before that request. An
/// explicit cache-read miss values every avoided token at the ordinary input
/// rate. For a hit, only the portion covered by the provider's reported read
/// bin is valued at the discounted read rate; any remaining avoided tokens
/// stay at the ordinary rate. Missing or inconsistent provider bins are an
/// accounting unknown and therefore return zero.
pub fn estimated_gross_savings_from_usage(
    facts: &RequestFacts,
    usage: &Usage,
    original_input_tokens: i64,
    forwarded_input_tokens: i64,
) -> i64 {
    let raw_avoided_tokens = original_input_tokens
        .saturating_sub(forwarded_input_tokens)
        .max(0);
    if raw_avoided_tokens == 0
        || !facts.profile.pricing_known
        || !facts.profile.cache_write_price_known
        || !facts.cache_write_price_known
        || usage.pricing_semantics != facts.profile.pricing_semantics
        || usage.input_tokens < 0
        || usage.output_tokens < 0
        || usage.cache_read_tokens < 0
        || usage.cache_write_tokens < 0
        || !usage.cache_read_reported
    {
        return 0;
    }
    let total_input_tokens = match usage.pricing_semantics {
        UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => usage.input_tokens,
        UsagePricingSemantics::Disjoint => usage
            .input_tokens
            .checked_add(usage.cache_read_tokens)
            .and_then(|tokens| tokens.checked_add(usage.cache_write_tokens))
            .unwrap_or(0),
    };
    let cached_tokens = usage
        .cache_read_tokens
        .checked_add(usage.cache_write_tokens);
    if total_input_tokens <= 0
        || cached_tokens.is_none()
        || (matches!(
            usage.pricing_semantics,
            UsagePricingSemantics::OpenAiInputIncludesCacheSubsets
        ) && cached_tokens.is_some_and(|cached| cached > usage.input_tokens))
        || (usage.cache_write_tokens > 0 && !facts.profile.cache_write_price_known)
    {
        return 0;
    }

    // The local byte/token estimator may exceed the provider's billable input
    // total. Never turn that mismatch into optimistic savings; raw avoided
    // tokens remain recorded separately for diagnostics.
    let avoided_tokens = raw_avoided_tokens.min(total_input_tokens);
    let cached_avoided_tokens = usage.cache_read_tokens.min(avoided_tokens);
    let uncached_avoided_tokens = avoided_tokens.saturating_sub(cached_avoided_tokens);
    let price_tokens = |tokens: i64, price: i64| -> Option<i64> {
        if tokens < 0 || price < 0 {
            return None;
        }
        let units = i128::from(tokens).checked_mul(i128::from(price))?;
        i64::try_from(units.checked_add(999_999)?.checked_div(1_000_000)?).ok()
    };
    let uncached_cost = price_tokens(
        uncached_avoided_tokens,
        facts.profile.input_micro_usd_per_million_tokens,
    );
    let cached_cost = price_tokens(
        cached_avoided_tokens,
        facts.profile.cache_read_micro_usd_per_million_tokens,
    );
    uncached_cost
        .and_then(|uncached| cached_cost.and_then(|cached| uncached.checked_add(cached)))
        .unwrap_or(0)
}
pub fn validate(bytes: &[u8], max_bytes: usize, max_item: usize) -> Result<Checkpoint, String> {
    if bytes.len() > max_bytes {
        return Err("checkpoint exceeds size limit".into());
    }
    let c: Checkpoint = serde_json::from_slice(bytes).map_err(|_| "checkpoint schema invalid")?;
    for s in c
        .facts
        .iter()
        .chain(&c.decisions)
        .chain(&c.constraints)
        .chain(&c.open_tasks)
        .chain(std::iter::once(&c.recent_context))
    {
        if s.len() > max_item {
            return Err("checkpoint field exceeds size limit".into());
        }
    }
    for artifact in &c.artifacts {
        if [
            artifact.name.as_str(),
            artifact.reference.as_str(),
            artifact.state.as_str(),
        ]
        .iter()
        .any(|field| field.len() > max_item)
        {
            return Err("checkpoint artifact field exceeds size limit".into());
        }
    }
    // Provider-native checkpoints contain an opaque, provider-encrypted
    // compaction item. Its encrypted bytes are validated by the provider
    // adapter before reaching this generic checkpoint validator; scanning
    // ciphertext for plaintext credential markers both cannot establish
    // secrecy and can spuriously reject a safe native checkpoint.
    if c.provider_native_output.is_empty() && !secret_free(&c) {
        return Err("checkpoint contains sensitive value".into());
    }
    Ok(c)
}
pub fn secret_free(c: &Checkpoint) -> bool {
    let text = serde_json::to_string(c)
        .unwrap_or_default()
        .to_ascii_lowercase();
    let patterns = [
        "bearer ",
        "api_key=",
        "api-key=",
        "-----begin private key",
        "sk-",
        "xoxb-",
    ];
    !patterns.iter().any(|p| text.contains(p))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        model::{ProviderKind, UsagePricingSemantics},
        provider::{ProviderAdapter, model_profile},
    };

    #[test]
    fn openai_total_input_does_not_double_count_cached_subsets() {
        let profile = model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap();
        let usage = Usage {
            input_tokens: 100,
            cache_read_tokens: 40,
            cache_write_tokens: 20,
            pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
            ..Usage::default()
        };
        // 40 ordinary * $2.50/M + 40 reads * $0.25/M + 20 writes * $3.125/M.
        assert_eq!(checkpoint_cost_micro_usd(&usage, &profile), Some(173));
        let invalid = Usage {
            input_tokens: 10,
            cache_read_tokens: 11,
            pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
            ..Usage::default()
        };
        assert_eq!(checkpoint_cost_micro_usd(&invalid, &profile), None);
    }

    #[test]
    fn unknown_mixed_write_rate_is_not_priced_as_five_minutes() {
        let mut profile =
            model_profile(ProviderKind::AnthropicMessages, "claude-sonnet-4-6", None).unwrap();
        profile.cache_write_price_known = false;
        assert_eq!(
            checkpoint_cost_micro_usd(
                &Usage {
                    cache_write_tokens: 1,
                    ..Usage::default()
                },
                &profile
            ),
            None
        );
    }

    #[test]
    fn provider_native_encrypted_checkpoint_does_not_apply_plaintext_secret_scanning() {
        let checkpoint = Checkpoint {
            facts: vec![],
            decisions: vec![],
            constraints: vec![],
            open_tasks: vec![],
            artifacts: vec![],
            recent_context: String::new(),
            provider_native_output: vec![serde_json::json!({
                "type": "compaction",
                "encrypted_content": "sk-opaque-provider-ciphertext"
            })],
        };
        let bytes = serde_json::to_vec(&checkpoint).unwrap();
        assert!(validate(&bytes, 1024, 32).is_ok());
    }

    #[test]
    fn provider_native_checkpoint_uses_the_configured_response_bound() {
        let checkpoint = Checkpoint {
            facts: vec![],
            decisions: vec![],
            constraints: vec![],
            open_tasks: vec![],
            artifacts: vec![],
            recent_context: String::new(),
            provider_native_output: vec![serde_json::json!({
                "type": "compaction",
                "encrypted_content": "x".repeat(96 * 1024)
            })],
        };
        let bytes = serde_json::to_vec(&checkpoint).unwrap();
        assert!(validate(&bytes, 64 * 1024, 8 * 1024).is_err());
        assert!(validate(&bytes, 256 * 1024, 8 * 1024).is_ok());
    }

    #[test]
    fn adaptive_prices_checkpoint_bins_and_expired_to_compacted_resume() {
        let profile = model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap();
        let decision = economic_decision(10_000, &profile).unwrap();
        assert_eq!(decision.checkpoint_cache_read_tokens, 0);
        assert_eq!(decision.checkpoint_uncached_input_tokens, 256);
        assert_eq!(decision.checkpoint_cache_write_tokens, 256);
        assert_eq!(decision.checkpoint_output_tokens, 1024);
        assert_eq!(decision.estimated_compacted_input_tokens, 2048);
        assert_eq!(decision.checkpoint_cost_micro_usd, 41_800);
        assert_eq!(decision.expired_input_cost_micro_usd, 25_000);
        assert_eq!(decision.compacted_input_cost_micro_usd, 5_120);
        assert_eq!(decision.per_resume_savings_micro_usd, 19_880);
        assert!(
            !decision.accepted,
            "one configured future resume must not repay a conservatively priced checkpoint"
        );
    }

    #[test]
    fn adaptive_requires_observed_reuse_and_prices_native_prefix_as_uncached() {
        let mut facts = RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "session".into(),
            stream: false,
            ttl_secs: 1800,
            whole_request_tokens: 40_000,
            cacheable_prefix_tokens: 30_000,
            estimated_compacted_input_tokens: 2_048,
            observed_total_input_tokens: Some(40_000),
            observed_cache_read_tokens: Some(0),
            observed_cache_write_tokens: Some(0),
            cache_write_price_known: true,
            profile: model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap(),
            canonical: serde_json::json!({
                "model": "gpt-5.6-terra",
                "input": [{"role": "user", "content": "context"}]
            }),
            recent_turns: 2,
            source_lineage: crate::model::SourceLineage {
                digest: [0; 32],
                item_count: 1,
            },
            keep_warm_safe: false,
        };
        facts.profile.expected_output_tokens = 1;
        facts.profile.required_savings_micro_usd = 0;
        facts.profile.safety_margin_micro_usd = 0;
        assert!(observed_reuse_economic_decision(&facts, 0).is_none());
        let decision = observed_reuse_economic_decision(&facts, 3).unwrap();
        assert_eq!(decision.checkpoint_cache_read_tokens, 0);
        assert!(decision.checkpoint_cost_micro_usd > 75_000);
        assert_eq!(decision.expired_input_cost_micro_usd, 100_000);
        assert_eq!(decision.expected_resume_cache_reads, 3);
        assert!(decision.accepted);
    }

    #[test]
    fn adaptive_prices_observed_cache_bins_and_rejects_unrepaid_checkpoint() {
        let canonical = serde_json::json!({
            "model": "gpt-5.6-terra",
            "input": [{"role": "user", "content": "context"}]
        });
        let mut facts = RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "cache-aware".into(),
            stream: false,
            ttl_secs: 1800,
            whole_request_tokens: 40_000,
            cacheable_prefix_tokens: 30_000,
            estimated_compacted_input_tokens: 2_048,
            observed_total_input_tokens: Some(40_000),
            observed_cache_read_tokens: Some(30_000),
            observed_cache_write_tokens: Some(0),
            cache_write_price_known: true,
            profile: model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap(),
            canonical: canonical.clone(),
            recent_turns: 2,
            source_lineage: crate::provider::source_lineage(
                ProviderKind::OpenAiResponses,
                &canonical,
            )
            .unwrap(),
            keep_warm_safe: false,
        };
        facts.profile.expected_output_tokens = 1;
        let decision = observed_reuse_economic_decision(&facts, 3).unwrap();
        assert_eq!(decision.expired_input_cost_micro_usd, 32_500);
        assert_eq!(decision.compacted_input_cost_micro_usd, 5_120);
        assert_eq!(decision.per_resume_savings_micro_usd, 27_380);
        assert_eq!(decision.checkpoint_cost_micro_usd, 101_455);
        assert_eq!(decision.total_savings_micro_usd, 82_140);
        assert_eq!(decision.total_raw_tokens_saved, 73_599);
        assert!(!decision.accepted);

        // The previous uncached valuation would have admitted this same
        // checkpoint at three resumes; explicit cache bins must prevent that.
        facts.observed_cache_read_tokens = Some(0);
        assert!(
            observed_reuse_economic_decision(&facts, 3)
                .expect("explicit zero is provider evidence")
                .accepted
        );
    }

    #[test]
    fn adaptive_missing_cache_bins_fail_closed() {
        let canonical = serde_json::json!({
            "model": "gpt-5.6-terra",
            "input": [{"role": "user", "content": "context"}]
        });
        let mut facts = RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "missing-bin".into(),
            stream: false,
            ttl_secs: 1800,
            whole_request_tokens: 40_000,
            cacheable_prefix_tokens: 30_000,
            estimated_compacted_input_tokens: 2_048,
            observed_total_input_tokens: Some(40_000),
            observed_cache_read_tokens: None,
            observed_cache_write_tokens: None,
            cache_write_price_known: true,
            profile: model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap(),
            canonical: canonical.clone(),
            recent_turns: 2,
            source_lineage: crate::provider::source_lineage(
                ProviderKind::OpenAiResponses,
                &canonical,
            )
            .unwrap(),
            keep_warm_safe: false,
        };
        facts.profile.expected_output_tokens = 1;
        assert!(observed_reuse_economic_decision(&facts, 3).is_none());
    }

    #[test]
    fn anthropic_observed_cache_bins_use_disjoint_pricing() {
        let canonical = serde_json::json!({
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "context"}]
        });
        let mut facts = crate::provider::anthropic::Anthropic
            .inspect_request(
                &canonical,
                &http::HeaderMap::from_iter([(
                    http::header::HeaderName::from_static("x-cash-burst-session-id"),
                    http::HeaderValue::from_static("anthropic-cache-aware"),
                )]),
            )
            .unwrap();
        facts.whole_request_tokens = 40_000;
        facts.cacheable_prefix_tokens = 30_000;
        facts.estimated_compacted_input_tokens = 2_048;
        facts.observed_total_input_tokens = Some(40_000);
        facts.observed_cache_read_tokens = Some(30_000);
        facts.observed_cache_write_tokens = Some(0);
        facts.profile.expected_output_tokens = 1;
        let decision = observed_reuse_economic_decision(&facts, 1).unwrap();
        assert_eq!(decision.expired_input_cost_micro_usd, 39_000);
        assert_eq!(decision.compacted_input_cost_micro_usd, 6_144);
    }

    #[test]
    fn foreground_savings_uses_anthropic_disjoint_read_bins() {
        let canonical = serde_json::json!({
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "context"}]
        });
        let mut facts = crate::provider::anthropic::Anthropic
            .inspect_request(
                &canonical,
                &http::HeaderMap::from_iter([(
                    http::header::HeaderName::from_static("x-cash-burst-session-id"),
                    http::HeaderValue::from_static("anthropic-foreground-pricing"),
                )]),
            )
            .unwrap();
        facts.profile.input_micro_usd_per_million_tokens = 1_000_000;
        facts.profile.cache_read_micro_usd_per_million_tokens = 100_000;
        let miss = estimated_gross_savings_from_usage(
            &facts,
            &Usage {
                input_tokens: 298_000,
                cache_read_reported: true,
                pricing_semantics: UsagePricingSemantics::Disjoint,
                ..Usage::default()
            },
            300_000,
            2_000,
        );
        let hit = estimated_gross_savings_from_usage(
            &facts,
            &Usage {
                input_tokens: 98_000,
                cache_read_tokens: 200_000,
                cache_read_reported: true,
                pricing_semantics: UsagePricingSemantics::Disjoint,
                ..Usage::default()
            },
            300_000,
            2_000,
        );
        assert_eq!(miss, 298_000);
        assert_eq!(hit, 118_000);
        assert!(miss > hit);
    }

    #[test]
    fn adaptive_prices_full_anthropic_requests_on_the_same_basis() {
        use crate::provider::{ProviderAdapter, anthropic::Anthropic};
        let mut facts = Anthropic
            .inspect_request(
                &serde_json::json!({
                    "model": "claude-sonnet-4-6",
                    "messages": [
                        {"role": "user", "content": "old"},
                        {"role": "assistant", "content": "middle"},
                        {"role": "user", "content": "tail"}
                    ]
                }),
                &http::HeaderMap::from_iter([(
                    http::header::HeaderName::from_static("x-cash-burst-session-id"),
                    http::HeaderValue::from_static("anthropic-economics"),
                )]),
            )
            .unwrap();
        facts.whole_request_tokens = 40_000;
        facts.cacheable_prefix_tokens = 30_000;
        facts.estimated_compacted_input_tokens = 2_048;
        facts.observed_total_input_tokens = Some(40_000);
        facts.observed_cache_read_tokens = Some(0);
        facts.observed_cache_write_tokens = Some(0);
        facts.profile.expected_output_tokens = 1;
        facts.profile.expected_resume_cache_reads = 1;
        facts.profile.estimated_checkpoint_uncached_input_tokens = 0;
        facts.profile.estimated_checkpoint_cache_write_tokens = 0;

        let one = observed_reuse_economic_decision(&facts, 1).unwrap();
        assert_eq!(one.expired_input_cost_micro_usd, 120_000);
        assert!(
            !one.accepted,
            "one observed reuse cannot repay the checkpoint"
        );

        let two = observed_reuse_economic_decision(&facts, 2).unwrap();
        assert!(two.compacted_input_cost_micro_usd < two.expired_input_cost_micro_usd);
        assert!(
            two.accepted,
            "a second observed reuse makes net savings positive"
        );
    }

    #[test]
    fn adaptive_rejects_short_and_expensive_profiles_and_unknown_prices() {
        let mut profile =
            model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap();
        let short = economic_decision(profile.minimum_cacheable_tokens, &profile).unwrap();
        assert_eq!(short.per_resume_savings_micro_usd, 0);
        assert!(!short.accepted);

        profile.expected_output_tokens = 100_000;
        let expensive = economic_decision(10_000, &profile).unwrap();
        assert!(!expensive.accepted);

        profile.cache_write_price_known = false;
        assert!(economic_decision(10_000, &profile).is_none());
        profile.cache_write_price_known = true;
        profile.pricing_known = false;
        assert!(economic_decision(10_000, &profile).is_none());
    }

    #[test]
    fn adaptive_uses_disjoint_anthropic_counter_bins() {
        let profile =
            model_profile(ProviderKind::AnthropicMessages, "claude-sonnet-4-6", None).unwrap();
        let decision = economic_decision(10_000, &profile).unwrap();
        assert_eq!(decision.checkpoint_cost_micro_usd, 46_128);
        assert_eq!(decision.expired_input_cost_micro_usd, 30_000);
        assert_eq!(decision.compacted_input_cost_micro_usd, 6_144);
        assert!(!decision.accepted);
    }
}
