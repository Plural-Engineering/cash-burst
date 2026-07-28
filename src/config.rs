use std::path::PathBuf;
#[derive(Clone, Debug)]
pub struct Config {
    pub listen: String,
    pub state_dir: PathBuf,
    pub request_limit: usize,
    pub openai_ttl_secs: u64,
    pub anthropic_ttl_secs: u64,
}
impl Default for Config {
    fn default() -> Self {
        Self {
            listen: "127.0.0.1:8787".into(),
            state_dir: std::env::temp_dir().join("cash-burst"),
            request_limit: 8 * 1024 * 1024,
            openai_ttl_secs: 1800,
            anthropic_ttl_secs: 300,
        }
    }
}
impl Config {
    pub fn validate(&self) -> Result<(), String> {
        if !(self.listen.starts_with("127.") || self.listen.starts_with("[::1]")) {
            return Err("listen address must be loopback".into());
        };
        if !self.state_dir.is_absolute() {
            return Err("state path must be absolute".into());
        };
        if self.request_limit == 0 {
            return Err("request limit must be positive".into());
        };
        if self.openai_ttl_secs <= 120 || self.anthropic_ttl_secs <= 30 {
            return Err("TTL must exceed safety margin".into());
        };
        Ok(())
    }
}
