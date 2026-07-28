use super::IntegrationPlan;
pub fn plan(base_url: &str) -> Result<IntegrationPlan, String> {
    if !base_url.starts_with("http://127.") {
        return Err("Codex integration requires a loopback Cash Burst URL".into());
    };
    Ok(IntegrationPlan {
        changed_paths: vec!["config.toml".into()],
        reversible: true,
    })
}
