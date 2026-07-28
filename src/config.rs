use crate::model::{ModelProfile, ProviderKind};
use serde::Deserialize;
use std::{collections::BTreeMap, net::SocketAddr, path::PathBuf};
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
    pub expected_output_tokens: i64,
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
                self.expected_output_tokens,
                self.expected_resume_cache_reads,
                self.required_savings_micro_usd,
                self.safety_margin_micro_usd,
            ]
            .iter()
            .any(|x| *x < 0)
        {
            return Err("model economics fields must be non-negative and model non-empty".into());
        }
        if self.minimum_cacheable_tokens == 0
            || self.expected_output_tokens == 0
            || self.expected_resume_cache_reads == 0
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
            input_micro_usd_per_million_tokens: self.input_micro_usd_per_million_tokens,
            output_micro_usd_per_million_tokens: self.output_micro_usd_per_million_tokens,
            cache_read_micro_usd_per_million_tokens: self.cache_read_micro_usd_per_million_tokens,
            cache_write_micro_usd_per_million_tokens: self.cache_write_micro_usd_per_million_tokens,
            expected_output_tokens: self.expected_output_tokens,
            expected_resume_cache_reads: self.expected_resume_cache_reads,
            required_savings_micro_usd: self.required_savings_micro_usd,
            safety_margin_micro_usd: self.safety_margin_micro_usd,
        }
    }
}
#[derive(Clone, Debug)]
pub struct Config {
    pub listen: String,
    pub state_dir: PathBuf,
    pub request_limit: usize,
    pub openai_ttl_secs: u64,
    pub anthropic_ttl_secs: u64,
    pub openai_url: String,
    pub anthropic_url: String,
    pub safety_margin_openai_secs: u64,
    pub safety_margin_anthropic_secs: u64,
    pub recent_turns: usize,
    pub sse_partial_event_limit: usize,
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
            openai_ttl_secs: 1800,
            anthropic_ttl_secs: 300,
            openai_url: "https://api.openai.com".into(),
            anthropic_url: "https://api.anthropic.com".into(),
            safety_margin_openai_secs: 120,
            safety_margin_anthropic_secs: 30,
            recent_turns: 2,
            sse_partial_event_limit: 256 * 1024,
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
                "{}|{}|{}|{}",
                self.listen,
                self.state_dir.display(),
                self.openai_url,
                self.anthropic_url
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
        if self.request_limit == 0 {
            return Err("request limit must be positive".into());
        };
        if self.sse_partial_event_limit == 0 {
            return Err("SSE partial event limit must be positive".into());
        }
        for value in self.model_economics.values() {
            value.validate()?;
        }
        if self.openai_ttl_secs <= self.safety_margin_openai_secs
            || self.anthropic_ttl_secs <= self.safety_margin_anthropic_secs
        {
            return Err("TTL must exceed safety margin".into());
        };
        for upstream in [&self.openai_url, &self.anthropic_url] {
            let url = url::Url::parse(upstream).map_err(|_| "upstream URL must be valid")?;
            let loopback_fixture = url.scheme() == "http"
                && matches!(url.host_str(), Some("127.0.0.1" | "localhost" | "::1"));
            if url.scheme() != "https" && !loopback_fixture {
                return Err("upstream URL must use HTTPS except loopback fixtures".into());
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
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
        assert_eq!(
            c.model_profile(ProviderKind::OpenAiResponses, "private-model", 12)
                .unwrap()
                .ttl_secs,
            12
        );
        assert!(
            c.model_profile(ProviderKind::AnthropicMessages, "private-model", 12)
                .is_err()
        );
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
    openai_ttl_secs: Option<u64>,
    anthropic_ttl_secs: Option<u64>,
    openai_url: Option<String>,
    anthropic_url: Option<String>,
    safety_margin_openai_secs: Option<u64>,
    safety_margin_anthropic_secs: Option<u64>,
    recent_turns: Option<usize>,
    sse_partial_event_limit: Option<usize>,
    #[serde(default, alias = "models")]
    model_economics: Vec<ModelEconomics>,
}
impl Config {
    pub fn load(path: Option<&std::path::Path>) -> Result<Self, String> {
        let mut c = Self::default();
        if let Some(path) = path.filter(|p| p.exists()) {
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
            if let Some(v) = f.openai_ttl_secs {
                c.openai_ttl_secs = v;
                c.openai_ttl_explicit = true;
            }
            if let Some(v) = f.anthropic_ttl_secs {
                c.anthropic_ttl_secs = v;
                c.anthropic_ttl_explicit = true;
            }
            if let Some(v) = f.openai_url {
                c.openai_url = v;
            }
            if let Some(v) = f.anthropic_url {
                c.anthropic_url = v;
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
        if let Ok(v) = std::env::var("CASH_BURST_ANTHROPIC_URL") {
            c.anthropic_url = v;
        }
        if let Ok(v) = std::env::var("CASH_BURST_SSE_PARTIAL_EVENT_LIMIT") {
            c.sse_partial_event_limit = v
                .parse()
                .map_err(|_| "CASH_BURST_SSE_PARTIAL_EVENT_LIMIT must be an unsigned integer")?;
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
