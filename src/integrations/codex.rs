//! The managed block is intentionally appended: it leaves every pre-existing TOML
//! byte (including comments and ordering) untouched, and gives uninstall a precise
//! ownership boundary without a lossy TOML reformatter.
use super::IntegrationPlan;
use std::{
    fs,
    path::{Path, PathBuf},
};

const BEGIN: &str = "# cash-burst managed begin";
const END: &str = "# cash-burst managed end";

#[derive(Debug, Clone)]
pub struct Receipt {
    pub config: PathBuf,
    pub backup: PathBuf,
    pub managed: String,
}

pub fn plan(base_url: &str) -> Result<IntegrationPlan, String> {
    loopback(base_url)?;
    Ok(IntegrationPlan {
        changed_paths: vec!["config.toml".into()],
        reversible: true,
    })
}

pub fn config_path(home: Option<&Path>) -> PathBuf {
    home.map(PathBuf::from)
        .or_else(|| std::env::var_os("CODEX_HOME").map(PathBuf::from))
        .or_else(|| std::env::var_os("HOME").map(|home| PathBuf::from(home).join(".codex")))
        .unwrap_or_else(|| std::env::temp_dir().join("codex"))
        .join("config.toml")
}

pub fn render_existing(existing: &str, base_url: &str) -> Result<String, String> {
    loopback(base_url)?;
    toml::from_str::<toml::Value>(existing).map_err(|_| "invalid existing Codex TOML")?;
    if existing.contains(BEGIN) {
        return Err(
            "Cash Burst Codex integration already managed; uninstall first or rerun install".into(),
        );
    }
    Ok(format!(
        "{}{}{}\n[model_providers.cash_burst]\nname = \"Cash Burst\"\nbase_url = \"{}\"\nwire_api = \"responses\"\nprompt_cache_key_identity = true\n{}\n",
        existing,
        if existing.is_empty() || existing.ends_with('\n') {
            ""
        } else {
            "\n"
        },
        BEGIN,
        base_url.replace('"', "\\\""),
        END
    ))
}

pub fn apply(path: &Path, base_url: &str) -> Result<Receipt, String> {
    let old = if path.exists() {
        fs::read_to_string(path).map_err(|_| "unable to read Codex config")?
    } else {
        String::new()
    };
    let new = render_existing(&old, base_url)?;
    let parent = path.parent().ok_or("Codex config has no parent")?;
    fs::create_dir_all(parent).map_err(|_| "unable to create Codex config directory")?;
    let backup = path.with_extension("cash-burst.backup");
    if path.exists() {
        fs::write(&backup, &old).map_err(|_| "unable to backup Codex config")?;
        secure(&backup)?;
    }
    atomic_write(path, new.as_bytes())?;
    let managed = new[new.find(BEGIN).ok_or("managed block missing")?..].to_owned();
    Ok(Receipt {
        config: path.into(),
        backup,
        managed,
    })
}

/// Refuse to delete a user-modified managed block.  This protects edits made after installation.
pub fn restore(receipt: &Receipt) -> Result<(), String> {
    let current = fs::read_to_string(&receipt.config).map_err(|_| "unable to read Codex config")?;
    if !current.ends_with(&receipt.managed) {
        return Err("Codex config changed after install; refusing to overwrite user edits".into());
    }
    let restored = &current[..current.len() - receipt.managed.len()];
    atomic_write(&receipt.config, restored.as_bytes())?;
    Ok(())
}
pub fn atomic_backup(path: &Path) -> Result<(), String> {
    if path.exists() {
        let backup = path.with_extension("cash-burst.backup");
        fs::copy(path, &backup).map_err(|_| "unable to backup Codex config")?;
        secure(&backup)?;
    }
    Ok(())
}

fn loopback(url: &str) -> Result<(), String> {
    if url.starts_with("http://127.") || url.starts_with("http://[::1]") {
        Ok(())
    } else {
        Err("Codex integration requires a loopback Cash Burst URL".into())
    }
}
fn atomic_write(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let temp = path.with_extension("cash-burst.tmp");
    fs::write(&temp, bytes).map_err(|_| "unable to write Codex config")?;
    secure(&temp)?;
    fs::rename(temp, path).map_err(|_| "unable to commit Codex config")?;
    Ok(())
}
fn secure(path: &Path) -> Result<(), String> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))
            .map_err(|_| "unable to secure Codex config")?;
    }
    Ok(())
}
