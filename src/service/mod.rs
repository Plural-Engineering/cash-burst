//! Explicit, per-user service installation.  Plans are data; effects go through
//! `CommandExecutor`, which lets tests exercise every failure boundary safely.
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
#[derive(Debug, Clone)]
pub struct InstallReceipt {
    pub binary: PathBuf,
    pub service: PathBuf,
    pub key: PathBuf,
    pub database: PathBuf,
}

pub fn current_plan(binary: &Path) -> Result<ServicePlan, String> {
    let b = binary.to_string_lossy();
    #[cfg(target_os = "macos")]
    {
        return macos::Macos::plan_install(&b);
    }
    #[cfg(target_os = "windows")]
    {
        return windows::Windows::plan_install(&b);
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        linux::Linux::plan_install(&b)
    }
}

/// Stage every replacement beside its target, then rename only after a complete plan exists.
pub fn install<E: CommandExecutor>(
    ctx: &InstallContext,
    executor: &E,
) -> Result<InstallReceipt, String> {
    if !ctx.source_binary.is_file() {
        return Err("packaged binary is unavailable".into());
    }
    let bin_dir = ctx.root.join("bin");
    let service_dir = ctx.root.join("service");
    executor.create_dir_all(&bin_dir)?;
    executor.create_dir_all(&service_dir)?;
    let binary = bin_dir.join(if cfg!(windows) {
        "cash-burst.exe"
    } else {
        "cash-burst"
    });
    let service = service_dir.join(current_plan(&binary)?.file_name);
    let key = ctx.root.join("install.key");
    let database = ctx.root.join("metrics.sqlite");
    let plan = current_plan(&binary)?;
    let staged_binary = binary.with_extension("new");
    let staged_service = service.with_extension("new");
    let old_binary = binary.with_extension("old");
    let old_service = service.with_extension("old");
    executor.copy(&ctx.source_binary, &staged_binary)?;
    executor.write(&staged_service, plan.contents.as_bytes())?;
    let had_binary = executor.exists(&binary);
    let had_service = executor.exists(&service);
    if had_binary {
        executor.copy(&binary, &old_binary)?;
    }
    if had_service {
        executor.copy(&service, &old_service)?;
    }
    if !executor.exists(&key) {
        let mut key_bytes = [0u8; 32];
        use std::io::Read;
        std::fs::File::open("/dev/urandom")
            .and_then(|mut f| f.read_exact(&mut key_bytes))
            .map_err(|_| "unable to generate installation key")?;
        let staged_key = key.with_extension("new");
        executor.write(&staged_key, &key_bytes)?;
        executor.restrict_to_user(&staged_key)?;
        if let Err(e) = executor.rename(&staged_key, &key) {
            let _ = executor.remove_file(&staged_binary);
            let _ = executor.remove_file(&staged_service);
            return Err(e);
        }
    }
    // Backups make an upgrade all-or-nothing even when the service restart fails.
    if let Err(e) = (|| {
        executor.rename(&staged_binary, &binary)?;
        executor.rename(&staged_service, &service)?;
        for command in &plan.commands {
            executor.run(command)?;
        }
        Ok(())
    })() {
        if had_binary {
            let _ = executor.rename(&old_binary, &binary);
        }
        if had_service {
            let _ = executor.rename(&old_service, &service);
        }
        let _ = executor.remove_file(&staged_binary);
        let _ = executor.remove_file(&staged_service);
        return Err(e);
    }
    let _ = executor.remove_file(&old_binary);
    let _ = executor.remove_file(&old_service);
    Ok(InstallReceipt {
        binary,
        service,
        key,
        database,
    })
}

pub fn uninstall<E: CommandExecutor>(
    receipt: &InstallReceipt,
    purge_data: bool,
    executor: &E,
) -> Result<(), String> {
    let _ = executor.run("cash-burst service stop");
    executor.remove_file(&receipt.service)?;
    executor.remove_file(&receipt.binary)?;
    executor.remove_file(&receipt.key)?;
    if purge_data {
        executor.remove_file(&receipt.database)?;
    }
    Ok(())
}
