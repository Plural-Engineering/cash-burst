use super::IntegrationPlan;
use std::path::Path;
pub fn plan(base_url: &str) -> Result<IntegrationPlan, String> {
    if !base_url.starts_with("http://127.") && !base_url.starts_with("http://[::1]") {
        return Err("Codex integration requires a loopback Cash Burst URL".into());
    }
    Ok(IntegrationPlan {
        changed_paths: vec!["config.toml".into()],
        reversible: true,
    })
}
pub fn render_existing(existing: &str, base_url: &str) -> Result<String, String> {
    toml::from_str::<toml::Value>(existing).map_err(|_| "invalid existing Codex TOML")?;
    Ok(format!(
        "{existing}\n[cash_burst]\nbase_url = \"{base_url}\"\nprompt_cache_key_identity = true\n"
    ))
}
pub fn atomic_backup(path: &Path) -> Result<(), String> {
    let backup = path.with_extension("cash-burst.backup");
    std::fs::copy(path, backup).map_err(|_| "unable to backup Codex config")?;
    Ok(())
}
