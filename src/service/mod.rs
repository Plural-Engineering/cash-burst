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
    let path = exec
        .split("path=")
        .nth(1)
        .and_then(|value| value.split(';').next())
        .map(str::trim);
    let argv = exec
        .split("argv[]=")
        .nth(1)
        .and_then(|value| value.split(';').next())
        .map(str::trim);
    let expected = format!("{} daemon", binary.display());
    if path != Some(binary.to_string_lossy().as_ref())
        || !argv.is_some_and(|value| value == "daemon" || value == expected)
    {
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
    if !output.lines().any(|x| {
        let line = x.trim_start();
        line.starts_with("com.cash-burst.daemon =") || line.contains("/com.cash-burst.daemon =")
    }) || !output.contains("gui/")
    {
        return Inspection::Invalid("launchd registration is not in the GUI domain".into());
    }
    let expected = format!("{} daemon", binary.display());
    let program = output
        .lines()
        .find_map(|x| x.trim().strip_prefix("program = "));
    let args = output
        .lines()
        .find_map(|x| x.trim().strip_prefix("arguments = "));
    let multiline_args = output
        .lines()
        .position(|x| x.trim() == "arguments = {")
        .and_then(|start| {
            let values: Vec<_> = output
                .lines()
                .skip(start + 1)
                .map(str::trim)
                .take_while(|line| *line != "}")
                .collect();
            (values.len() == 2).then_some(values)
        });
    let inline_matches = matches!((program, args), (Some(p), Some(a)) if p.trim_matches('"') == binary.display().to_string() && a.trim() == "daemon");
    let multiline_matches = program
        .is_some_and(|p| p.trim_matches('"') == binary.display().to_string())
        && multiline_args.is_some_and(|args| {
            args[0].trim_matches('"') == binary.display().to_string()
                && args[1].trim_matches('"') == "daemon"
        });
    if !inline_matches && !multiline_matches && !output.lines().any(|x| x.trim() == expected) {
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
        .map(|(x, _)| xml_unescape(x));
    let arguments = xml
        .split_once("<Arguments>")
        .and_then(|(_, x)| x.split_once("</Arguments>"))
        .map(|(x, _)| xml_unescape(x));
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
fn xml_unescape(value: &str) -> String {
    value
        .replace("&quot;", "\"")
        .replace("&apos;", "'")
        .replace("&gt;", ">")
        .replace("&lt;", "<")
        .replace("&amp;", "&")
}

/// Combine the XML identity proof with the verbose Task Scheduler status.
/// The status parser is deliberately narrow: an unknown/localized or missing
/// status is stopped rather than being mistaken for a healthy daemon.
pub fn inspect_schtasks_query(xml: &str, verbose: &str, binary: &Path) -> Inspection {
    let running = verbose.lines().any(|line| {
        let line = line.trim();
        line.eq_ignore_ascii_case("Status: Running")
            || line.eq_ignore_ascii_case("Status: Running ")
    });
    inspect_task_xml(xml, binary, running)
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
            Ok(x) if !x.status.success() => {
                let error = String::from_utf8_lossy(&x.stderr);
                if windows_not_found(&error) {
                    Inspection::NotFound
                } else {
                    Inspection::Invalid(format!("Task Scheduler inspection failed: {error}"))
                }
            }
            Ok(x) => match std::process::Command::new("schtasks.exe")
                .args(["/Query", "/TN", "CashBurst", "/FO", "LIST", "/V"])
                .output()
            {
                Ok(status) if status.status.success() => inspect_schtasks_query(
                    &String::from_utf8_lossy(&x.stdout),
                    &String::from_utf8_lossy(&status.stdout),
                    binary,
                ),
                Ok(status) => Inspection::Invalid(format!(
                    "Task Scheduler status inspection failed: {}",
                    String::from_utf8_lossy(&status.stderr)
                )),
                Err(e) => {
                    Inspection::Invalid(format!("Task Scheduler status inspection failed: {e}"))
                }
            },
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
    pub commands: Vec<PlatformCommand>,
}
/// Platform lifecycle commands are deliberately executable plus argv.  Service
/// paths are data, never a shell fragment.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PlatformCommand {
    pub program: String,
    pub args: Vec<String>,
}
pub trait ServiceManager {
    fn plan_install(binary: &str) -> Result<ServicePlan, String>;
}
pub trait CommandExecutor {
    /// A durable operation boundary.  Test executors use this to inject a
    /// failure or simulated crash before every state-changing operation.
    fn boundary(&self, _name: &'static str) -> Result<(), String> {
        Ok(())
    }
    fn run(&self, command: &PlatformCommand) -> Result<(), String>;
    /// Run a command whose output is part of the security decision.  The
    /// default keeps existing executors simple; Windows ACL verification uses
    /// the real output and therefore never accepts an empty result.
    fn run_capture(&self, command: &PlatformCommand) -> Result<String, String> {
        self.run(command)?;
        Ok(String::new())
    }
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
    fn restrict_directory(&self, _path: &Path) -> Result<(), String> {
        Ok(())
    }
    /// Make a staged daemon executable without inheriting a potentially broad
    /// mode from the package cache.  The postcondition is checked again after
    /// activation, so a successful install never leaves a non-executable
    /// binary behind.
    fn secure_executable(&self, _path: &Path) -> Result<(), String> {
        Ok(())
    }
    fn exists(&self, path: &Path) -> bool;
}
pub struct RealExecutor;
impl CommandExecutor for RealExecutor {
    fn run(&self, command: &PlatformCommand) -> Result<(), String> {
        let output = std::process::Command::new(&command.program)
            .args(&command.args)
            .output()
            .map_err(|_| "service command could not start")?;
        if output.status.success() {
            return Ok(());
        }
        let detail = if output.stderr.is_empty() {
            &output.stdout
        } else {
            &output.stderr
        };
        Err(format!(
            "service command failed: {}",
            String::from_utf8_lossy(detail).trim()
        ))
    }
    fn run_capture(&self, command: &PlatformCommand) -> Result<String, String> {
        let output = std::process::Command::new(&command.program)
            .args(&command.args)
            .output()
            .map_err(|_| "service command could not start")?;
        if !output.status.success() {
            let detail = if output.stderr.is_empty() {
                &output.stdout
            } else {
                &output.stderr
            };
            return Err(format!(
                "service command failed: {}",
                String::from_utf8_lossy(detail).trim()
            ));
        }
        String::from_utf8(output.stdout)
            .map_err(|_| "service command produced invalid output".into())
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
            self.run(&windows_acl_plan(path, "%USERNAME%"))?;
            let output = self.run_capture(&PlatformCommand {
                program: "icacls".into(),
                args: vec![path.display().to_string()],
            })?;
            verify_windows_acl_output(&output, "%USERNAME%")?;
        }
        Ok(())
    }
    fn restrict_directory(&self, _path: &Path) -> Result<(), String> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(_path, fs::Permissions::from_mode(0o700))
                .map_err(|_| "unable to secure service log directory")?;
            if fs::metadata(_path)
                .map_err(|_| "unable to verify service log directory")?
                .permissions()
                .mode()
                & 0o077
                != 0
            {
                return Err("service log directory permissions are not user-only".into());
            }
            sync_parent(_path)?;
        }
        Ok(())
    }
    fn secure_executable(&self, path: &Path) -> Result<(), String> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(path, fs::Permissions::from_mode(0o700))
                .map_err(|_| "unable to secure installed binary")?;
            File::open(path)
                .and_then(|f| f.sync_all())
                .map_err(|_| "unable to sync installed binary")?;
            if fs::metadata(path)
                .map_err(|_| "unable to verify installed binary")?
                .permissions()
                .mode()
                & 0o111
                == 0
            {
                return Err("installed binary is not executable".into());
            }
            sync_parent(path)?;
        }
        #[cfg(windows)]
        {
            if !path.is_file() {
                return Err("installed binary is unavailable".into());
            }
        }
        Ok(())
    }
    fn exists(&self, path: &Path) -> bool {
        path.exists()
    }
}

/// The ACL command is public so Windows behavior is testable on every host.
/// Every principal is quoted as one icacls argument, including roots with
/// spaces; inherited ACEs are removed before the allow-list is installed.
pub fn windows_acl_plan(path: &Path, user: &str) -> PlatformCommand {
    PlatformCommand {
        program: "icacls".into(),
        args: vec![
            path.display().to_string(),
            "/inheritance:r".into(),
            "/grant:r".into(),
            format!("{user}:(F)"),
            "SYSTEM:(F)".into(),
            "Administrators:(F)".into(),
        ],
    }
}

/// Accept only the three explicit full-control principals emitted by
/// `windows_acl_plan`.  icacls output is intentionally treated as evidence:
/// an empty, localized/ambiguous, inherited, deny, or foreign ACE fails
/// closed rather than allowing activation to continue.
pub fn verify_windows_acl_output(output: &str, user: &str) -> Result<(), String> {
    let mut principals = std::collections::BTreeSet::new();
    let mut inheritance_removed = false;
    for line in output.lines() {
        let trimmed = line.trim();
        if trimmed.contains("Successfully processed") || trimmed.is_empty() {
            continue;
        }
        if trimmed.contains("(I)") || trimmed.contains(":(DENY)") {
            return Err("installation key ACL contains inherited or deny access".into());
        }
        let Some((principal, rights)) = trimmed.split_once(":(") else {
            return Err("installation key ACL output is ambiguous".into());
        };
        if !rights.starts_with("F)") {
            return Err("installation key ACL is not full-control allow-list".into());
        }
        // icacls prefixes the first ACE with the queried path; subsequent
        // entries are indented.  The principal is always the final token.
        let mut principal = principal
            .split_whitespace()
            .last()
            .unwrap_or_default()
            .trim_matches('"');
        // A user name may itself contain spaces, and the first ACE has the
        // queried path prefix.  Preserve the complete configured principal.
        if principal != user
            && trimmed.contains(user)
            && principal.ends_with(user.split_whitespace().last().unwrap_or_default())
        {
            principal = user;
        }
        if principal.eq_ignore_ascii_case(user)
            || principal.eq_ignore_ascii_case("SYSTEM")
            || principal.eq_ignore_ascii_case("BUILTIN\\Administrators")
            || principal.eq_ignore_ascii_case("Administrators")
        {
            principals.insert(principal.to_ascii_lowercase());
            inheritance_removed = true;
        } else {
            return Err("installation key ACL contains a foreign principal".into());
        }
    }
    let expected = [user, "SYSTEM", "Administrators"];
    if !inheritance_removed
        || !expected
            .iter()
            .all(|p| principals.iter().any(|x| x == &p.to_ascii_lowercase()))
    {
        return Err("installation key ACL verification is incomplete".into());
    }
    Ok(())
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
    kind: String,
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
    purge_data: bool,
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

/// Acquires the same process-wide lifecycle lock used by install and uninstall.
/// Kept public so integration tests can prove OS advisory-lock semantics.
pub fn acquire_lifecycle_lock(root: &Path) -> Result<File, String> {
    acquire_lock(root)
}

fn recover<E: CommandExecutor>(root: &Path, executor: &E) -> Result<(), String> {
    let path = root.join(".install-journal.json");
    let Ok(bytes) = fs::read(&path) else {
        return Ok(());
    };
    let journal: Journal =
        serde_json::from_slice(&bytes).map_err(|_| "invalid installation journal")?;
    validate_journal(root, &journal)?;
    if journal.kind == "uninstall" {
        // An uninstall journal means every target is Cash Burst-owned (the
        // receipt was validated before it was written). Finish, never guess.
        complete_uninstall(&journal, executor)?;
        executor.boundary("uninstall.clear-journal")?;
        return executor.remove_file(&path);
    }
    if journal.kind != "install" {
        return Err("invalid installation journal".into());
    }
    // Receipt is the outer commit point. Any journal left here is rolled back;
    // its old copies are exclusively Cash Burst-owned transaction artifacts.
    let restore = |old: &Path, target: &Path, existed: bool| -> Result<(), String> {
        if existed && executor.exists(old) {
            executor.rename(old, target)
        } else if existed && executor.exists(target) {
            // A journal is written before staging/backups.  If power fails
            // before the owned backup exists, the untouched live artifact is
            // already the valid old state.
            Ok(())
        } else if !existed {
            executor.remove_file(target)
        } else {
            Err("installation recovery is missing prior owned artifact".into())
        }
    };
    deactivate(executor)?;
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

/// Journals are hostile recovery input.  Validate every path before the first
/// service command or filesystem mutation.
fn validate_journal(root: &Path, journal: &Journal) -> Result<(), String> {
    if journal.schema_version != 2 || !root.is_absolute() || root == Path::new("/") {
        return Err("invalid installation journal".into());
    }
    let binary = root.join("bin").join(if cfg!(windows) {
        "cash-burst.exe"
    } else {
        "cash-burst"
    });
    let key = root.join("install.key");
    let database = root.join("metrics.sqlite");
    let service = discovery_path(root, &current_plan(&binary)?.file_name);
    let valid_txn = |path: &Path, base: &Path, suffix: &str| {
        let prefix = format!(
            "{}.",
            base.file_stem().unwrap_or_default().to_string_lossy()
        );
        path.parent() == base.parent()
            && path
                .file_name()
                .is_some_and(|x| x.to_string_lossy().starts_with(&prefix))
            && path
                .file_name()
                .is_some_and(|x| x.to_string_lossy().ends_with(suffix))
    };
    if !matches!(journal.kind.as_str(), "install" | "uninstall")
        || !matches!(
            journal.phase.as_str(),
            "prepared"
                | "deactivating"
                | "binary"
                | "removing-old-binary"
                | "service"
                | "removing-old-service"
                | "key"
                | "activating"
                | "activated"
        )
        || journal.binary != binary
        || journal.service != service
        || journal.key != key
        || !valid_txn(&journal.old_binary, &binary, ".old") && journal.kind == "install"
        || !valid_txn(&journal.old_service, &service, ".old") && journal.kind == "install"
        || !valid_txn(&journal.staged_binary, &binary, ".new") && journal.kind == "install"
        || !valid_txn(&journal.staged_service, &service, ".new") && journal.kind == "install"
        || !valid_txn(&journal.staged_key, &key, ".new") && journal.kind == "install"
        || (journal.kind == "uninstall"
            && (journal.old_binary != database
                || !journal.old_service.as_os_str().is_empty()
                || !journal.staged_binary.as_os_str().is_empty()
                || !journal.staged_service.as_os_str().is_empty()
                || !journal.staged_key.as_os_str().is_empty()))
    {
        return Err("invalid installation journal".into());
    }
    for path in [
        &journal.binary,
        &journal.key,
        &journal.old_binary,
        &journal.staged_binary,
        &journal.staged_key,
    ] {
        if path.as_os_str().is_empty() {
            continue;
        }
        if path.starts_with(root) {
            reject_symlink_ancestors(root, path)?;
        } else {
            return Err("installation journal escapes root".into());
        }
    }
    reject_symlink_ancestors(root, &root.join(".install-journal.json"))?;
    Ok(())
}

fn complete_uninstall<E: CommandExecutor>(journal: &Journal, executor: &E) -> Result<(), String> {
    executor.boundary("uninstall.deactivate")?;
    deactivate(executor)?;
    for (name, artifact) in [
        ("uninstall.remove-service", &journal.service),
        ("uninstall.remove-binary", &journal.binary),
        ("uninstall.remove-key", &journal.key),
    ] {
        executor.boundary(name)?;
        executor.remove_file(artifact)?;
    }
    if journal.purge_data {
        executor.boundary("uninstall.remove-database")?;
        // The database path is deliberately encoded in old_binary for the
        // uninstall-only journal.  SQLite's WAL sidecars are part of the same
        // owned data set; the durable journal lets recovery resume this exact
        // idempotent removal after a crash.
        for artifact in database_artifacts(&journal.old_binary) {
            executor.remove_file(&artifact)?;
        }
    }
    Ok(())
}

fn database_artifacts(database: &Path) -> [PathBuf; 3] {
    let sidecar = |suffix: &str| {
        let mut path = database.as_os_str().to_os_string();
        path.push(suffix);
        PathBuf::from(path)
    };
    [database.into(), sidecar("-wal"), sidecar("-shm")]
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
        let uid = std::process::Command::new("id")
            .arg("-u")
            .output()
            .map_err(|_| "unable to determine GUI user domain")?;
        let uid = String::from_utf8_lossy(&uid.stdout).trim().to_owned();
        match executor.run(&PlatformCommand {
            program: "launchctl".into(),
            args: vec!["bootout".into(), format!("gui/{uid}/com.cash-burst.daemon")],
        }) {
            Ok(()) => Ok(()),
            Err(error) if service_absent_error(&error) => Ok(()),
            Err(error) => Err(error),
        }
    }
    #[cfg(target_os = "windows")]
    {
        // Only the two documented idempotent conditions are tolerated.  In
        // particular, access denied and malformed task errors must leave the
        // receipt and owned artifacts in place for a safe retry.
        match executor.run(&PlatformCommand {
            program: "schtasks.exe".into(),
            args: vec!["/End".into(), "/TN".into(), "CashBurst".into()],
        }) {
            Ok(()) => {}
            Err(e) if windows_not_running(&e) || windows_not_found(&e) => {}
            Err(e) => return Err(format!("unable to stop Task Scheduler task: {e}")),
        }
        match executor.run(&PlatformCommand {
            program: "schtasks.exe".into(),
            args: vec![
                "/Delete".into(),
                "/TN".into(),
                "CashBurst".into(),
                "/F".into(),
            ],
        }) {
            Ok(()) => {}
            Err(e) if windows_not_found(&e) => {}
            Err(e) => return Err(format!("unable to delete Task Scheduler task: {e}")),
        }
        Ok(())
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        match executor.run(&PlatformCommand {
            program: "systemctl".into(),
            args: vec![
                "--user".into(),
                "disable".into(),
                "--now".into(),
                "cash-burst.service".into(),
            ],
        }) {
            Ok(()) => {}
            Err(error) if service_absent_error(&error) => {}
            Err(error) => return Err(error),
        }
        executor.run(&PlatformCommand {
            program: "systemctl".into(),
            args: vec!["--user".into(), "daemon-reload".into()],
        })
    }
}

#[cfg(not(target_os = "windows"))]
fn service_absent_error(error: &str) -> bool {
    let error = error.to_ascii_lowercase();
    [
        "could not find service",
        "not found",
        "no such process",
        "not loaded",
        "not running",
        "does not exist",
    ]
    .iter()
    .any(|needle| error.contains(needle))
}
#[cfg(target_os = "windows")]
fn windows_not_found(error: &str) -> bool {
    let e = error.to_ascii_lowercase();
    e.contains("cannot find") || e.contains("not found") || e.contains("does not exist")
}
#[cfg(target_os = "windows")]
fn windows_not_running(error: &str) -> bool {
    let e = error.to_ascii_lowercase();
    e.contains("not running") || e.contains("not currently running")
}
fn activate<E: CommandExecutor>(
    plan: &ServicePlan,
    service: &Path,
    executor: &E,
) -> Result<(), String> {
    for cmd in &plan.commands {
        let mut cmd = cmd.clone();
        for arg in &mut cmd.args {
            if arg == "__SERVICE_PATH__" {
                *arg = service.display().to_string();
            }
        }
        executor.run(&cmd)?;
    }
    Ok(())
}

pub fn install<E: CommandExecutor>(
    ctx: &InstallContext,
    executor: &E,
) -> Result<InstallReceipt, String> {
    if !ctx.source_binary.is_file() {
        return Err("packaged binary is unavailable".into());
    }
    let _lock = acquire_lock(&ctx.root)?;
    install_locked(ctx, executor)
}
/// Install while a caller holds `acquire_lifecycle_lock`.  The CLI uses this
/// to cover its service, Codex and receipt transaction with one lock.
pub fn install_locked<E: CommandExecutor>(
    ctx: &InstallContext,
    executor: &E,
) -> Result<InstallReceipt, String> {
    if !ctx.source_binary.is_file() {
        return Err("packaged binary is unavailable".into());
    }
    recover(&ctx.root, executor)?;
    executor.create_dir_all(&ctx.root)?;
    let logs = ctx.root.join("logs");
    executor.create_dir_all(&logs)?;
    executor.restrict_directory(&logs)?;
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
        schema_version: 2,
        kind: "install".into(),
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
        service_was_active: matches!(inspect_current(&binary), Inspection::Valid),
        purge_data: false,
        phase: "prepared".into(),
    };
    executor.boundary("install.write-journal")?;
    durable_journal(&journal_path, &journal, executor)?;
    let staged = (|| {
        executor.boundary("install.stage-binary")?;
        executor.copy(&ctx.source_binary, &staged_binary)?;
        executor.secure_executable(&staged_binary)?;
        if !plan.contents.is_empty() {
            executor.boundary("install.stage-service")?;
            executor.write(&staged_service, plan.contents.as_bytes())?;
        }
        if had_binary {
            executor.boundary("install.backup-binary")?;
            executor.copy(&binary, &old_binary)?;
        }
        if had_service {
            executor.boundary("install.backup-service")?;
            executor.copy(&service, &old_service)?;
        }
        if !had_key {
            let mut bytes = [0u8; 32];
            getrandom::fill(&mut bytes).map_err(|_| "unable to generate installation key")?;
            executor.boundary("install.stage-key")?;
            executor.write(&staged_key, &bytes)?;
            executor.restrict_to_user(&staged_key)?;
        }
        Ok(())
    })();
    if let Err(e) = staged {
        return match recover(&ctx.root, executor) {
            Ok(()) => Err(e),
            Err(r) => Err(format!("{e}; rollback failed: {r}")),
        };
    }
    let commit = (|| {
        if had_service {
            journal.phase = "deactivating".into();
            executor.boundary("install.journal-deactivating")?;
            durable_journal(&journal_path, &journal, executor)?;
            executor.boundary("install.deactivate")?;
            deactivate(executor)?;
        }
        journal.phase = "binary".into();
        executor.boundary("install.journal-binary")?;
        durable_journal(&journal_path, &journal, executor)?;
        // Windows rename does not replace an existing file.  The owned backup
        // is durable before this deletion, so recovery can restore either
        // version after a crash on every supported platform.
        if had_binary {
            journal.phase = "removing-old-binary".into();
            executor.boundary("install.journal-remove-old-binary")?;
            durable_journal(&journal_path, &journal, executor)?;
            executor.boundary("install.remove-old-binary")?;
            executor.remove_file(&binary)?;
        }
        executor.boundary("install.commit-binary")?;
        executor.rename(&staged_binary, &binary)?;
        executor.secure_executable(&binary)?;
        if !plan.contents.is_empty() {
            journal.phase = "service".into();
            executor.boundary("install.journal-service")?;
            durable_journal(&journal_path, &journal, executor)?;
            if had_service {
                journal.phase = "removing-old-service".into();
                executor.boundary("install.journal-remove-old-service")?;
                durable_journal(&journal_path, &journal, executor)?;
                executor.boundary("install.remove-old-service")?;
                executor.remove_file(&service)?;
            }
            executor.boundary("install.commit-service")?;
            executor.rename(&staged_service, &service)?;
        }
        if !had_key {
            journal.phase = "key".into();
            executor.boundary("install.journal-key")?;
            durable_journal(&journal_path, &journal, executor)?;
            executor.boundary("install.commit-key")?;
            executor.rename(&staged_key, &key)?;
            executor.restrict_to_user(&key)?;
        }
        journal.phase = "activating".into();
        executor.boundary("install.journal-activating")?;
        durable_journal(&journal_path, &journal, executor)?;
        executor.boundary("install.activate")?;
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
    if let Err(e) = executor
        .boundary("install.journal-activated")
        .and_then(|_| durable_journal(&journal_path, &journal, executor))
    {
        return match recover(&ctx.root, executor) {
            Ok(()) => Err(e),
            Err(r) => Err(format!("{e}; rollback failed: {r}")),
        };
    }
    let mut cleanup = Vec::new();
    for artifact in [&old_binary, &old_service] {
        if let Err(e) = executor.remove_file(artifact) {
            cleanup.push(e);
        }
    }
    if let Err(e) = executor.sync_dir(&ctx.root) {
        cleanup.push(e);
    }
    if !cleanup.is_empty() {
        return Err(format!(
            "installation committed but cleanup failed: {}",
            cleanup.join("; ")
        ));
    }
    executor.remove_file(&journal_path)?;
    Ok(receipt)
}
pub fn uninstall<E: CommandExecutor>(
    receipt: &InstallReceipt,
    purge_data: bool,
    executor: &E,
) -> Result<(), String> {
    let _lock = acquire_lock(&receipt.root)?;
    uninstall_locked(receipt, purge_data, executor)
}
pub fn uninstall_locked<E: CommandExecutor>(
    receipt: &InstallReceipt,
    purge_data: bool,
    executor: &E,
) -> Result<(), String> {
    recover(&receipt.root, executor)?;
    validate_receipt_at(receipt, &receipt.root)?;
    let journal_path = receipt.root.join(".install-journal.json");
    let journal = Journal {
        schema_version: 2,
        kind: "uninstall".into(),
        binary: receipt.binary.clone(),
        service: receipt.service.clone(),
        key: receipt.key.clone(),
        // Reuse an otherwise irrelevant owned path to keep the on-disk format
        // compact; it is read only for uninstall recovery.
        old_binary: receipt.database.clone(),
        old_service: PathBuf::new(),
        staged_binary: PathBuf::new(),
        staged_service: PathBuf::new(),
        staged_key: PathBuf::new(),
        had_binary: false,
        had_service: false,
        had_key: false,
        service_was_active: false,
        purge_data,
        phase: "prepared".into(),
    };
    executor.boundary("uninstall.write-journal")?;
    durable_journal(&journal_path, &journal, executor)?;
    let commit = (|| {
        complete_uninstall(&journal, executor)?;
        executor.boundary("uninstall.clear-journal")?;
        executor.remove_file(&journal_path)
    })();
    match commit {
        Ok(()) => Ok(()),
        Err(error) => match recover(&receipt.root, executor) {
            Ok(()) => Err(error),
            Err(rollback) => Err(format!("{error}; rollback failed: {rollback}")),
        },
    }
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
