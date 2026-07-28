//! Per-user service installation. All writes are staged beside their final
//! target and every command is represented here so tests can fail any boundary.
pub mod linux;
pub mod macos;
pub mod windows;

use fs2::FileExt;
use std::{
    fs::{self, File, OpenOptions},
    io::Write,
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
};

/// The platform registration is deliberately inspected separately from the
/// on-disk receipt: a valid file alone must never be treated as a running
/// Cash Burst daemon.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Inspection {
    NotFound,
    NotRunning,
    Valid,
    Invalid(String),
}

impl Inspection {
    pub fn is_valid(&self) -> bool {
        matches!(self, Self::Valid)
    }
}

/// Parse the stable `systemctl show` fields used by the Linux inspector.  It
/// is public so every host can exercise the parser without a user service.
pub fn inspect_systemd_show(output: &str, binary: &Path) -> Inspection {
    let fields: std::collections::BTreeMap<_, _> = output
        .lines()
        .filter_map(|line| line.split_once('='))
        .collect();
    match fields.get("LoadState").copied() {
        Some("not-found") | None => return Inspection::NotFound,
        Some("loaded") => {}
        Some(value) => return Inspection::Invalid(format!("systemd load state: {value}")),
    }
    let exec = fields.get("ExecStart").copied().unwrap_or_default();
    if !exec.contains(&binary.display().to_string()) || !exec.contains("daemon") {
        return Inspection::Invalid("systemd unit points at a foreign executable".into());
    }
    match fields.get("ActiveState").copied() {
        Some("active") => Inspection::Valid,
        Some("inactive") | Some("failed") => Inspection::NotRunning,
        Some(value) => Inspection::Invalid(format!("systemd active state: {value}")),
        None => Inspection::Invalid("systemd omitted active state".into()),
    }
}

/// Parse `launchctl print` output conservatively.  A different program or a
/// non-GUI domain is an invalid registration, not an absent daemon.
pub fn inspect_launchctl_print(output: &str, binary: &Path) -> Inspection {
    if output.contains("Could not find service") {
        return Inspection::NotFound;
    }
    if !output.contains("com.cash-burst.daemon") || !output.contains("gui/") {
        return Inspection::Invalid("launchd registration is not in the GUI domain".into());
    }
    if !output.contains(&binary.display().to_string()) || !output.contains("daemon") {
        return Inspection::Invalid("launchd service points at a foreign executable".into());
    }
    if output.contains("state = running") || output.contains("pid =") {
        Inspection::Valid
    } else {
        Inspection::NotRunning
    }
}

/// Parse the XML returned by `schtasks /Query /XML`; no substring-only
/// acceptance is allowed because a task named CashBurst may be user-owned.
pub fn inspect_task_xml(xml: &str, binary: &Path, running: bool) -> Inspection {
    if xml.trim().is_empty() {
        return Inspection::NotFound;
    }
    let command = xml
        .split_once("<Command>")
        .and_then(|(_, x)| x.split_once("</Command>"))
        .map(|(x, _)| x);
    let arguments = xml
        .split_once("<Arguments>")
        .and_then(|(_, x)| x.split_once("</Arguments>"))
        .map(|(x, _)| x);
    match (command, arguments) {
        (Some(command), Some(arguments))
            if command == binary.display().to_string() && arguments.trim() == "daemon" =>
        {
            if running {
                Inspection::Valid
            } else {
                Inspection::NotRunning
            }
        }
        _ => Inspection::Invalid("Task Scheduler task points at a foreign executable".into()),
    }
}

/// Inspect only the current host. Command failures are intentionally distinct
/// from an unregistered service: they are permission/syntax failures.
pub fn inspect_current(binary: &Path) -> Inspection {
    #[cfg(target_os = "macos")]
    {
        let uid = match std::process::Command::new("id").arg("-u").output() {
            Ok(x) if x.status.success() => String::from_utf8_lossy(&x.stdout).trim().to_owned(),
            Ok(_) => return Inspection::Invalid("unable to determine GUI user domain".into()),
            Err(e) => {
                return Inspection::Invalid(format!("unable to determine GUI user domain: {e}"));
            }
        };
        let domain = format!("gui/{uid}/com.cash-burst.daemon");
        match std::process::Command::new("launchctl")
            .args(["print", &domain])
            .output()
        {
            Ok(x) => inspect_launchctl_print(&String::from_utf8_lossy(&x.stdout), binary),
            Err(e) => Inspection::Invalid(format!("launchctl inspection failed: {e}")),
        }
    }
    #[cfg(target_os = "windows")]
    {
        let xml = std::process::Command::new("schtasks.exe")
            .args(["/Query", "/TN", "CashBurst", "/XML"])
            .output();
        match xml {
            Ok(x) if !x.status.success() => Inspection::NotFound,
            Ok(x) => inspect_task_xml(&String::from_utf8_lossy(&x.stdout), binary, false),
            Err(e) => Inspection::Invalid(format!("Task Scheduler inspection failed: {e}")),
        }
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        let output = std::process::Command::new("systemctl")
            .args([
                "--user",
                "show",
                "cash-burst.service",
                "--property=LoadState",
                "--property=ActiveState",
                "--property=ExecStart",
            ])
            .output();
        match output {
            Ok(x) => inspect_systemd_show(&String::from_utf8_lossy(&x.stdout), binary),
            Err(e) => Inspection::Invalid(format!("systemd inspection failed: {e}")),
        }
    }
}

static TRANSACTION_ID: AtomicU64 = AtomicU64::new(0);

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
    /// Commit a journal or receipt.  Unlike `write`, this intentionally
    /// replaces the previous durable record.
    fn write_replace(&self, path: &Path, bytes: &[u8]) -> Result<(), String>;
    fn sync_dir(&self, path: &Path) -> Result<(), String>;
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
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path)
            .map_err(|_| "unable to create installation file")?;
        file.write_all(bytes)
            .and_then(|_| file.sync_all())
            .map_err(|_| "unable to write installation file")?;
        sync_parent(path)
    }
    fn copy(&self, from: &Path, to: &Path) -> Result<(), String> {
        let mut input = File::open(from).map_err(|_| "unable to stage binary")?;
        let mut output = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(to)
            .map_err(|_| "unable to stage binary")?;
        std::io::copy(&mut input, &mut output)
            .and_then(|_| output.sync_all())
            .map_err(|_| "unable to stage binary")?;
        sync_parent(to)
    }
    fn rename(&self, from: &Path, to: &Path) -> Result<(), String> {
        fs::rename(from, to).map_err(|_| "unable to commit installation")?;
        sync_parent(to)
    }
    fn remove_file(&self, path: &Path) -> Result<(), String> {
        if path.exists() {
            fs::remove_file(path).map_err(|_| "unable to remove installation file")?;
            sync_parent(path)
        } else {
            Ok(())
        }
    }
    fn write_replace(&self, path: &Path, bytes: &[u8]) -> Result<(), String> {
        let temporary = path.with_extension(format!("{}.new", unique_id()));
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temporary)
            .map_err(|_| "unable to create transaction record")?;
        file.write_all(bytes)
            .and_then(|_| file.sync_all())
            .map_err(|_| "unable to write transaction record")?;
        fs::rename(&temporary, path).map_err(|_| "unable to commit transaction record")?;
        sync_parent(path)
    }
    fn sync_dir(&self, path: &Path) -> Result<(), String> {
        sync_parent(path)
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

#[derive(serde::Serialize, serde::Deserialize)]
struct Journal {
    schema_version: u32,
    binary: PathBuf,
    service: PathBuf,
    key: PathBuf,
    old_binary: PathBuf,
    old_service: PathBuf,
    staged_binary: PathBuf,
    staged_service: PathBuf,
    staged_key: PathBuf,
    had_binary: bool,
    had_service: bool,
    had_key: bool,
    service_was_active: bool,
    phase: String,
}

fn sync_parent(path: &Path) -> Result<(), String> {
    File::open(path.parent().ok_or("installation path has no parent")?)
        .and_then(|f| f.sync_all())
        .map_err(|_| "unable to sync installation directory".into())
}

fn durable_journal<E: CommandExecutor>(
    path: &Path,
    journal: &Journal,
    executor: &E,
) -> Result<(), String> {
    let bytes = serde_json::to_vec(journal).map_err(|_| "unable to encode installation journal")?;
    executor.write_replace(path, &bytes)
}

fn unique_id() -> String {
    format!(
        "{}-{}",
        std::process::id(),
        TRANSACTION_ID.fetch_add(1, Ordering::Relaxed)
    )
}

fn acquire_lock(root: &Path) -> Result<File, String> {
    fs::create_dir_all(root).map_err(|_| "unable to create install directory")?;
    let canonical = root
        .canonicalize()
        .map_err(|_| "unable to canonicalize install root")?;
    let lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(canonical.join(".install.lock"))
        .map_err(|_| "unable to open installation lock")?;
    lock.lock_exclusive()
        .map_err(|_| "another Cash Burst installation is in progress")?;
    Ok(lock)
}

fn recover<E: CommandExecutor>(root: &Path, executor: &E) -> Result<(), String> {
    let path = root.join(".install-journal.json");
    let Ok(bytes) = fs::read(&path) else {
        return Ok(());
    };
    let journal: Journal =
        serde_json::from_slice(&bytes).map_err(|_| "invalid installation journal")?;
    // Receipt is the outer commit point. Any journal left here is rolled back;
    // its old copies are exclusively Cash Burst-owned transaction artifacts.
    let restore = |old: &Path, target: &Path, existed: bool| -> Result<(), String> {
        if existed && executor.exists(old) {
            executor.rename(old, target)
        } else if !existed {
            executor.remove_file(target)
        } else {
            Err("installation recovery is missing prior owned artifact".into())
        }
    };
    let _ = deactivate(executor);
    restore(&journal.old_binary, &journal.binary, journal.had_binary)?;
    restore(&journal.old_service, &journal.service, journal.had_service)?;
    if !journal.had_key {
        executor.remove_file(&journal.key)?;
    }
    for artifact in [
        &journal.staged_binary,
        &journal.staged_service,
        &journal.staged_key,
    ] {
        executor.remove_file(artifact)?;
    }
    if journal.had_service && journal.service_was_active {
        activate(&current_plan(&journal.binary)?, &journal.service, executor)?;
    }
    executor.remove_file(&path)?;
    Ok(())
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
    let _lock = acquire_lock(&ctx.root)?;
    recover(&ctx.root, executor)?;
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
    let transaction = unique_id();
    let staged_binary = binary.with_extension(format!("{transaction}.new"));
    let staged_service = service.with_extension(format!("{transaction}.new"));
    let staged_key = key.with_extension(format!("{transaction}.new"));
    let old_binary = binary.with_extension(format!("{transaction}.old"));
    let old_service = service.with_extension(format!("{transaction}.old"));
    let had_binary = executor.exists(&binary);
    let had_service = executor.exists(&service);
    let had_key = executor.exists(&key);
    let journal_path = ctx.root.join(".install-journal.json");
    let mut journal = Journal {
        schema_version: 1,
        binary: binary.clone(),
        service: service.clone(),
        key: key.clone(),
        old_binary: old_binary.clone(),
        old_service: old_service.clone(),
        staged_binary: staged_binary.clone(),
        staged_service: staged_service.clone(),
        staged_key: staged_key.clone(),
        had_binary,
        had_service,
        had_key,
        // We only deactivate a registered service on upgrade.  The platform
        // command is idempotent, but recovery must not start a service that
        // was absent before this transaction.
        service_was_active: had_service,
        phase: "prepared".into(),
    };
    durable_journal(&journal_path, &journal, executor)?;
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
            journal.phase = "deactivating".into();
            durable_journal(&journal_path, &journal, executor)?;
            deactivate(executor)?;
        }
        journal.phase = "binary".into();
        durable_journal(&journal_path, &journal, executor)?;
        // Windows rename does not replace an existing file.  The owned backup
        // is durable before this deletion, so recovery can restore either
        // version after a crash on every supported platform.
        if had_binary {
            journal.phase = "removing-old-binary".into();
            durable_journal(&journal_path, &journal, executor)?;
            executor.remove_file(&binary)?;
        }
        executor.rename(&staged_binary, &binary)?;
        if !plan.contents.is_empty() {
            journal.phase = "service".into();
            durable_journal(&journal_path, &journal, executor)?;
            if had_service {
                journal.phase = "removing-old-service".into();
                durable_journal(&journal_path, &journal, executor)?;
                executor.remove_file(&service)?;
            }
            executor.rename(&staged_service, &service)?;
        }
        if !had_key {
            journal.phase = "key".into();
            durable_journal(&journal_path, &journal, executor)?;
            executor.rename(&staged_key, &key)?;
            executor.restrict_to_user(&key)?;
        }
        journal.phase = "activating".into();
        durable_journal(&journal_path, &journal, executor)?;
        activate(&plan, &service, executor)
    })();
    if let Err(e) = commit {
        let rollback = recover(&ctx.root, executor);
        return match rollback {
            Ok(()) => Err(e),
            Err(r) => Err(format!("{e}; rollback failed: {r}")),
        };
    }
    journal.phase = "activated".into();
    durable_journal(&journal_path, &journal, executor)?;
    let _ = executor.remove_file(&old_binary);
    let _ = executor.remove_file(&old_service);
    executor.remove_file(&journal_path)?;
    Ok(receipt)
}
pub fn uninstall<E: CommandExecutor>(
    receipt: &InstallReceipt,
    purge_data: bool,
    executor: &E,
) -> Result<(), String> {
    let _lock = acquire_lock(&receipt.root)?;
    recover(&receipt.root, executor)?;
    validate_receipt_at(receipt, &receipt.root)?;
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
    validate_receipt_at(r, &root)
}

fn validate_receipt_at(r: &InstallReceipt, root: &Path) -> Result<(), String> {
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
    let expected_service = discovery_path(root, &current_plan(&expected_binary)?.file_name);
    if r.binary != expected_binary
        || r.key != expected_key
        || r.database != expected_database
        || r.service != expected_service
    {
        return Err("installation receipt paths are not owned by Cash Burst".into());
    }
    if fs::symlink_metadata(&r.root)
        .map_err(|_| "installation root is unavailable")?
        .file_type()
        .is_symlink()
    {
        return Err("installation root contains a symlink".into());
    }
    for p in [&r.binary, &r.service, &r.key, &r.database] {
        if p.starts_with(&r.root) {
            reject_symlink_ancestors(&r.root, p)?;
        }
    }
    Ok(())
}

fn reject_symlink_ancestors(root: &Path, path: &Path) -> Result<(), String> {
    let relative = path
        .strip_prefix(root)
        .map_err(|_| "installation receipt escapes root")?;
    let mut cursor = root.to_path_buf();
    for component in relative.components() {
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
