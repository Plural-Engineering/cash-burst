use serde::Deserialize;
use std::{net::SocketAddr, path::PathBuf};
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
            openai_ttl_explicit: false,
            anthropic_ttl_explicit: false,
        }
    }
}
impl Config {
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

fn default_state_dir() -> PathBuf {
    std::env::var_os("CASH_BURST_STATE_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            std::env::var_os("XDG_STATE_HOME")
                .map(PathBuf::from)
                .unwrap_or_else(std::env::temp_dir)
                .join("cash-burst")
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
}
