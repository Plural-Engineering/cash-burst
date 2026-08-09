use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Hash, PartialOrd, Ord)]
pub enum ProviderKind {
    OpenAiResponses,
    OpenAiChat,
    AnthropicMessages,
}
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Usage {
    /// Raw provider-reported input tokens.  OpenAI reports this total inclusive
    /// of its cached subcategories; Anthropic reports a disjoint uncached value.
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cache_read_tokens: i64,
    pub cache_write_tokens: i64,
    /// Whether the provider explicitly returned a cache-read counter. A
    /// missing counter is not evidence of a cache miss and must not arm the
    /// adaptive native-compaction policy.
    pub cache_read_reported: bool,
    /// Number of provider billing iterations represented by this aggregate.
    /// Anthropic compaction can return multiple `usage.iterations`; all token
    /// bins are summed before this value reaches pricing and metrics.
    pub iteration_count: i64,
    /// The provider's counter relationship.  This is deliberately carried with
    /// usage rather than inferred from a model name, so cost code cannot turn
    /// raw counters into an accidental double charge.
    pub pricing_semantics: UsagePricingSemantics,
}

/// Cumulative provider-reported bins for one authenticated session lineage.
///
/// These counters are observations, not a promise about future turns.  The
/// adaptive economics path uses their aggregate cache/non-cache mix to price
/// a bounded future horizon; a missing cache-read bin makes the aggregate
/// unusable rather than silently treating the request as a miss.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct ObservedProviderUsage {
    pub observation_count: i64,
    pub input_tokens: i64,
    pub cache_read_tokens: i64,
    pub cache_write_tokens: i64,
    pub pricing_semantics: UsagePricingSemantics,
}

impl ObservedProviderUsage {
    pub fn from_usage(usage: &Usage) -> Option<Self> {
        if !usage.cache_read_reported
            || usage.input_tokens < 0
            || usage.cache_read_tokens < 0
            || usage.cache_write_tokens < 0
        {
            return None;
        }
        Some(Self {
            observation_count: 1,
            input_tokens: usage.input_tokens,
            cache_read_tokens: usage.cache_read_tokens,
            cache_write_tokens: usage.cache_write_tokens,
            pricing_semantics: usage.pricing_semantics,
        })
    }

    pub fn checked_add_usage(&mut self, usage: &Usage) -> Option<()> {
        let next = Self::from_usage(usage)?;
        if self.pricing_semantics != next.pricing_semantics {
            return None;
        }
        self.observation_count = self.observation_count.checked_add(next.observation_count)?;
        self.input_tokens = self.input_tokens.checked_add(next.input_tokens)?;
        self.cache_read_tokens = self.cache_read_tokens.checked_add(next.cache_read_tokens)?;
        self.cache_write_tokens = self
            .cache_write_tokens
            .checked_add(next.cache_write_tokens)?;
        Some(())
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum UsagePricingSemantics {
    /// `input_tokens`, cache reads, and cache writes are separate billable bins.
    #[default]
    Disjoint,
    /// OpenAI `input_tokens` includes the cached/read and write subsets.
    OpenAiInputIncludesCacheSubsets,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RequestFacts {
    pub provider: ProviderKind,
    pub model: String,
    pub session_id: String,
    pub stream: bool,
    pub ttl_secs: u64,
    /// Conservative local estimates; provider counters are recorded separately.
    /// The cacheable prefix excludes the retained recent tail and is never
    /// treated as the whole request.
    pub whole_request_tokens: i64,
    pub cacheable_prefix_tokens: i64,
    /// Upper bound for a rewritten request including stable instructions,
    /// tools/protocol items, the retained tail, and the checkpoint output cap.
    pub estimated_compacted_input_tokens: i64,
    /// Provider-reported total input for the completed foreground generation.
    /// Adaptive economics require this cap; local bytes/token estimates alone
    /// cannot establish a billable input bound.
    pub observed_total_input_tokens: Option<i64>,
    /// Provider-reported cached-input bin for the exact session lineage. A
    /// missing value means the provider did not expose cache-bin evidence;
    /// zero is an explicit provider-reported miss and remains meaningful.
    pub observed_cache_read_tokens: Option<i64>,
    /// Provider-reported cache-creation bin for the exact session lineage.
    /// This is retained separately because OpenAI includes cache subsets in
    /// `input_tokens` while Anthropic reports disjoint bins.
    pub observed_cache_write_tokens: Option<i64>,
    /// Whether provider cache-creation counters can be priced exactly for this
    /// request.  Kept outside the configured profile so a custom economics
    /// profile cannot erase a mixed-TTL fail-closed determination.
    pub cache_write_price_known: bool,
    pub profile: ModelProfile,
    pub canonical: serde_json::Value,
    pub recent_turns: usize,
    /// Hash-only identity of the full client transcript that produced this
    /// generation. The canonical payload may later be replaced with the exact
    /// rewritten payload sent upstream, but this lineage must not change.
    pub source_lineage: SourceLineage,
    /// Evaluation replays are allowed only when the adapter can prove the
    /// request is stateless and has no tool side effects.
    pub keep_warm_safe: bool,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ModelProfile {
    pub name: String,
    pub ttl_secs: u64,
    pub minimum_cacheable_tokens: i64,
    /// Counter relationship used when pricing local checkpoint estimates.
    pub pricing_semantics: UsagePricingSemantics,
    /// False only for decoder placeholders that have not been replaced by a
    /// built-in or explicitly configured price profile.
    pub pricing_known: bool,
    /// Exact micro-USD per million tokens, never a provider-reported value.
    pub input_micro_usd_per_million_tokens: i64,
    pub output_micro_usd_per_million_tokens: i64,
    pub cache_read_micro_usd_per_million_tokens: i64,
    pub cache_write_micro_usd_per_million_tokens: i64,
    /// False means the request has mixed Anthropic cache TTL markers and the
    /// provider response does not split creation tokens by TTL.  Costing then
    /// fails closed rather than treating every write as the 5-minute rate.
    pub cache_write_price_known: bool,
    /// Conservative local upper bounds for the non-prefix input bins of one
    /// checkpoint request. These are estimates, never provider counters.
    pub estimated_checkpoint_uncached_input_tokens: i64,
    pub estimated_checkpoint_cache_write_tokens: i64,
    pub expected_output_tokens: i64,
    /// Conservative local upper bound for one resumed compacted request,
    /// including the validated checkpoint and retained recent context.
    pub estimated_compacted_input_tokens: i64,
    pub expected_resume_cache_reads: i64,
    pub required_savings_micro_usd: i64,
    pub safety_margin_micro_usd: i64,
}
/// A validated checkpoint held only after a successful provider response.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActiveCheckpoint {
    pub generation: u64,
    pub value: Checkpoint,
    pub source_lineage: SourceLineage,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SourceLineage {
    pub digest: [u8; 32],
    pub item_count: usize,
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Checkpoint {
    pub facts: Vec<String>,
    pub decisions: Vec<String>,
    pub constraints: Vec<String>,
    pub open_tasks: Vec<String>,
    pub artifacts: Vec<Artifact>,
    pub recent_context: String,
    #[serde(default)]
    pub provider_native_output: Vec<serde_json::Value>,
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Artifact {
    pub name: String,
    pub reference: String,
    pub state: String,
}
