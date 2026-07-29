use crate::model::{Checkpoint, ModelProfile, Usage, UsagePricingSemantics};
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EconomicDecision {
    pub estimated: bool,
    pub prefix_tokens: i64,
    pub checkpoint_cost_micro_usd: i64,
    pub per_resume_savings_micro_usd: i64,
    pub expected_resume_cache_reads: i64,
    pub total_savings_micro_usd: i64,
    pub required_savings_micro_usd: i64,
    pub safety_margin_micro_usd: i64,
    pub accepted: bool,
}
pub fn economic_decision(prefix: i64, profile: &ModelProfile) -> Option<EconomicDecision> {
    let checkpoint_cost = checkpoint_cost_micro_usd(
        &Usage {
            output_tokens: profile.expected_output_tokens,
            cache_write_tokens: prefix,
            ..Usage::default()
        },
        profile,
    )?;
    let full = checkpoint_cost_micro_usd(
        &Usage {
            input_tokens: prefix,
            ..Usage::default()
        },
        profile,
    )?;
    let cached = checkpoint_cost_micro_usd(
        &Usage {
            cache_read_tokens: prefix,
            ..Usage::default()
        },
        profile,
    )?;
    let per_resume_savings_micro_usd = full.checked_sub(cached)?;
    let total_savings_micro_usd =
        per_resume_savings_micro_usd.checked_mul(profile.expected_resume_cache_reads)?;
    let hurdle = checkpoint_cost
        .checked_add(profile.required_savings_micro_usd)?
        .checked_add(profile.safety_margin_micro_usd)?;
    Some(EconomicDecision {
        estimated: true,
        prefix_tokens: prefix,
        checkpoint_cost_micro_usd: checkpoint_cost,
        per_resume_savings_micro_usd,
        expected_resume_cache_reads: profile.expected_resume_cache_reads,
        total_savings_micro_usd,
        required_savings_micro_usd: profile.required_savings_micro_usd,
        safety_margin_micro_usd: profile.safety_margin_micro_usd,
        accepted: prefix >= profile.minimum_cacheable_tokens && total_savings_micro_usd >= hurdle,
    })
}
pub fn economic_gate(cost: i64, savings: i64, resumes: i64, prefix: i64, minimum: i64) -> bool {
    prefix >= minimum && cost >= 0 && savings >= 0 && cost < savings.saturating_mul(resumes.max(1))
}
pub fn checkpoint_cost_micro_usd(usage: &Usage, profile: &ModelProfile) -> Option<i64> {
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
    if !secret_free(&c) {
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
        provider::model_profile,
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
}
