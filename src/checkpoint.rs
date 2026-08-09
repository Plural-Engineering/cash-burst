use crate::model::{
    Checkpoint, ModelProfile, ObservedProviderUsage, ProviderKind, RequestFacts, Usage,
    UsagePricingSemantics,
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
    /// resumes, after paying the selected compaction overhead once. For
    /// native foreground compaction this is incremental work inside the
    /// ordinary generation; standalone compaction includes its full request.
    pub total_raw_tokens_saved: i64,
    pub per_resume_raw_tokens_saved: i64,
    pub required_savings_micro_usd: i64,
    pub safety_margin_micro_usd: i64,
    pub accepted: bool,
    /// Cumulative provider bins used by the adaptive mix model.  `None` marks
    /// the legacy configured-profile estimate, which has no provider evidence.
    pub observed_provider_usage: Option<ObservedProviderUsage>,
    pub observation_provenance: &'static str,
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
        observed_provider_usage: None,
        observation_provenance: "configured_profile_estimate",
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
        observed_provider_usage: None,
        observation_provenance: "configured_profile_estimate",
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

fn observed_mix_input_cost_micro_usd(
    input_tokens: i64,
    output_tokens: i64,
    observed: &ObservedProviderUsage,
    profile: &ModelProfile,
) -> Option<i64> {
    if input_tokens <= 0
        || output_tokens < 0
        || observed.observation_count <= 0
        || observed.input_tokens <= 0
        || observed.cache_read_tokens < 0
        || observed.cache_write_tokens < 0
        || observed.pricing_semantics != profile.pricing_semantics
        || !profile.pricing_known
        || (observed.cache_write_tokens > 0 && !profile.cache_write_price_known)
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
    let (denominator, uncached_tokens) = match profile.pricing_semantics {
        UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => {
            let cached = observed
                .cache_read_tokens
                .checked_add(observed.cache_write_tokens)?;
            (
                observed.input_tokens,
                observed.input_tokens.checked_sub(cached)?,
            )
        }
        UsagePricingSemantics::Disjoint => {
            let denominator = observed
                .input_tokens
                .checked_add(observed.cache_read_tokens)?
                .checked_add(observed.cache_write_tokens)?;
            (denominator, observed.input_tokens)
        }
    };
    if denominator <= 0 {
        return None;
    }
    let weighted_input_rate = i128::from(uncached_tokens)
        .checked_mul(i128::from(profile.input_micro_usd_per_million_tokens))?
        .checked_add(
            i128::from(observed.cache_read_tokens)
                .checked_mul(i128::from(profile.cache_read_micro_usd_per_million_tokens))?,
        )?
        .checked_add(
            i128::from(observed.cache_write_tokens)
                .checked_mul(i128::from(profile.cache_write_micro_usd_per_million_tokens))?,
        )?;
    let denominator_units = i128::from(denominator).checked_mul(1_000_000)?;
    let total_units = i128::from(input_tokens)
        .checked_mul(weighted_input_rate)?
        .checked_add(
            i128::from(output_tokens)
                .checked_mul(i128::from(denominator))?
                .checked_mul(i128::from(profile.output_micro_usd_per_million_tokens))?,
        )?;
    let rounded = total_units
        .checked_add(denominator_units.checked_sub(1)?)?
        .checked_div(denominator_units)?;
    i64::try_from(rounded).ok()
}

fn cumulative_economic_decision_for_requests(
    cacheable_prefix_tokens: i64,
    checkpoint_input_tokens: i64,
    uncompacted_input_tokens: i64,
    compacted_input_tokens: i64,
    profile: &ModelProfile,
    observed: ObservedProviderUsage,
) -> Option<EconomicDecision> {
    if cacheable_prefix_tokens < 0
        || checkpoint_input_tokens <= 0
        || uncompacted_input_tokens <= 0
        || compacted_input_tokens <= 0
        || profile.minimum_cacheable_tokens <= 0
        || profile.estimated_checkpoint_uncached_input_tokens < 0
        || profile.estimated_checkpoint_cache_write_tokens < 0
        || profile.expected_resume_cache_reads <= 0
        || profile.required_savings_micro_usd < 0
        || profile.safety_margin_micro_usd < 0
        || !profile.pricing_known
        || !profile.cache_write_price_known
    {
        return None;
    }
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
        observed_mix_input_cost_micro_usd(uncompacted_input_tokens, 0, &observed, profile)?;
    // A rewritten compacted request has a new cache lineage. Price it as a
    // fresh provider request until a later response supplies new evidence.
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
        accepted: cacheable_prefix_tokens >= profile.minimum_cacheable_tokens
            && per_resume_savings_micro_usd > 0
            && total_savings_micro_usd > hurdle
            && total_raw_tokens_saved > 0,
        observed_provider_usage: Some(observed),
        observation_provenance: "cumulative_provider_reported_session_lineage",
    })
}

/// Price an Adaptive native foreground-compaction admission from the
/// cumulative provider mix for the exact session lineage.
///
/// Server-side Responses compaction runs inside the next ordinary
/// `/responses` generation.  There is therefore no second request payload to
/// charge here: only the configured conservative incremental compaction
/// overhead (non-prefix input, cache creation, and output) is added to the
/// future-resume comparison.  Standalone `/responses/compact` economics stay
/// in [`cumulative_economic_decision_for_requests`].
fn cumulative_native_economic_decision_for_requests(
    cacheable_prefix_tokens: i64,
    uncompacted_input_tokens: i64,
    compacted_input_tokens: i64,
    profile: &ModelProfile,
    observed: ObservedProviderUsage,
) -> Option<EconomicDecision> {
    if cacheable_prefix_tokens < 0
        || uncompacted_input_tokens <= 0
        || compacted_input_tokens <= 0
        || profile.minimum_cacheable_tokens <= 0
        || profile.estimated_checkpoint_uncached_input_tokens < 0
        || profile.estimated_checkpoint_cache_write_tokens < 0
        || profile.expected_output_tokens <= 0
        || profile.expected_resume_cache_reads <= 0
        || profile.required_savings_micro_usd < 0
        || profile.safety_margin_micro_usd < 0
        || !profile.pricing_known
        || !profile.cache_write_price_known
    {
        return None;
    }

    // The profile's checkpoint bounds are the only local estimate allowed in
    // this path. They describe incremental native compaction work, not the
    // complete foreground transcript, and are priced fail-closed with the
    // provider's configured counter semantics.
    let checkpoint_uncached_input_tokens = profile.estimated_checkpoint_uncached_input_tokens;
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
        observed_mix_input_cost_micro_usd(uncompacted_input_tokens, 0, &observed, profile)?;
    // A native compaction item establishes a fresh provider cache lineage.
    // Until a later response proves a hit, price its compacted request as an
    // uncached input on the registered profile.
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
        checkpoint_billed_input_tokens.checked_add(profile.expected_output_tokens)?;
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
        accepted: cacheable_prefix_tokens >= profile.minimum_cacheable_tokens
            && per_resume_savings_micro_usd > 0
            && total_savings_micro_usd > hurdle
            && total_raw_tokens_saved > 0,
        observed_provider_usage: Some(observed),
        observation_provenance: "cumulative_provider_reported_session_lineage_native_incremental",
    })
}

/// Price standalone/background compaction admission from cumulative provider
/// bins for the exact session/lineage. This path deliberately includes the
/// complete `/responses/compact` request because it is a separate provider
/// operation; native foreground compaction uses
/// [`cumulative_native_reuse_economic_decision`] instead.
pub fn cumulative_standalone_reuse_economic_decision(
    facts: &RequestFacts,
    observed_post_idle_reuses: i64,
    observed: ObservedProviderUsage,
) -> Option<EconomicDecision> {
    if observed_post_idle_reuses <= 0
        || observed.observation_count <= 0
        || facts.whole_request_tokens <= 0
        || facts.cacheable_prefix_tokens <= 0
        || facts.cacheable_prefix_tokens > facts.whole_request_tokens
        || facts.profile.expected_output_tokens <= 0
        || facts.profile.estimated_compacted_input_tokens < facts.profile.expected_output_tokens
        || observed.pricing_semantics != facts.profile.pricing_semantics
    {
        return None;
    }
    let observed_input = facts
        .observed_total_input_tokens
        .filter(|tokens| *tokens > 0)?;
    let expected_semantics = match facts.provider {
        ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat => {
            UsagePricingSemantics::OpenAiInputIncludesCacheSubsets
        }
        ProviderKind::AnthropicMessages => UsagePricingSemantics::Disjoint,
    };
    if facts.profile.pricing_semantics != expected_semantics
        || facts.profile.cache_write_price_known != facts.cache_write_price_known
        || matches!(
            facts.provider,
            ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat
        ) && matches!(
            facts.model.as_str(),
            "gpt-5.6" | "gpt-5.6-sol" | "gpt-5.6-terra"
        ) && facts.whole_request_tokens > 272_000
        || matches!(facts.provider, ProviderKind::AnthropicMessages)
            && facts.whole_request_tokens > 200_000
    {
        return None;
    }
    let checkpoint_request = crate::provider::adapter(facts.provider, false)
        .checkpoint_request(facts)
        .ok()?;
    let checkpoint_request_tokens = crate::provider::estimated_tokens(&checkpoint_request);
    if checkpoint_request_tokens <= 0 {
        return None;
    }
    let mut profile = facts.profile.clone();
    profile.estimated_compacted_input_tokens = facts
        .estimated_compacted_input_tokens
        .max(profile.estimated_compacted_input_tokens);
    cumulative_economic_decision_for_requests(
        facts.cacheable_prefix_tokens.min(observed_input),
        checkpoint_request_tokens.max(facts.whole_request_tokens.max(observed_input)),
        facts.whole_request_tokens.max(observed_input),
        profile.estimated_compacted_input_tokens,
        &profile,
        observed,
    )
}

/// Compatibility alias for callers that used the pre-separation name. New
/// code should choose the explicit standalone or native function so the two
/// provider economics cannot be mixed accidentally.
pub fn cumulative_reuse_economic_decision(
    facts: &RequestFacts,
    observed_post_idle_reuses: i64,
    observed: ObservedProviderUsage,
) -> Option<EconomicDecision> {
    cumulative_standalone_reuse_economic_decision(facts, observed_post_idle_reuses, observed)
}

/// Price native foreground compaction from provider-reported cumulative bins.
/// Unlike [`cumulative_reuse_economic_decision`], this never serializes or
/// prices a standalone checkpoint request: native compaction is part of the
/// next ordinary Responses generation and only its bounded incremental
/// overhead belongs in the admission hurdle.
pub fn cumulative_native_reuse_economic_decision(
    facts: &RequestFacts,
    observed: ObservedProviderUsage,
) -> Option<EconomicDecision> {
    if facts.provider != ProviderKind::OpenAiResponses
        || observed.observation_count <= 0
        || facts.whole_request_tokens <= 0
        || facts.cacheable_prefix_tokens <= 0
        || facts.cacheable_prefix_tokens > facts.whole_request_tokens
        || facts.profile.expected_output_tokens <= 0
        || facts.profile.estimated_compacted_input_tokens < facts.profile.expected_output_tokens
        || observed.pricing_semantics != facts.profile.pricing_semantics
    {
        return None;
    }
    let observed_input = facts
        .observed_total_input_tokens
        .filter(|tokens| *tokens > 0)?;
    let expected_semantics = match facts.provider {
        ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat => {
            UsagePricingSemantics::OpenAiInputIncludesCacheSubsets
        }
        ProviderKind::AnthropicMessages => UsagePricingSemantics::Disjoint,
    };
    if facts.profile.pricing_semantics != expected_semantics
        || facts.profile.cache_write_price_known != facts.cache_write_price_known
        || matches!(
            facts.provider,
            ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat
        ) && matches!(
            facts.model.as_str(),
            "gpt-5.6" | "gpt-5.6-sol" | "gpt-5.6-terra"
        ) && facts.whole_request_tokens > 272_000
        || matches!(facts.provider, ProviderKind::AnthropicMessages)
            && facts.whole_request_tokens > 200_000
    {
        return None;
    }
    let mut profile = facts.profile.clone();
    profile.estimated_compacted_input_tokens = facts
        .estimated_compacted_input_tokens
        .max(profile.estimated_compacted_input_tokens);
    cumulative_native_economic_decision_for_requests(
        facts.cacheable_prefix_tokens.min(observed_input),
        facts.whole_request_tokens.max(observed_input),
        profile.estimated_compacted_input_tokens,
        &profile,
        observed,
    )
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
        // 40 ordinary * $2.00/M + 40 reads * $0.20/M + 20 writes * $2.50/M.
        assert_eq!(checkpoint_cost_micro_usd(&usage, &profile), Some(138));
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
        assert_eq!(decision.checkpoint_cost_micro_usd, 33_440);
        assert_eq!(decision.expired_input_cost_micro_usd, 20_000);
        assert_eq!(decision.compacted_input_cost_micro_usd, 4_096);
        assert_eq!(decision.per_resume_savings_micro_usd, 15_904);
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
        assert_eq!(decision.expired_input_cost_micro_usd, 80_000);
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
        assert_eq!(decision.expired_input_cost_micro_usd, 26_000);
        assert_eq!(decision.compacted_input_cost_micro_usd, 4_096);
        assert_eq!(decision.per_resume_savings_micro_usd, 21_904);
        assert_eq!(decision.checkpoint_cost_micro_usd, 81_164);
        assert_eq!(decision.total_savings_micro_usd, 65_712);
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
    fn retry14_cumulative_provider_mix_replays_horizon_four_admission() {
        // Exact Adaptive foreground bins from cache-reuse-oauth-marker-prefix
        // retry14.  The replay is deliberately provider-only: local
        // economic_reject rows have zero usage and must never enter this mix.
        let bins = [
            (22_181, 0),
            (31_162, 21_248),
            (31_270, 0),
            (51_392, 30_464),
            (51_503, 50_944),
            (51_686, 50_944),
            (51_774, 50_944),
            (53_432, 0),
            (53_515, 52_992),
            (53_613, 52_992),
            (53_701, 52_992),
            (53_802, 52_992),
            (53_917, 52_992),
            (54_165, 52_992),
        ];
        let canonical = serde_json::json!({
            "model": "gpt-5.6-terra",
            "input": [{"role": "user", "content": "retry14"}],
            "prompt_cache_key": "retry14"
        });
        let mut facts = RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "retry14".into(),
            stream: false,
            ttl_secs: 1800,
            whole_request_tokens: 54_165,
            cacheable_prefix_tokens: 50_000,
            estimated_compacted_input_tokens: 2_048,
            observed_total_input_tokens: Some(54_165),
            observed_cache_read_tokens: Some(52_992),
            observed_cache_write_tokens: Some(0),
            cache_write_price_known: true,
            profile: model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap(),
            canonical,
            recent_turns: 2,
            source_lineage: crate::model::SourceLineage {
                digest: [14; 32],
                item_count: 1,
            },
            keep_warm_safe: false,
        };
        facts.profile.expected_output_tokens = 1;
        facts.profile.expected_resume_cache_reads = 4;
        facts.profile.required_savings_micro_usd = 0;
        facts.profile.safety_margin_micro_usd = 0;

        let mut observed: Option<ObservedProviderUsage> = None;
        for (input_tokens, cache_read_tokens) in bins {
            let usage = Usage {
                input_tokens,
                cache_read_tokens,
                cache_read_reported: true,
                pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                ..Usage::default()
            };
            if let Some(total) = observed.as_mut() {
                total
                    .checked_add_usage(&usage)
                    .expect("retry14 bins share one OpenAI pricing semantics");
            } else {
                observed = ObservedProviderUsage::from_usage(&usage);
            }
        }
        let observed = observed.expect("retry14 contains provider bins");
        assert_eq!(observed.observation_count, 14);
        assert_eq!(observed.input_tokens, 667_113);
        assert_eq!(observed.cache_read_tokens, 522_496);
        assert_eq!(observed.cache_write_tokens, 0);

        for horizon in 1..=4 {
            facts.profile.expected_resume_cache_reads = horizon;
            let decision = cumulative_reuse_economic_decision(&facts, 1, observed)
                .expect("deterministic replay should produce a decision");
            assert_eq!(
                decision.observation_provenance,
                "cumulative_provider_reported_session_lineage"
            );
            assert_eq!(decision.observed_provider_usage, Some(observed));
            if horizon < 4 {
                assert!(!decision.accepted, "horizon {horizon} must not amortize");
            } else {
                assert!(
                    decision.accepted,
                    "horizon four should amortize Retry14 mix"
                );
                assert_eq!(decision.checkpoint_cost_micro_usd, 109_494);
                assert_eq!(decision.expired_input_cost_micro_usd, 31_969);
                assert_eq!(decision.compacted_input_cost_micro_usd, 4_096);
                assert_eq!(decision.total_savings_micro_usd, 111_492);
            }
            let native = cumulative_native_reuse_economic_decision(&facts, observed)
                .expect("native replay should produce a decision");
            assert_eq!(
                native.observation_provenance,
                "cumulative_provider_reported_session_lineage_native_incremental"
            );
            assert!(
                native.accepted,
                "native horizon {horizon} should amortize Retry14 mix"
            );
            assert_eq!(native.checkpoint_uncached_input_tokens, 256);
            assert_eq!(native.checkpoint_cache_write_tokens, 256);
            assert_eq!(native.checkpoint_cost_micro_usd, 1_164);
            assert_eq!(native.total_savings_micro_usd, 27_873 * horizon);
        }
    }

    #[test]
    fn retry15_native_incremental_replay_accepts_while_standalone_rejects_horizon_four() {
        // Exact successful Adaptive foreground bins from
        // cache-reuse-oauth-marker-prefix-retry15. Four local economic_reject
        // rows had zero provider usage and are intentionally excluded.
        let bins = [
            (23_837, 0),
            (27_860, 23_296),
            (27_973, 0),
            (48_096, 27_392),
            (48_190, 47_872),
            (48_345, 47_872),
            (48_429, 47_872),
            (50_086, 47_872),
            (50_168, 49_920),
            (50_266, 49_920),
        ];
        let canonical = serde_json::json!({
            "model": "gpt-5.6-terra",
            "input": [{"role": "user", "content": "retry15"}],
            "prompt_cache_key": "retry15"
        });
        let mut facts = RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "retry15".into(),
            stream: false,
            ttl_secs: 1800,
            whole_request_tokens: 50_266,
            cacheable_prefix_tokens: 48_000,
            estimated_compacted_input_tokens: 2_048,
            observed_total_input_tokens: Some(50_266),
            observed_cache_read_tokens: Some(49_920),
            observed_cache_write_tokens: Some(0),
            cache_write_price_known: true,
            profile: model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap(),
            canonical,
            recent_turns: 2,
            source_lineage: crate::model::SourceLineage {
                digest: [15; 32],
                item_count: 1,
            },
            keep_warm_safe: false,
        };
        facts.profile.expected_resume_cache_reads = 4;

        let mut observed: Option<ObservedProviderUsage> = None;
        for (input_tokens, cache_read_tokens) in bins {
            let usage = Usage {
                input_tokens,
                cache_read_tokens,
                cache_read_reported: true,
                pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                ..Usage::default()
            };
            if let Some(total) = observed.as_mut() {
                total
                    .checked_add_usage(&usage)
                    .expect("retry15 bins share one OpenAI pricing semantics");
            } else {
                observed = ObservedProviderUsage::from_usage(&usage);
            }
        }
        let observed = observed.expect("retry15 contains provider bins");
        assert_eq!(observed.observation_count, 10);
        assert_eq!(observed.input_tokens, 423_250);
        assert_eq!(observed.cache_read_tokens, 342_016);
        assert_eq!(observed.cache_write_tokens, 0);

        let native = cumulative_native_reuse_economic_decision(&facts, observed)
            .expect("native decision should remain priceable");
        assert!(
            native.accepted,
            "incremental native overhead should amortize H4"
        );
        assert_eq!(native.checkpoint_cost_micro_usd, 13_440);
        assert_eq!(native.expired_input_cost_micro_usd, 27_419);
        assert_eq!(native.compacted_input_cost_micro_usd, 4_096);
        assert_eq!(native.total_savings_micro_usd, 93_292);

        let standalone = cumulative_standalone_reuse_economic_decision(&facts, 1, observed)
            .expect("standalone decision should remain priceable");
        assert!(
            !standalone.accepted,
            "full standalone request does not repay H4"
        );
        assert!(standalone.checkpoint_cost_micro_usd > native.checkpoint_cost_micro_usd);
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
