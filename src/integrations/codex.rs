//! Minimal TOML edits through `toml_edit`: comments, ordering and all unrelated
//! fields stay intact. The receipt records only the exact fields we own.
use super::IntegrationPlan;
use std::{
    fs,
    fs::OpenOptions,
    io::Write,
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
    /// `false` is also the serde default for receipts written before Codex
    /// exposed this provider capability.  Those receipts are migrated in
    /// place after their five legacy owned fields have been verified exactly.
    #[serde(default)]
    pub owned_supports_websockets: bool,
}
/// A pure, inspectable Codex mutation.  The service transaction can persist
/// this record before it changes either the backup or the configuration.
#[derive(Debug, Clone)]
pub struct PreparedEdit {
    pub receipt: Receipt,
    pub old: String,
    pub new: String,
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
    // Ask Codex to use its existing login/API-key credential source.  Cash
    // Burst receives the resulting request headers but never reads or stores
    // credential values.
    provider["requires_openai_auth"] = value(true);
    // Cash Burst only implements the HTTP/SSE Responses transport.  Without
    // this explicit capability declaration, current Codex may select its
    // websocket transport for this provider.
    provider["supports_websockets"] = value(false);
    doc["model_providers"]["cash_burst"] = Item::Table(provider);
    let owned = doc["model_providers"]["cash_burst"].to_string();
    Ok((prior, owned))
}
pub fn apply(path: &Path, base_url: &str) -> Result<Receipt, String> {
    let prepared = prepare(path, base_url)?;
    let parent = path.parent().ok_or("Codex config has no parent")?;
    fs::create_dir_all(parent).map_err(|_| "unable to create Codex config directory")?;
    if path.exists() {
        atomic_write(&prepared.receipt.backup, prepared.old.as_bytes())?;
    }
    atomic_write(path, prepared.new.as_bytes())?;
    Ok(prepared.receipt)
}
pub fn prepare(path: &Path, base_url: &str) -> Result<PreparedEdit, String> {
    reject_symlink_ancestors(path)?;
    let old = if path.exists() {
        fs::read_to_string(path).map_err(|_| "unable to read Codex config")?
    } else {
        String::new()
    };
    let mut doc = parse(&old)?;
    let (prior, owned_provider) = edit(&mut doc, base_url)?;
    let backup = path.with_extension(format!("cash-burst.{}.backup", transaction_id()));
    Ok(PreparedEdit {
        receipt: Receipt {
            config: path.into(),
            backup,
            prior_model_provider: prior,
            owned_model_provider: "cash_burst".into(),
            owned_provider,
            owned_base_url: base_url.into(),
            owned_supports_websockets: false,
        },
        old,
        new: doc.to_string(),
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
    if provider.is_none_or(|p| !owned_provider_matches_or_legacy(p, receipt)) {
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
    atomic_write(&receipt.config, doc.to_string().as_bytes())?;
    if receipt.backup.exists() {
        fs::remove_file(&receipt.backup).map_err(|_| "unable to clear Codex backup")?;
        sync_parent(&receipt.backup)?;
    }
    Ok(())
}

pub fn validate_receipt(receipt: &Receipt) -> Result<(), String> {
    validate_receipt_paths(receipt)?;
    migrate_legacy_provider(receipt)?;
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

/// Validate only receipt-owned locations; safe before recovery mutates either.
pub fn validate_receipt_paths(receipt: &Receipt) -> Result<(), String> {
    if receipt.config != config_path(None)
        || receipt.owned_model_provider != "cash_burst"
        || receipt.owned_supports_websockets
    {
        return Err("invalid Codex integration receipt".into());
    }
    reject_symlink_ancestors(&receipt.config)?;
    if receipt.backup.parent() != receipt.config.parent()
        || !receipt
            .backup
            .file_name()
            .is_some_and(|n| n.to_string_lossy().starts_with("config.cash-burst."))
        || !receipt
            .backup
            .file_name()
            .is_some_and(|n| n.to_string_lossy().ends_with(".backup"))
    {
        return Err("invalid Codex integration backup path".into());
    }
    Ok(())
}

fn owned_provider_matches_or_legacy(provider: &Item, receipt: &Receipt) -> bool {
    !receipt.owned_supports_websockets
        && (owned_provider_matches(provider, receipt)
            || legacy_owned_provider_matches(provider, receipt))
}

/// A legacy receipt predates the explicitly owned `supports_websockets`
/// field.  Migrate only an exact old owned table; a changed or extended table
/// remains a user-drift conflict and is never overwritten.
fn migrate_legacy_provider(receipt: &Receipt) -> Result<(), String> {
    let current = fs::read_to_string(&receipt.config).map_err(|_| "unable to read Codex config")?;
    let mut doc = parse(&current)?;
    if doc.get("model_provider").and_then(Item::as_str) != Some("cash_burst") {
        return Err("Codex model_provider changed after install".into());
    }
    let provider = doc
        .get("model_providers")
        .and_then(Item::as_table)
        .and_then(|t| t.get("cash_burst"));
    let Some(provider) = provider else {
        return Err("Cash Burst provider changed after install".into());
    };
    if owned_provider_matches(provider, receipt) {
        return Ok(());
    }
    if !legacy_owned_provider_matches(provider, receipt) {
        return Err("Cash Burst provider changed after install".into());
    }
    doc["model_providers"]["cash_burst"]
        .as_table_like_mut()
        .ok_or("invalid Cash Burst provider")?
        .remove("prompt_cache_key_identity");
    doc["model_providers"]["cash_burst"]["supports_websockets"] = value(false);
    atomic_write(&receipt.config, doc.to_string().as_bytes())
}

fn owned_provider_matches(provider: &Item, receipt: &Receipt) -> bool {
    let Some(table) = provider.as_table_like() else {
        return false;
    };
    table.get("name").and_then(Item::as_str) == Some("Cash Burst")
        && table.get("base_url").and_then(Item::as_str) == Some(receipt.owned_base_url.as_str())
        && table.get("wire_api").and_then(Item::as_str) == Some("responses")
        && table.get("requires_openai_auth").and_then(Item::as_bool) == Some(true)
        && !receipt.owned_supports_websockets
        && table.get("supports_websockets").and_then(Item::as_bool) == Some(false)
        && table.len() == 5
}

fn legacy_owned_provider_matches(provider: &Item, receipt: &Receipt) -> bool {
    let Some(table) = provider.as_table_like() else {
        return false;
    };
    table.get("name").and_then(Item::as_str) == Some("Cash Burst")
        && table.get("base_url").and_then(Item::as_str) == Some(receipt.owned_base_url.as_str())
        && table.get("wire_api").and_then(Item::as_str) == Some("responses")
        && table.get("requires_openai_auth").and_then(Item::as_bool) == Some(true)
        && table
            .get("prompt_cache_key_identity")
            .and_then(Item::as_bool)
            == Some(true)
        && table.get("supports_websockets").is_none()
        && table.len() == 5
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
    let temp = path.with_extension(format!("cash-burst.{}.tmp", transaction_id()));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temp)
        .map_err(|_| "unable to create Codex config")?;
    file.write_all(bytes)
        .and_then(|_| file.sync_all())
        .map_err(|_| "unable to write Codex config")?;
    secure(&temp)?;
    fs::rename(temp, path).map_err(|_| "unable to commit Codex config")?;
    sync_parent(path)
}
fn transaction_id() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    format!(
        "{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    )
}
#[cfg(not(windows))]
fn sync_parent(path: &Path) -> Result<(), String> {
    fs::File::open(path.parent().ok_or("Codex config has no parent")?)
        .and_then(|f| f.sync_all())
        .map_err(|_| "unable to sync Codex config directory".to_owned())
}

#[cfg(windows)]
fn sync_parent(_path: &Path) -> Result<(), String> {
    // Windows does not support opening a directory for fsync.  The file
    // itself is synced before rename; there is no directory durability call
    // available to add here without weakening the atomic file update.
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
fn secure(_path: &Path) -> Result<(), String> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(_path, fs::Permissions::from_mode(0o600))
            .map_err(|_| "unable to secure Codex config")?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const BASE_URL: &str = "http://127.0.0.1:8787/v1";

    #[test]
    fn rendered_provider_explicitly_disables_websockets() {
        let rendered = render_existing("# preserve me\nmodel = \"x\"\n", BASE_URL).unwrap();
        assert!(rendered.contains("supports_websockets = false"));
        assert!(rendered.starts_with("# preserve me\nmodel = \"x\"\n"));
    }

    #[test]
    fn receipt_owns_the_websocket_capability() {
        let dir = tempfile::tempdir().unwrap();
        let prepared = prepare(&dir.path().join("config.toml"), BASE_URL).unwrap();
        assert!(!prepared.receipt.owned_supports_websockets);
        assert!(
            prepared
                .receipt
                .owned_provider
                .contains("supports_websockets = false")
        );
    }

    #[test]
    fn legacy_owned_table_migrates_in_place_and_is_idempotent() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        let prepared = prepare(&path, BASE_URL).unwrap();
        let legacy = prepared.new.replace(
            "supports_websockets = false\n",
            "prompt_cache_key_identity = true\n",
        );
        fs::write(&path, format!("# user comment\n{legacy}")).unwrap();

        migrate_legacy_provider(&prepared.receipt).unwrap();
        let migrated = fs::read_to_string(&path).unwrap();
        assert!(migrated.contains("# user comment"));
        assert!(migrated.contains("supports_websockets = false"));
        assert!(!migrated.contains("prompt_cache_key_identity"));
        migrate_legacy_provider(&prepared.receipt).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), migrated);
        restore(&prepared.receipt).unwrap();
        assert!(
            !fs::read_to_string(&path)
                .unwrap()
                .contains("supports_websockets")
        );
    }

    #[test]
    fn legacy_migration_fails_closed_on_user_provider_drift() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        let prepared = prepare(&path, BASE_URL).unwrap();
        let legacy = prepared
            .new
            .replace(
                "supports_websockets = false\n",
                "prompt_cache_key_identity = true\n",
            )
            .replace(
                "requires_openai_auth = true",
                "requires_openai_auth = false",
            );
        fs::write(&path, legacy.clone()).unwrap();

        assert!(migrate_legacy_provider(&prepared.receipt).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), legacy);
    }

    #[test]
    fn restore_fails_closed_when_websocket_capability_drifts() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        let receipt = apply(&path, BASE_URL).unwrap();
        let changed = fs::read_to_string(&path)
            .unwrap()
            .replace("supports_websockets = false", "supports_websockets = true");
        fs::write(&path, changed).unwrap();

        assert!(restore(&receipt).is_err());
    }
}
