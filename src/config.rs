use crate::model::{ModelProfile, ProviderKind, UsagePricingSemantics};
use serde::Deserialize;
use std::{
    collections::BTreeMap,
    net::{IpAddr, SocketAddr},
    path::PathBuf,
};

/// Explicitly selects the compaction behaviour.  The default `None` policy is
/// metrics-only: foreground requests are still proxied and accounted for, but
/// the daemon does not synthesize paid provider traffic.  The other policies
/// remain available for controlled, explicit experiments.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum CompactionPolicy {
    #[default]
    None,
    KeepWarm,
    Always,
    Adaptive,
}

impl CompactionPolicy {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::None => "none",
            Self::KeepWarm => "keep_warm",
            Self::Always => "always",
            Self::Adaptive => "adaptive",
        }
    }

    fn parse(value: &str) -> Result<Self, String> {
        match value {
            "none" => Ok(Self::None),
            "keep_warm" => Ok(Self::KeepWarm),
            "always" => Ok(Self::Always),
            "adaptive" => Ok(Self::Adaptive),
            _ => Err(
                "CASH_BURST_COMPACTION_POLICY must be none, keep_warm, always, or adaptive".into(),
            ),
        }
    }
}
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ModelEconomics {
    pub provider: String,
    pub model: String,
    pub input_micro_usd_per_million_tokens: i64,
    pub output_micro_usd_per_million_tokens: i64,
    pub cache_read_micro_usd_per_million_tokens: i64,
    pub cache_write_micro_usd_per_million_tokens: i64,
    pub minimum_cacheable_tokens: i64,
    #[serde(default = "default_checkpoint_uncached_input_tokens")]
    pub estimated_checkpoint_uncached_input_tokens: i64,
    #[serde(default = "default_checkpoint_cache_write_tokens")]
    pub estimated_checkpoint_cache_write_tokens: i64,
    pub expected_output_tokens: i64,
    #[serde(default = "default_compacted_input_tokens")]
    pub estimated_compacted_input_tokens: i64,
    pub expected_resume_cache_reads: i64,
    pub required_savings_micro_usd: i64,
    pub safety_margin_micro_usd: i64,
}
impl ModelEconomics {
    fn kind(&self) -> Result<ProviderKind, String> {
        match self.provider.as_str() {
            "openai" => Ok(ProviderKind::OpenAiResponses),
            "anthropic" => Ok(ProviderKind::AnthropicMessages),
            _ => Err("model profile provider must be openai or anthropic".into()),
        }
    }
    fn validate(&self) -> Result<(), String> {
        if self.model.is_empty()
            || [
                self.input_micro_usd_per_million_tokens,
                self.output_micro_usd_per_million_tokens,
                self.cache_read_micro_usd_per_million_tokens,
                self.cache_write_micro_usd_per_million_tokens,
                self.minimum_cacheable_tokens,
                self.estimated_checkpoint_uncached_input_tokens,
                self.estimated_checkpoint_cache_write_tokens,
                self.expected_output_tokens,
                self.estimated_compacted_input_tokens,
                self.expected_resume_cache_reads,
                self.required_savings_micro_usd,
                self.safety_margin_micro_usd,
            ]
            .iter()
            .any(|x| *x < 0)
        {
            return Err("model economics fields must be non-negative and model non-empty".into());
        }
        if [
            self.minimum_cacheable_tokens,
            self.expected_output_tokens,
            self.estimated_compacted_input_tokens,
            self.expected_resume_cache_reads,
        ]
        .contains(&0)
        {
            return Err("model economics token and resume bounds must be positive".into());
        }
        self.kind()?;
        Ok(())
    }
    fn profile(&self, ttl_secs: u64) -> ModelProfile {
        ModelProfile {
            name: format!("{}:{}", self.provider, self.model),
            ttl_secs,
            minimum_cacheable_tokens: self.minimum_cacheable_tokens,
            pricing_semantics: match self.kind().expect("validated provider kind") {
                ProviderKind::OpenAiResponses | ProviderKind::OpenAiChat => {
                    UsagePricingSemantics::OpenAiInputIncludesCacheSubsets
                }
                ProviderKind::AnthropicMessages => UsagePricingSemantics::Disjoint,
            },
            pricing_known: true,
            input_micro_usd_per_million_tokens: self.input_micro_usd_per_million_tokens,
            output_micro_usd_per_million_tokens: self.output_micro_usd_per_million_tokens,
            cache_read_micro_usd_per_million_tokens: self.cache_read_micro_usd_per_million_tokens,
            cache_write_micro_usd_per_million_tokens: self.cache_write_micro_usd_per_million_tokens,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: self
                .estimated_checkpoint_uncached_input_tokens,
            estimated_checkpoint_cache_write_tokens: self.estimated_checkpoint_cache_write_tokens,
            expected_output_tokens: self.expected_output_tokens,
            estimated_compacted_input_tokens: self.estimated_compacted_input_tokens,
            expected_resume_cache_reads: self.expected_resume_cache_reads,
            required_savings_micro_usd: self.required_savings_micro_usd,
            safety_margin_micro_usd: self.safety_margin_micro_usd,
        }
    }
}

const fn default_checkpoint_uncached_input_tokens() -> i64 {
    256
}

const fn default_checkpoint_cache_write_tokens() -> i64 {
    256
}

const fn default_compacted_input_tokens() -> i64 {
    2048
}
const DEFAULT_CHECKPOINT_RETENTION_SECS: u64 = 7 * 24 * 60 * 60;
const MAX_CHECKPOINT_RETENTION_SECS: u64 = 30 * 24 * 60 * 60;
#[derive(Clone, Debug)]
pub struct Config {
    pub listen: String,
    pub state_dir: PathBuf,
    pub request_limit: usize,
    pub response_limit: usize,
    pub checkpoint_response_limit: usize,
    pub max_sessions: usize,
    pub max_session_bytes: usize,
    pub openai_ttl_secs: u64,
    pub anthropic_ttl_secs: u64,
    /// Validated summaries outlive the transient provider cache and remain
    /// local for a bounded recovery window.
    pub checkpoint_retention_secs: u64,
    pub openai_url: String,
    pub chatgpt_codex_url: String,
    pub anthropic_url: String,
    pub upstream_allow_hosts: Vec<String>,
    pub allow_private_upstreams: bool,
    pub safety_margin_openai_secs: u64,
    pub safety_margin_anthropic_secs: u64,
    pub recent_turns: usize,
    pub sse_partial_event_limit: usize,
    /// Total body-read bound for non-streaming provider operations (normal
    /// buffered calls, checkpoints, and keep-warm evaluation replays).
    pub upstream_request_timeout_secs: u64,
    /// Connection and response-header bound for every upstream operation.
    pub upstream_connect_timeout_secs: u64,
    /// Maximum quiet interval between upstream streaming body chunks.  This
    /// deliberately does not cap the total duration of a productive SSE run.
    pub upstream_stream_idle_timeout_secs: u64,
    pub compaction_policy: CompactionPolicy,
    pub model_economics: BTreeMap<(ProviderKind, String), ModelEconomics>,
    openai_ttl_explicit: bool,
    anthropic_ttl_explicit: bool,
}
impl Default for Config {
    fn default() -> Self {
        Self {
            listen: "127.0.0.1:8787".into(),
            state_dir: default_state_dir(),
            request_limit: 8 * 1024 * 1024,
            response_limit: 8 * 1024 * 1024,
            checkpoint_response_limit: 256 * 1024,
            max_sessions: 64,
            max_session_bytes: 8 * 1024 * 1024,
            openai_ttl_secs: 1800,
            anthropic_ttl_secs: 300,
            checkpoint_retention_secs: DEFAULT_CHECKPOINT_RETENTION_SECS,
            openai_url: "https://api.openai.com".into(),
            chatgpt_codex_url: "https://chatgpt.com/backend-api/codex".into(),
            anthropic_url: "https://api.anthropic.com".into(),
            upstream_allow_hosts: Vec::new(),
            allow_private_upstreams: false,
            safety_margin_openai_secs: 120,
            safety_margin_anthropic_secs: 30,
            recent_turns: 2,
            sse_partial_event_limit: 256 * 1024,
            upstream_request_timeout_secs: 120,
            upstream_connect_timeout_secs: 120,
            upstream_stream_idle_timeout_secs: 120,
            compaction_policy: CompactionPolicy::None,
            model_economics: BTreeMap::new(),
            openai_ttl_explicit: false,
            anthropic_ttl_explicit: false,
        }
    }
}
impl Config {
    pub fn fingerprint(&self) -> String {
        blake3::hash(
            format!(
                "{}|{}|{}|{}|{}|{:?}|{}|{}|{}|{}|{:?}",
                self.listen,
                self.state_dir.display(),
                self.openai_url,
                self.chatgpt_codex_url,
                self.anthropic_url,
                self.upstream_allow_hosts,
                self.allow_private_upstreams,
                self.max_sessions,
                self.max_session_bytes,
                self.checkpoint_retention_secs,
                self.compaction_policy,
            )
            .as_bytes(),
        )
        .to_hex()
        .to_string()
    }
    pub fn validate(&self) -> Result<(), String> {
        let address: SocketAddr = self
            .listen
            .parse()
            .map_err(|_| "listen must be a socket address")?;
        if !address.ip().is_loopback() {
            return Err("listen address must be loopback".into());
        };
        if !self.state_dir.is_absolute() {
            return Err("state path must be absolute".into());
        };
        if self.request_limit == 0
            || self.response_limit == 0
            || self.checkpoint_response_limit == 0
            || self.max_sessions == 0
            || self.max_session_bytes == 0
        {
            return Err("request, response, and session limits must be positive".into());
        };
        self.max_sessions
            .checked_mul(self.max_session_bytes)
            .ok_or("session memory bound overflows")?;
        if self.sse_partial_event_limit == 0
            || self.upstream_request_timeout_secs == 0
            || self.upstream_connect_timeout_secs == 0
            || self.upstream_stream_idle_timeout_secs == 0
        {
            return Err("SSE partial event and upstream timeout limits must be positive".into());
        }
        for value in self.model_economics.values() {
            value.validate()?;
        }
        if self.openai_ttl_secs <= self.safety_margin_openai_secs
            || self.anthropic_ttl_secs <= self.safety_margin_anthropic_secs
        {
            return Err("TTL must exceed safety margin".into());
        };
        if self.checkpoint_retention_secs <= self.openai_ttl_secs.max(self.anthropic_ttl_secs)
            || self.checkpoint_retention_secs > MAX_CHECKPOINT_RETENTION_SECS
        {
            return Err(
                "checkpoint retention must outlive provider TTLs and be at most 30 days".into(),
            );
        }
        for upstream in [
            &self.openai_url,
            &self.chatgpt_codex_url,
            &self.anthropic_url,
        ] {
            let url = url::Url::parse(upstream).map_err(|_| "upstream URL must be valid")?;
            if url.username() != "" || url.password().is_some() {
                return Err("upstream URL must not contain credentials".into());
            }
            if url.scheme() != "https" && !self.allow_private_upstreams {
                return Err("upstream URL must use HTTPS".into());
            }
            let host = url.host_str().ok_or("upstream URL requires a host")?;
            let official = matches!(host, "api.openai.com" | "api.anthropic.com" | "chatgpt.com");
            if !official
                && !self
                    .upstream_allow_hosts
                    .iter()
                    .any(|allowed| allowed == host)
            {
                return Err(
                    "upstream host is not an allowed provider or configured gateway".into(),
                );
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::{Ipv4Addr, Ipv6Addr};
    #[test]
    fn model_economics_is_strict_and_overrides_only_by_provider_model() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("cash-burst.toml");
        std::fs::write(
            &path,
            r#"
[[model_economics]]
provider = "openai"
model = "private-model"
input_micro_usd_per_million_tokens = 1000000
output_micro_usd_per_million_tokens = 2000000
cache_read_micro_usd_per_million_tokens = 100000
cache_write_micro_usd_per_million_tokens = 1250000
minimum_cacheable_tokens = 10
expected_output_tokens = 10
expected_resume_cache_reads = 2
required_savings_micro_usd = 1
safety_margin_micro_usd = 1
"#,
        )
        .unwrap();
        let c = Config::load(Some(&path)).unwrap();
        let profile = c
            .model_profile(ProviderKind::OpenAiResponses, "private-model", 12)
            .unwrap();
        assert_eq!(profile.ttl_secs, 12);
        assert_eq!(profile.estimated_checkpoint_uncached_input_tokens, 256);
        assert_eq!(profile.estimated_checkpoint_cache_write_tokens, 256);
        assert_eq!(profile.estimated_compacted_input_tokens, 2048);
        assert_eq!(
            profile.pricing_semantics,
            UsagePricingSemantics::OpenAiInputIncludesCacheSubsets
        );
        assert!(
            c.model_profile(ProviderKind::AnthropicMessages, "private-model", 12)
                .is_err()
        );
    }

    #[test]
    fn upstream_and_memory_limits_fail_closed() {
        let mut config = Config {
            openai_url: "http://127.0.0.1:8080".into(),
            upstream_allow_hosts: vec!["127.0.0.1".into()],
            ..Config::default()
        };
        assert!(config.validate().is_err());
        config.allow_private_upstreams = true;
        assert!(config.validate().is_ok());
        config.max_sessions = 0;
        assert!(config.validate().is_err());
        let mut retention = Config::default();
        retention.checkpoint_retention_secs = retention.openai_ttl_secs;
        assert!(retention.validate().is_err());
        retention.checkpoint_retention_secs = 31 * 24 * 60 * 60;
        assert!(retention.validate().is_err());

        for address in [
            IpAddr::V4(Ipv4Addr::LOCALHOST),
            IpAddr::V4(Ipv4Addr::new(169, 254, 1, 1)),
            IpAddr::V4(Ipv4Addr::new(10, 0, 0, 1)),
            IpAddr::V6(Ipv6Addr::LOCALHOST),
            IpAddr::V6("fc00::1".parse().unwrap()),
            IpAddr::V6("fe80::1".parse().unwrap()),
        ] {
            assert!(private_address(address));
        }
        assert!(!private_address(IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8))));
    }

    #[test]
    fn compaction_policy_names_are_explicit_and_closed() {
        assert_eq!(
            CompactionPolicy::parse("none").unwrap(),
            CompactionPolicy::None
        );
        assert_eq!(
            CompactionPolicy::parse("keep_warm").unwrap(),
            CompactionPolicy::KeepWarm
        );
        assert_eq!(
            CompactionPolicy::parse("always").unwrap(),
            CompactionPolicy::Always
        );
        assert_eq!(
            CompactionPolicy::parse("adaptive").unwrap(),
            CompactionPolicy::Adaptive
        );
        assert!(CompactionPolicy::parse("warm").is_err());
    }

    #[test]
    fn default_compaction_policy_is_metrics_only() {
        let config = Config::default();
        assert_eq!(config.compaction_policy, CompactionPolicy::None);
        assert_eq!(config.compaction_policy.as_str(), "none");
    }
}

fn default_state_dir() -> PathBuf {
    std::env::var_os("CASH_BURST_STATE_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            #[cfg(target_os = "macos")]
            {
                std::env::var_os("HOME")
                    .map(PathBuf::from)
                    .unwrap_or_else(|| PathBuf::from("/Users/Shared"))
                    .join("Library/Application Support/cash-burst")
            }
            #[cfg(target_os = "windows")]
            {
                std::env::var_os("LOCALAPPDATA")
                    .map(PathBuf::from)
                    .unwrap_or_else(|| PathBuf::from("C:\\ProgramData"))
                    .join("CashBurst")
            }
            #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
            {
                std::env::var_os("XDG_STATE_HOME")
                    .map(PathBuf::from)
                    .or_else(|| {
                        std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".local/state"))
                    })
                    .unwrap_or_else(|| PathBuf::from("/var/tmp"))
                    .join("cash-burst")
            }
        })
}

#[derive(Debug, Deserialize, Default)]
struct FileConfig {
    listen: Option<String>,
    state_dir: Option<PathBuf>,
    request_limit: Option<usize>,
    response_limit: Option<usize>,
    checkpoint_response_limit: Option<usize>,
    max_sessions: Option<usize>,
    max_session_bytes: Option<usize>,
    openai_ttl_secs: Option<u64>,
    anthropic_ttl_secs: Option<u64>,
    checkpoint_retention_secs: Option<u64>,
    openai_url: Option<String>,
    chatgpt_codex_url: Option<String>,
    anthropic_url: Option<String>,
    #[serde(default)]
    upstream_allow_hosts: Vec<String>,
    allow_private_upstreams: Option<bool>,
    safety_margin_openai_secs: Option<u64>,
    safety_margin_anthropic_secs: Option<u64>,
    recent_turns: Option<usize>,
    sse_partial_event_limit: Option<usize>,
    upstream_request_timeout_secs: Option<u64>,
    upstream_connect_timeout_secs: Option<u64>,
    upstream_stream_idle_timeout_secs: Option<u64>,
    #[serde(default, alias = "models")]
    model_economics: Vec<ModelEconomics>,
}
impl Config {
    pub fn load(path: Option<&std::path::Path>) -> Result<Self, String> {
        let mut c = Self::default();
        // A supervised isolated daemon can provide an explicit config file
        // without mutating the user's default home. The direct argument
        // remains authoritative for library callers; the environment path is
        // only consulted by the CLI's normal `Config::load(None)` route.
        let configured_path = path
            .map(PathBuf::from)
            .or_else(|| std::env::var_os("CASH_BURST_CONFIG_PATH").map(PathBuf::from));
        if let Some(path) = configured_path.filter(|p| p.exists()) {
            let raw = std::fs::read_to_string(path).map_err(|_| "unable to read config")?;
            let f: FileConfig = toml::from_str(&raw).map_err(|_| "invalid configuration TOML")?;
            if let Some(v) = f.listen {
                c.listen = v;
            }
            if let Some(v) = f.state_dir {
                c.state_dir = v;
            }
            if let Some(v) = f.request_limit {
                c.request_limit = v;
            }
            if let Some(v) = f.response_limit {
                c.response_limit = v;
            }
            if let Some(v) = f.checkpoint_response_limit {
                c.checkpoint_response_limit = v;
            }
            if let Some(v) = f.max_sessions {
                c.max_sessions = v;
            }
            if let Some(v) = f.max_session_bytes {
                c.max_session_bytes = v;
            }
            if let Some(v) = f.openai_ttl_secs {
                c.openai_ttl_secs = v;
                c.openai_ttl_explicit = true;
            }
            if let Some(v) = f.anthropic_ttl_secs {
                c.anthropic_ttl_secs = v;
                c.anthropic_ttl_explicit = true;
            }
            if let Some(v) = f.checkpoint_retention_secs {
                c.checkpoint_retention_secs = v;
            }
            if let Some(v) = f.openai_url {
                c.openai_url = v;
            }
            if let Some(v) = f.chatgpt_codex_url {
                c.chatgpt_codex_url = v;
            }
            if let Some(v) = f.anthropic_url {
                c.anthropic_url = v;
            }
            c.upstream_allow_hosts = f.upstream_allow_hosts;
            if let Some(v) = f.allow_private_upstreams {
                c.allow_private_upstreams = v;
            }
            if let Some(v) = f.safety_margin_openai_secs {
                c.safety_margin_openai_secs = v;
            }
            if let Some(v) = f.safety_margin_anthropic_secs {
                c.safety_margin_anthropic_secs = v;
            }
            if let Some(v) = f.recent_turns {
                c.recent_turns = v;
            }
            if let Some(v) = f.sse_partial_event_limit {
                c.sse_partial_event_limit = v;
            }
            if let Some(v) = f.upstream_request_timeout_secs {
                c.upstream_request_timeout_secs = v;
            }
            if let Some(v) = f.upstream_connect_timeout_secs {
                c.upstream_connect_timeout_secs = v;
            }
            if let Some(v) = f.upstream_stream_idle_timeout_secs {
                c.upstream_stream_idle_timeout_secs = v;
            }
            for model in f.model_economics {
                model.validate()?;
                let key = (model.kind()?, model.model.clone());
                if c.model_economics.insert(key, model).is_some() {
                    return Err("duplicate model economics profile".into());
                }
            }
        }
        if let Ok(v) = std::env::var("CASH_BURST_LISTEN") {
            c.listen = v;
        }
        if let Ok(value) = std::env::var("CASH_BURST_CHECKPOINT_RETENTION_SECS") {
            c.checkpoint_retention_secs = value
                .parse()
                .map_err(|_| "CASH_BURST_CHECKPOINT_RETENTION_SECS must be an unsigned integer")?;
        }
        for (name, target) in [
            ("CASH_BURST_OPENAI_TTL_SECS", &mut c.openai_ttl_secs),
            ("CASH_BURST_ANTHROPIC_TTL_SECS", &mut c.anthropic_ttl_secs),
            (
                "CASH_BURST_SAFETY_MARGIN_OPENAI_SECS",
                &mut c.safety_margin_openai_secs,
            ),
            (
                "CASH_BURST_SAFETY_MARGIN_ANTHROPIC_SECS",
                &mut c.safety_margin_anthropic_secs,
            ),
        ] {
            if let Ok(value) = std::env::var(name) {
                *target = value
                    .parse()
                    .map_err(|_| format!("{name} must be an unsigned integer"))?;
                if name == "CASH_BURST_OPENAI_TTL_SECS" {
                    c.openai_ttl_explicit = true;
                }
                if name == "CASH_BURST_ANTHROPIC_TTL_SECS" {
                    c.anthropic_ttl_explicit = true;
                }
            }
        }
        if let Ok(v) = std::env::var("CASH_BURST_OPENAI_URL") {
            c.openai_url = v;
        }
        if let Ok(v) = std::env::var("CASH_BURST_CHATGPT_CODEX_URL") {
            c.chatgpt_codex_url = v;
        }
        if let Ok(v) = std::env::var("CASH_BURST_ANTHROPIC_URL") {
            c.anthropic_url = v;
        }
        if let Ok(v) = std::env::var("CASH_BURST_UPSTREAM_ALLOW_HOSTS") {
            c.upstream_allow_hosts = v
                .split(',')
                .map(str::trim)
                .filter(|host| !host.is_empty())
                .map(str::to_owned)
                .collect();
        }
        if let Ok(v) = std::env::var("CASH_BURST_ALLOW_PRIVATE_UPSTREAMS") {
            c.allow_private_upstreams = matches!(v.as_str(), "1" | "true");
            if !c.allow_private_upstreams && !matches!(v.as_str(), "0" | "false") {
                return Err(
                    "CASH_BURST_ALLOW_PRIVATE_UPSTREAMS must be true, false, 1, or 0".into(),
                );
            }
        }
        if let Ok(v) = std::env::var("CASH_BURST_SSE_PARTIAL_EVENT_LIMIT") {
            c.sse_partial_event_limit = v
                .parse()
                .map_err(|_| "CASH_BURST_SSE_PARTIAL_EVENT_LIMIT must be an unsigned integer")?;
        }
        if let Ok(value) = std::env::var("CASH_BURST_COMPACTION_POLICY") {
            c.compaction_policy = CompactionPolicy::parse(&value)?;
        }
        for (name, target) in [
            ("CASH_BURST_REQUEST_LIMIT", &mut c.request_limit),
            ("CASH_BURST_RESPONSE_LIMIT", &mut c.response_limit),
            (
                "CASH_BURST_CHECKPOINT_RESPONSE_LIMIT",
                &mut c.checkpoint_response_limit,
            ),
            ("CASH_BURST_MAX_SESSIONS", &mut c.max_sessions),
            ("CASH_BURST_MAX_SESSION_BYTES", &mut c.max_session_bytes),
        ] {
            if let Ok(value) = std::env::var(name) {
                *target = value
                    .parse()
                    .map_err(|_| format!("{name} must be an unsigned integer"))?;
            }
        }
        if let Ok(value) = std::env::var("CASH_BURST_UPSTREAM_REQUEST_TIMEOUT_SECS") {
            c.upstream_request_timeout_secs = value.parse().map_err(
                |_| "CASH_BURST_UPSTREAM_REQUEST_TIMEOUT_SECS must be an unsigned integer",
            )?;
        }
        if let Ok(value) = std::env::var("CASH_BURST_UPSTREAM_CONNECT_TIMEOUT_SECS") {
            c.upstream_connect_timeout_secs = value.parse().map_err(
                |_| "CASH_BURST_UPSTREAM_CONNECT_TIMEOUT_SECS must be an unsigned integer",
            )?;
        }
        if let Ok(value) = std::env::var("CASH_BURST_UPSTREAM_STREAM_IDLE_TIMEOUT_SECS") {
            c.upstream_stream_idle_timeout_secs = value.parse().map_err(
                |_| "CASH_BURST_UPSTREAM_STREAM_IDLE_TIMEOUT_SECS must be an unsigned integer",
            )?;
        }
        c.validate()?;
        Ok(c)
    }

    pub fn ttl_is_explicit(&self, provider: crate::model::ProviderKind) -> bool {
        match provider {
            crate::model::ProviderKind::AnthropicMessages => self.anthropic_ttl_explicit,
            crate::model::ProviderKind::OpenAiResponses
            | crate::model::ProviderKind::OpenAiChat => self.openai_ttl_explicit,
        }
    }
    pub fn model_profile(
        &self,
        provider: ProviderKind,
        model: &str,
        ttl_secs: u64,
    ) -> Result<ModelProfile, String> {
        let key = (
            if matches!(provider, ProviderKind::OpenAiChat) {
                ProviderKind::OpenAiResponses
            } else {
                provider
            },
            model.to_owned(),
        );
        if let Some(profile) = self.model_economics.get(&key) {
            return Ok(profile.profile(ttl_secs));
        }
        crate::provider::model_profile(provider, model, Some(ttl_secs))
    }
}

pub(crate) fn private_address(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => {
            ip.is_private()
                || ip.is_loopback()
                || ip.is_link_local()
                || ip.is_multicast()
                || ip.is_unspecified()
                || ip.is_broadcast()
                || ip.is_documentation()
        }
        IpAddr::V6(ip) => {
            let segments = ip.segments();
            ip.is_loopback()
                || ip.is_unicast_link_local()
                || ip.is_multicast()
                || ip.is_unspecified()
                || ip.is_unique_local()
                || (segments[0] == 0x2001 && segments[1] == 0x0db8)
        }
    }
}
