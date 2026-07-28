//! Per-user service installation. All writes are staged beside their final
//! target and every command is represented here so tests can fail any boundary.
pub mod linux;
pub mod macos;
pub mod windows;

use std::{
    fs,
    path::{Path, PathBuf},
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ServicePlan {
    pub file_name: String,
    pub contents: String,
    pub commands: Vec<String>,
}
pub trait ServiceManager {
    fn plan_install(binary: &str) -> Result<ServicePlan, String>;
}
pub trait CommandExecutor {
    fn run(&self, command: &str) -> Result<(), String>;
    fn create_dir_all(&self, path: &Path) -> Result<(), String>;
    fn write(&self, path: &Path, bytes: &[u8]) -> Result<(), String>;
    fn copy(&self, from: &Path, to: &Path) -> Result<(), String>;
    fn rename(&self, from: &Path, to: &Path) -> Result<(), String>;
    fn remove_file(&self, path: &Path) -> Result<(), String>;
    fn restrict_to_user(&self, path: &Path) -> Result<(), String>;
    fn exists(&self, path: &Path) -> bool;
}
pub struct RealExecutor;
impl CommandExecutor for RealExecutor {
    fn run(&self, command: &str) -> Result<(), String> {
        let status = if cfg!(windows) {
            std::process::Command::new("cmd")
                .args(["/C", command])
                .status()
        } else {
            std::process::Command::new("sh")
                .args(["-c", command])
                .status()
        }
        .map_err(|_| "service command could not start")?;
        status
            .success()
            .then_some(())
            .ok_or_else(|| "service command failed".into())
    }
    fn create_dir_all(&self, path: &Path) -> Result<(), String> {
        fs::create_dir_all(path).map_err(|_| "unable to create install directory".into())
    }
    fn write(&self, path: &Path, bytes: &[u8]) -> Result<(), String> {
        fs::write(path, bytes).map_err(|_| "unable to write installation file".into())
    }
    fn copy(&self, from: &Path, to: &Path) -> Result<(), String> {
        fs::copy(from, to)
            .map(|_| ())
            .map_err(|_| "unable to stage binary".into())
    }
    fn rename(&self, from: &Path, to: &Path) -> Result<(), String> {
        fs::rename(from, to).map_err(|_| "unable to commit installation".into())
    }
    fn remove_file(&self, path: &Path) -> Result<(), String> {
        if path.exists() {
            fs::remove_file(path).map_err(|_| "unable to remove installation file".into())
        } else {
            Ok(())
        }
    }
    fn restrict_to_user(&self, path: &Path) -> Result<(), String> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(path, fs::Permissions::from_mode(0o600))
                .map_err(|_| "unable to secure installation key")?;
            if fs::metadata(path)
                .map_err(|_| "unable to verify installation key")?
                .permissions()
                .mode()
                & 0o077
                != 0
            {
                return Err("installation key permissions are not user-only".into());
            }
        }
        #[cfg(windows)]
        {
            self.run(&format!(
                "icacls \"{}\" /inheritance:r /grant:r \"%USERNAME%:F\"",
                path.display()
            ))?;
            self.run(&format!(
                "icacls \"{}\" | findstr /I /C:\"%USERNAME%\" >nul",
                path.display()
            ))?;
        }
        Ok(())
    }
    fn exists(&self, path: &Path) -> bool {
        path.exists()
    }
}
#[derive(Debug, Clone)]
pub struct InstallContext {
    pub root: PathBuf,
    pub source_binary: PathBuf,
}
#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct InstallReceipt {
    pub schema_version: u32,
    pub root: PathBuf,
    pub binary: PathBuf,
    pub service: PathBuf,
    pub key: PathBuf,
    pub database: PathBuf,
}

pub fn current_plan(binary: &Path) -> Result<ServicePlan, String> {
    let b = binary.to_string_lossy();
    #[cfg(target_os = "macos")]
    {
        macos::Macos::plan_install(&b)
    }
    #[cfg(target_os = "windows")]
    {
        windows::Windows::plan_install(&b)
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        linux::Linux::plan_install(&b)
    }
}
fn discovery_path(root: &Path, name: &str) -> PathBuf {
    #[cfg(target_os = "macos")]
    {
        std::env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| root.into())
            .join("Library/LaunchAgents")
            .join(name)
    }
    #[cfg(target_os = "windows")]
    {
        root.join(name)
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        std::env::var_os("XDG_CONFIG_HOME")
            .map(PathBuf::from)
            .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".config")))
            .unwrap_or_else(|| root.into())
            .join("systemd/user")
            .join(name)
    }
}
fn deactivate<E: CommandExecutor>(executor: &E) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        executor.run("launchctl bootout gui/$(id -u)/com.cash-burst.daemon")
    }
    #[cfg(target_os = "windows")]
    {
        // A missing task is the normal idempotent uninstall outcome; schtasks
        // reports it as an error, so only real executor failures are surfaced.
        let _ = executor.run("schtasks.exe /End /TN \"CashBurst\"");
        let _ = executor.run("schtasks.exe /Delete /TN \"CashBurst\" /F");
        Ok(())
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        executor
            .run("systemctl --user disable --now cash-burst.service")
            .and_then(|_| executor.run("systemctl --user daemon-reload"))
    }
}
fn activate<E: CommandExecutor>(
    plan: &ServicePlan,
    service: &Path,
    executor: &E,
) -> Result<(), String> {
    for cmd in &plan.commands {
        executor.run(&cmd.replace("__SERVICE_PATH__", &shell_quote(service)))?;
    }
    Ok(())
}
fn shell_quote(path: &Path) -> String {
    path.to_string_lossy().replace('\'', "'\\\"'\\\"'")
}

pub fn install<E: CommandExecutor>(
    ctx: &InstallContext,
    executor: &E,
) -> Result<InstallReceipt, String> {
    if !ctx.source_binary.is_file() {
        return Err("packaged binary is unavailable".into());
    }
    executor.create_dir_all(&ctx.root)?;
    let bin_dir = ctx.root.join("bin");
    executor.create_dir_all(&bin_dir)?;
    let binary = bin_dir.join(if cfg!(windows) {
        "cash-burst.exe"
    } else {
        "cash-burst"
    });
    let plan = current_plan(&binary)?;
    let service = discovery_path(&ctx.root, &plan.file_name);
    let service_parent = service.parent().ok_or("invalid service destination")?;
    executor.create_dir_all(service_parent)?;
    let key = ctx.root.join("install.key");
    let database = ctx.root.join("metrics.sqlite");
    let receipt = InstallReceipt {
        schema_version: 1,
        root: ctx.root.clone(),
        binary: binary.clone(),
        service: service.clone(),
        key: key.clone(),
        database,
    };
    let staged_binary = binary.with_extension("new");
    let staged_service = service.with_extension("new");
    let staged_key = key.with_extension("new");
    let old_binary = binary.with_extension("old");
    let old_service = service.with_extension("old");
    let had_binary = executor.exists(&binary);
    let had_service = executor.exists(&service);
    let had_key = executor.exists(&key);
    executor.copy(&ctx.source_binary, &staged_binary)?;
    if !plan.contents.is_empty() {
        executor.write(&staged_service, plan.contents.as_bytes())?;
    }
    if had_binary {
        executor.copy(&binary, &old_binary)?;
    }
    if had_service {
        executor.copy(&service, &old_service)?;
    }
    if !had_key {
        let mut bytes = [0u8; 32];
        getrandom::fill(&mut bytes).map_err(|_| "unable to generate installation key")?;
        executor.write(&staged_key, &bytes)?;
        executor.restrict_to_user(&staged_key)?;
    }
    let commit = (|| {
        if had_service {
            deactivate(executor)?;
        }
        executor.rename(&staged_binary, &binary)?;
        if !plan.contents.is_empty() {
            executor.rename(&staged_service, &service)?;
        }
        if !had_key {
            executor.rename(&staged_key, &key)?;
            executor.restrict_to_user(&key)?;
        }
        activate(&plan, &service, executor)
    })();
    if let Err(e) = commit {
        let _ = deactivate(executor);
        if had_binary {
            let _ = executor.rename(&old_binary, &binary);
        } else {
            let _ = executor.remove_file(&binary);
        }
        if had_service {
            let _ = executor.rename(&old_service, &service);
        } else {
            let _ = executor.remove_file(&service);
        }
        if !had_key {
            let _ = executor.remove_file(&key);
        }
        for p in [&staged_binary, &staged_service, &staged_key] {
            let _ = executor.remove_file(p);
        }
        return Err(e);
    }
    let _ = executor.remove_file(&old_binary);
    let _ = executor.remove_file(&old_service);
    Ok(receipt)
}
pub fn uninstall<E: CommandExecutor>(
    receipt: &InstallReceipt,
    purge_data: bool,
    executor: &E,
) -> Result<(), String> {
    validate_receipt(receipt)?;
    deactivate(executor)?;
    executor.remove_file(&receipt.service)?;
    executor.remove_file(&receipt.binary)?;
    executor.remove_file(&receipt.key)?;
    if purge_data {
        executor.remove_file(&receipt.database)?;
    }
    Ok(())
}
pub fn validate_receipt(r: &InstallReceipt) -> Result<(), String> {
    let root = crate::config::Config::default().state_dir;
    if r.schema_version != 1 || r.root != root || !r.root.is_absolute() {
        return Err("invalid installation receipt".into());
    }
    let expected_binary = root.join("bin").join(if cfg!(windows) {
        "cash-burst.exe"
    } else {
        "cash-burst"
    });
    let expected_key = root.join("install.key");
    let expected_database = root.join("metrics.sqlite");
    let expected_service = discovery_path(&root, &current_plan(&expected_binary)?.file_name);
    if r.binary != expected_binary
        || r.key != expected_key
        || r.database != expected_database
        || r.service != expected_service
    {
        return Err("installation receipt paths are not owned by Cash Burst".into());
    }
    for p in [&r.root, &r.binary, &r.service, &r.key, &r.database] {
        reject_symlink_ancestors(p)?;
    }
    Ok(())
}

fn reject_symlink_ancestors(path: &Path) -> Result<(), String> {
    let mut cursor = PathBuf::new();
    for component in path.components() {
        cursor.push(component.as_os_str());
        match fs::symlink_metadata(&cursor) {
            Ok(metadata) if metadata.file_type().is_symlink() => {
                return Err("installation receipt contains a symlink".into());
            }
            Ok(_) | Err(_) => {}
        }
    }
    Ok(())
}
