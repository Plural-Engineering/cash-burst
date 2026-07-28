//! Minimal TOML edits through `toml_edit`: comments, ordering and all unrelated
//! fields stay intact. The receipt records only the exact fields we own.
use super::IntegrationPlan;
use std::{
    fs,
    path::{Path, PathBuf},
};
use toml_edit::{DocumentMut, Item, Table, value};

#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct Receipt {
    pub config: PathBuf,
    pub backup: PathBuf,
    pub prior_model_provider: Option<String>,
    pub owned_model_provider: String,
    pub owned_provider: String,
    pub owned_base_url: String,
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
        .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".codex")))
        .unwrap_or_else(|| PathBuf::from(".codex"))
        .join("config.toml")
}
fn parse(existing: &str) -> Result<DocumentMut, String> {
    existing
        .parse::<DocumentMut>()
        .map_err(|_| "invalid existing Codex TOML".into())
}
pub fn render_existing(existing: &str, base_url: &str) -> Result<String, String> {
    let mut doc = parse(existing)?;
    edit(&mut doc, base_url)?;
    Ok(doc.to_string())
}
fn edit(doc: &mut DocumentMut, base_url: &str) -> Result<(Option<String>, String), String> {
    loopback(base_url)?;
    let prior = doc
        .get("model_provider")
        .and_then(Item::as_str)
        .map(str::to_owned);
    let existed = doc
        .get("model_providers")
        .and_then(Item::as_table)
        .is_some_and(|t| t.contains_key("cash_burst"));
    if existed {
        return Err("Cash Burst model provider already exists; refusing to overwrite it".into());
    }
    doc["model_provider"] = value("cash_burst");
    if doc.get("model_providers").is_none() {
        doc["model_providers"] = Item::Table(Table::new());
    } else if !doc["model_providers"].is_table() {
        return Err("model_providers must be a TOML table".into());
    }
    let mut provider = Table::new();
    provider["name"] = value("Cash Burst");
    provider["base_url"] = value(base_url);
    provider["wire_api"] = value("responses");
    provider["prompt_cache_key_identity"] = value(true);
    doc["model_providers"]["cash_burst"] = Item::Table(provider);
    let owned = doc["model_providers"]["cash_burst"].to_string();
    Ok((prior, owned))
}
pub fn apply(path: &Path, base_url: &str) -> Result<Receipt, String> {
    reject_symlink_ancestors(path)?;
    let old = if path.exists() {
        fs::read_to_string(path).map_err(|_| "unable to read Codex config")?
    } else {
        String::new()
    };
    let mut doc = parse(&old)?;
    let (prior, owned_provider) = edit(&mut doc, base_url)?;
    let parent = path.parent().ok_or("Codex config has no parent")?;
    fs::create_dir_all(parent).map_err(|_| "unable to create Codex config directory")?;
    let backup = path.with_extension("cash-burst.backup");
    if path.exists() {
        atomic_write(&backup, old.as_bytes())?;
    }
    atomic_write(path, doc.to_string().as_bytes())?;
    Ok(Receipt {
        config: path.into(),
        backup,
        prior_model_provider: prior,
        owned_model_provider: "cash_burst".into(),
        owned_provider,
        owned_base_url: base_url.into(),
    })
}
pub fn restore(receipt: &Receipt) -> Result<(), String> {
    reject_symlink_ancestors(&receipt.config)?;
    let current = fs::read_to_string(&receipt.config).map_err(|_| "unable to read Codex config")?;
    let mut doc = parse(&current)?;
    if doc.get("model_provider").and_then(Item::as_str)
        != Some(receipt.owned_model_provider.as_str())
    {
        return Err(
            "Codex model_provider changed after install; refusing to overwrite user edits".into(),
        );
    }
    let provider = doc
        .get("model_providers")
        .and_then(Item::as_table)
        .and_then(|t| t.get("cash_burst"));
    if provider.is_none_or(|p| !owned_provider_matches(p, receipt)) {
        return Err(
            "Cash Burst provider changed after install; refusing to overwrite user edits".into(),
        );
    }
    doc["model_providers"]
        .as_table_like_mut()
        .ok_or("invalid model_providers")?
        .remove("cash_burst");
    match &receipt.prior_model_provider {
        Some(v) => doc["model_provider"] = value(v.clone()),
        None => {
            doc.remove("model_provider");
        }
    }
    atomic_write(&receipt.config, doc.to_string().as_bytes())
}

pub fn validate_receipt(receipt: &Receipt) -> Result<(), String> {
    if receipt.config != config_path(None) || receipt.owned_model_provider != "cash_burst" {
        return Err("invalid Codex integration receipt".into());
    }
    reject_symlink_ancestors(&receipt.config)?;
    if receipt.backup != receipt.config.with_extension("cash-burst.backup") {
        return Err("invalid Codex integration backup path".into());
    }
    let current = fs::read_to_string(&receipt.config).map_err(|_| "unable to read Codex config")?;
    let doc = parse(&current)?;
    if doc.get("model_provider").and_then(Item::as_str) != Some("cash_burst") {
        return Err("Codex model_provider changed after install".into());
    }
    let provider = doc
        .get("model_providers")
        .and_then(Item::as_table)
        .and_then(|t| t.get("cash_burst"));
    if provider.is_none_or(|p| !owned_provider_matches(p, receipt)) {
        return Err("Cash Burst provider changed after install".into());
    }
    Ok(())
}

fn owned_provider_matches(provider: &Item, receipt: &Receipt) -> bool {
    let Some(table) = provider.as_table_like() else {
        return false;
    };
    table.get("name").and_then(Item::as_str) == Some("Cash Burst")
        && table.get("base_url").and_then(Item::as_str) == Some(receipt.owned_base_url.as_str())
        && table.get("wire_api").and_then(Item::as_str) == Some("responses")
        && table
            .get("prompt_cache_key_identity")
            .and_then(Item::as_bool)
            == Some(true)
        && table.len() == 4
}
fn loopback(url: &str) -> Result<(), String> {
    if url.starts_with("http://127.") || url.starts_with("http://[::1]") {
        Ok(())
    } else {
        Err("Codex integration requires a loopback Cash Burst URL".into())
    }
}
fn atomic_write(path: &Path, bytes: &[u8]) -> Result<(), String> {
    reject_symlink_ancestors(path)?;
    let temp = path.with_extension("cash-burst.tmp");
    fs::write(&temp, bytes).map_err(|_| "unable to write Codex config")?;
    secure(&temp)?;
    fs::rename(temp, path).map_err(|_| "unable to commit Codex config")?;
    Ok(())
}

fn reject_symlink_ancestors(path: &Path) -> Result<(), String> {
    let parent = path.parent().ok_or("Codex config has no parent")?;
    let mut cursor = PathBuf::new();
    for component in parent.components() {
        cursor.push(component.as_os_str());
        match fs::symlink_metadata(&cursor) {
            // macOS exposes /tmp and /var as OS-owned compatibility links;
            // they are not part of the caller-controlled config path.
            Ok(metadata)
                if metadata.file_type().is_symlink()
                    && cursor != Path::new("/tmp")
                    && cursor != Path::new("/var") =>
            {
                return Err("Codex config contains a symlink ancestor".into());
            }
            Ok(_) | Err(_) => {}
        }
    }
    if fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink()) {
        return Err("Codex config is a symlink".into());
    }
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
