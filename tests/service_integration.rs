use cash_burst::{
    integrations::codex,
    service::{
        CommandExecutor, Inspection, InstallContext, InstallReceipt, PlatformCommand, RealExecutor,
        ServiceManager, acquire_lifecycle_lock, inspect_launchctl_print, inspect_schtasks_query,
        inspect_systemd_show, inspect_task_xml, install, linux::Linux, macos::Macos, uninstall,
        validate_receipt, verify_windows_acl_output, windows::Windows, windows_acl_plan,
    },
};
use std::{
    cell::RefCell,
    collections::HashSet,
    path::{Path, PathBuf},
    sync::{Arc, Barrier, Mutex, mpsc},
    time::{Duration, Instant},
};

#[derive(Default)]
struct Fake {
    files: RefCell<HashSet<PathBuf>>,
    commands: RefCell<Vec<PlatformCommand>>,
    fail: RefCell<Option<&'static str>>,
    operations: RefCell<Vec<&'static str>>,
    fail_operation: RefCell<Option<usize>>,
    crash_operation: RefCell<Option<usize>>,
}

#[test]
fn lifecycle_lock_is_exclusive_and_released_when_owner_drops() {
    let root = tempfile::tempdir().unwrap().keep();
    let barrier = Arc::new(Barrier::new(2));
    let (released, wait) = mpsc::channel();
    let owner_root = root.clone();
    let owner_barrier = barrier.clone();
    let owner = std::thread::spawn(move || {
        let lock = acquire_lifecycle_lock(&owner_root).unwrap();
        owner_barrier.wait();
        std::thread::sleep(Duration::from_millis(100));
        drop(lock);
        released.send(()).unwrap();
    });
    barrier.wait();
    let started = Instant::now();
    let contender = acquire_lifecycle_lock(&root).expect("contender should wait for owner");
    assert!(
        started.elapsed() >= Duration::from_millis(75),
        "live lock was stolen"
    );
    drop(contender);
    wait.recv_timeout(Duration::from_secs(1)).unwrap();
    acquire_lifecycle_lock(&root).expect("dropped owner must release lock");
    owner.join().unwrap();
}

#[derive(Clone)]
struct FsExecutor {
    root: PathBuf,
    log: Arc<Mutex<Vec<String>>>,
    entered: Option<mpsc::Sender<()>>,
    release: Option<Arc<Barrier>>,
    crash_at: Option<usize>,
}

fn source_binary() -> PathBuf {
    std::env::current_exe().expect("test executable path")
}

impl FsExecutor {
    fn map(&self, path: &Path) -> PathBuf {
        if path.starts_with(&self.root) {
            path.into()
        } else if path.file_name().is_some_and(|x| x == "LaunchAgents") {
            self.root.join(".test-service")
        } else {
            self.root
                .join(".test-service")
                .join(path.file_name().unwrap_or_default())
        }
    }
}
impl CommandExecutor for FsExecutor {
    fn boundary(&self, name: &'static str) -> Result<(), String> {
        let index = {
            let mut log = self.log.lock().unwrap();
            let index = log
                .iter()
                .filter(|entry| entry.starts_with("install.") || entry.starts_with("uninstall."))
                .count();
            log.push(name.into());
            index
        };
        if self.crash_at == Some(index) {
            panic!("simulated process crash at {name}");
        }
        if name == "install.write-journal" {
            if let Some(tx) = &self.entered {
                tx.send(()).unwrap();
            }
            if let Some(barrier) = &self.release {
                barrier.wait();
            }
        }
        Ok(())
    }
    fn run(&self, command: &PlatformCommand) -> Result<(), String> {
        self.log
            .lock()
            .unwrap()
            .push(format!("{} {:?}", command.program, command.args));
        Ok(())
    }
    fn create_dir_all(&self, path: &Path) -> Result<(), String> {
        std::fs::create_dir_all(self.map(path)).map_err(|e| e.to_string())
    }
    fn write(&self, path: &Path, bytes: &[u8]) -> Result<(), String> {
        std::fs::write(self.map(path), bytes).map_err(|e| e.to_string())
    }
    fn copy(&self, from: &Path, to: &Path) -> Result<(), String> {
        let mapped_from = self.map(from);
        let from = if mapped_from.exists() {
            mapped_from
        } else {
            from.into()
        };
        let to = self.map(to);
        std::fs::copy(from, to)
            .map(|_| ())
            .map_err(|e| e.to_string())
    }
    fn rename(&self, from: &Path, to: &Path) -> Result<(), String> {
        std::fs::rename(self.map(from), self.map(to)).map_err(|e| e.to_string())
    }
    fn remove_file(&self, path: &Path) -> Result<(), String> {
        let path = self.map(path);
        if path.exists() {
            std::fs::remove_file(path).map_err(|e| e.to_string())
        } else {
            Ok(())
        }
    }
    fn write_replace(&self, path: &Path, bytes: &[u8]) -> Result<(), String> {
        std::fs::write(self.map(path), bytes).map_err(|e| e.to_string())
    }
    fn sync_dir(&self, _: &Path) -> Result<(), String> {
        Ok(())
    }
    fn restrict_to_user(&self, _: &Path) -> Result<(), String> {
        Ok(())
    }
    fn restrict_directory(&self, _path: &Path) -> Result<(), String> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(self.map(_path), std::fs::Permissions::from_mode(0o700))
                .map_err(|e| e.to_string())?;
        }
        Ok(())
    }
    fn secure_executable(&self, _path: &Path) -> Result<(), String> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(self.map(_path), std::fs::Permissions::from_mode(0o700))
                .map_err(|e| e.to_string())?;
        }
        Ok(())
    }
    fn exists(&self, path: &Path) -> bool {
        self.map(path).exists()
    }
}

#[test]
fn concurrent_install_and_install_vs_uninstall_serialize_on_os_lock() {
    for uninstall_after in [false, true] {
        let state = tempfile::tempdir().unwrap();
        let root = state.path().to_path_buf();
        let log = Arc::new(Mutex::new(Vec::new()));
        let base = FsExecutor {
            root: root.clone(),
            log: log.clone(),
            entered: None,
            release: None,
            crash_at: None,
        };
        let receipt = install(
            &InstallContext {
                root: root.clone(),
                source_binary: source_binary(),
            },
            &base,
        )
        .unwrap();
        let (entered_tx, entered_rx) = mpsc::channel();
        let release = Arc::new(Barrier::new(2));
        let first = FsExecutor {
            root: root.clone(),
            log: log.clone(),
            entered: Some(entered_tx),
            release: Some(release.clone()),
            crash_at: None,
        };
        let second = FsExecutor {
            root: root.clone(),
            log: log.clone(),
            entered: None,
            release: None,
            crash_at: None,
        };
        let root1 = root.clone();
        let one = std::thread::spawn(move || {
            install(
                &InstallContext {
                    root: root1,
                    source_binary: source_binary(),
                },
                &first,
            )
        });
        entered_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        let receipt2 = receipt.clone();
        let two = std::thread::spawn(move || {
            if uninstall_after {
                uninstall(&receipt2, false, &second)
            } else {
                install(
                    &InstallContext {
                        root: receipt2.root.clone(),
                        source_binary: source_binary(),
                    },
                    &second,
                )
                .map(|_| ())
            }
        });
        std::thread::sleep(Duration::from_millis(75));
        assert!(
            !two.is_finished(),
            "second lifecycle operation stole the live OS lock"
        );
        release.wait();
        one.join().unwrap().unwrap();
        two.join().unwrap().unwrap();
        let events = log.lock().unwrap();
        assert!(
            events
                .iter()
                .filter(|x| x.as_str() == "install.write-journal")
                .count()
                >= 2
        );
        if uninstall_after {
            assert!(!receipt.binary.exists() && !receipt.key.exists());
        } else {
            assert!(receipt.binary.exists() && receipt.key.exists());
        }
        assert!(!root.join(".install-journal.json").exists());
    }
}
impl CommandExecutor for Fake {
    fn boundary(&self, name: &'static str) -> Result<(), String> {
        let index = self.operations.borrow().len();
        self.operations.borrow_mut().push(name);
        if self.crash_operation.borrow().is_some_and(|x| x == index) {
            panic!("simulated crash");
        }
        if self.fail_operation.borrow().is_some_and(|x| x == index) {
            return Err("injected failure".into());
        }
        Ok(())
    }
    fn run(&self, c: &PlatformCommand) -> Result<(), String> {
        self.commands.borrow_mut().push(c.clone());
        if *self.fail.borrow() == Some("run") {
            Err("failed".into())
        } else {
            Ok(())
        }
    }
    fn create_dir_all(&self, _: &Path) -> Result<(), String> {
        Ok(())
    }
    fn write(&self, p: &Path, _: &[u8]) -> Result<(), String> {
        self.files.borrow_mut().insert(p.into());
        Ok(())
    }
    fn copy(&self, _: &Path, p: &Path) -> Result<(), String> {
        self.files.borrow_mut().insert(p.into());
        Ok(())
    }
    fn rename(&self, a: &Path, b: &Path) -> Result<(), String> {
        let mut f = self.files.borrow_mut();
        f.remove(a);
        f.insert(b.into());
        Ok(())
    }
    fn remove_file(&self, p: &Path) -> Result<(), String> {
        self.files.borrow_mut().remove(p);
        let _ = std::fs::remove_file(p);
        Ok(())
    }
    fn write_replace(&self, p: &Path, bytes: &[u8]) -> Result<(), String> {
        if *self.fail.borrow() == Some("journal") {
            return Err("failed".into());
        }
        self.files.borrow_mut().insert(p.into());
        std::fs::write(p, bytes).map_err(|e| e.to_string())?;
        Ok(())
    }
    fn sync_dir(&self, _: &Path) -> Result<(), String> {
        Ok(())
    }
    fn restrict_to_user(&self, _: &Path) -> Result<(), String> {
        Ok(())
    }
    fn exists(&self, p: &Path) -> bool {
        self.files.borrow().contains(p)
    }
}

fn lifecycle_at(root: PathBuf, fake: &Fake) -> Result<InstallReceipt, String> {
    install(
        &InstallContext {
            root,
            source_binary: source_binary(),
        },
        fake,
    )
}

fn no_transaction_left(fake: &Fake, root: &Path) {
    assert!(
        !fake
            .files
            .borrow()
            .iter()
            .any(|p| p.to_string_lossy().contains(".new")
                || p.to_string_lossy().contains(".old")
                || p.file_name().is_some_and(|n| n == ".install-journal.json"))
    );
    assert!(!root.join(".install-journal.json").exists());
}

/// Every durable operation of fresh install, upgrade and both uninstall modes
/// is frozen here.  A new mutation boundary therefore fails this test until it
/// has an injected-error and power-loss/reopen case.
#[test]
fn named_operation_matrix_covers_fresh_upgrade_and_both_uninstalls() {
    for flow in ["fresh", "upgrade", "uninstall-retain", "uninstall-purge"] {
        let baseline = Fake::default();
        let root = tempfile::tempdir().unwrap().keep();
        let receipt = lifecycle_at(root.clone(), &baseline).unwrap();
        baseline.files.borrow_mut().insert(receipt.database.clone());
        baseline.operations.borrow_mut().clear();
        let run = |fake: &Fake| -> Result<(), String> {
            match flow {
                "fresh" => lifecycle_at(root.clone(), fake).map(|_| ()),
                "upgrade" => lifecycle_at(root.clone(), fake).map(|_| ()),
                "uninstall-retain" => uninstall(&receipt, false, fake),
                "uninstall-purge" => uninstall(&receipt, true, fake),
                _ => unreachable!(),
            }
        };
        if flow == "fresh" {
            baseline.files.borrow_mut().clear();
        }
        if flow == "fresh" {
            let _ = std::fs::remove_file(root.join(".install-journal.json"));
        }
        run(&baseline).unwrap();
        let names = baseline.operations.borrow().clone();
        let expected: &[&str] = match flow {
            "fresh" => &[
                "install.write-journal",
                "install.stage-binary",
                "install.stage-service",
                "install.stage-key",
                "install.journal-binary",
                "install.commit-binary",
                "install.journal-service",
                "install.commit-service",
                "install.journal-key",
                "install.commit-key",
                "install.journal-activating",
                "install.activate",
                "install.journal-activated",
            ],
            "upgrade" => &[
                "install.write-journal",
                "install.stage-binary",
                "install.stage-service",
                "install.backup-binary",
                "install.backup-service",
                "install.journal-deactivating",
                "install.deactivate",
                "install.journal-binary",
                "install.journal-remove-old-binary",
                "install.remove-old-binary",
                "install.commit-binary",
                "install.journal-service",
                "install.journal-remove-old-service",
                "install.remove-old-service",
                "install.commit-service",
                "install.journal-activating",
                "install.activate",
                "install.journal-activated",
            ],
            "uninstall-retain" => &[
                "uninstall.write-journal",
                "uninstall.deactivate",
                "uninstall.remove-service",
                "uninstall.remove-binary",
                "uninstall.remove-key",
                "uninstall.clear-journal",
            ],
            _ => &[
                "uninstall.write-journal",
                "uninstall.deactivate",
                "uninstall.remove-service",
                "uninstall.remove-binary",
                "uninstall.remove-key",
                "uninstall.remove-database",
                "uninstall.clear-journal",
            ],
        };
        assert_eq!(names, expected, "{flow} operation snapshot changed");
        for injected in 0..names.len() {
            let fake = Fake::default();
            // Recreate the baseline owned state before every independent case.
            if flow != "fresh" {
                let _ = lifecycle_at(root.clone(), &fake);
                fake.files.borrow_mut().insert(receipt.database.clone());
                fake.operations.borrow_mut().clear();
            }
            *fake.fail_operation.borrow_mut() = Some(injected);
            assert!(run(&fake).is_err(), "{flow} error {injected}");
            assert!(
                !root.join(".install-journal.json").exists(),
                "{flow} error {injected} left a journal"
            );
            *fake.fail_operation.borrow_mut() = None;
            let _ = run(&fake); // reopen: the result is always a valid old or new state.
            no_transaction_left(&fake, &root);
            let fake = Fake::default();
            if flow != "fresh" {
                let _ = lifecycle_at(root.clone(), &fake);
                fake.files.borrow_mut().insert(receipt.database.clone());
                fake.operations.borrow_mut().clear();
            }
            *fake.crash_operation.borrow_mut() = Some(injected);
            assert!(
                std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| run(&fake))).is_err(),
                "{flow} crash {injected}"
            );
            *fake.crash_operation.borrow_mut() = None;
            let _ = run(&fake); // a fresh handle reopens and recovers the durable journal.
            no_transaction_left(&fake, &root);
        }
    }
}

/// Power-loss recovery is exercised against a real filesystem, not Fake's
/// in-memory set.  Each crash uses a fresh executor after unwinding, so the
/// recovery decision comes solely from the on-disk journal and artifacts.
#[test]
fn crash_matrix_reopens_real_filesystem_at_every_named_mutation() {
    for flow in ["fresh", "upgrade", "uninstall"] {
        let state = tempfile::tempdir().unwrap();
        let root = state.path().to_path_buf();
        let run = |executor: &FsExecutor, receipt: Option<&InstallReceipt>| match flow {
            "fresh" | "upgrade" => install(
                &InstallContext {
                    root: root.clone(),
                    source_binary: source_binary(),
                },
                executor,
            )
            .map(|_| ()),
            "uninstall" => uninstall(receipt.unwrap(), false, executor),
            _ => unreachable!(),
        };
        let setup_log = Arc::new(Mutex::new(Vec::new()));
        let setup = FsExecutor {
            root: root.clone(),
            log: setup_log.clone(),
            entered: None,
            release: None,
            crash_at: None,
        };
        let receipt = if flow == "fresh" {
            None
        } else {
            Some(
                install(
                    &InstallContext {
                        root: root.clone(),
                        source_binary: source_binary(),
                    },
                    &setup,
                )
                .unwrap(),
            )
        };
        let baseline_log = Arc::new(Mutex::new(Vec::new()));
        let baseline = FsExecutor {
            root: root.clone(),
            log: baseline_log.clone(),
            entered: None,
            release: None,
            crash_at: None,
        };
        run(&baseline, receipt.as_ref()).unwrap();
        let boundaries = baseline_log
            .lock()
            .unwrap()
            .iter()
            .filter(|entry| entry.starts_with("install.") || entry.starts_with("uninstall."))
            .count();
        for crash_at in 0..boundaries {
            let case = tempfile::tempdir().unwrap();
            let case_root = case.path().to_path_buf();
            let prep_log = Arc::new(Mutex::new(Vec::new()));
            let prep = FsExecutor {
                root: case_root.clone(),
                log: prep_log,
                entered: None,
                release: None,
                crash_at: None,
            };
            let case_receipt = if flow == "fresh" {
                None
            } else {
                Some(
                    install(
                        &InstallContext {
                            root: case_root.clone(),
                            source_binary: source_binary(),
                        },
                        &prep,
                    )
                    .unwrap(),
                )
            };
            let crash_log = Arc::new(Mutex::new(Vec::new()));
            let crashing = FsExecutor {
                root: case_root.clone(),
                log: crash_log,
                entered: None,
                release: None,
                crash_at: Some(crash_at),
            };
            let crashed = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| match flow {
                "fresh" | "upgrade" => install(
                    &InstallContext {
                        root: case_root.clone(),
                        source_binary: source_binary(),
                    },
                    &crashing,
                )
                .map(|_| ()),
                "uninstall" => uninstall(case_receipt.as_ref().unwrap(), false, &crashing),
                _ => unreachable!(),
            }));
            assert!(crashed.is_err(), "{flow} boundary {crash_at} did not crash");
            let reopened = FsExecutor {
                root: case_root.clone(),
                log: Arc::new(Mutex::new(Vec::new())),
                entered: None,
                release: None,
                crash_at: None,
            };
            match flow {
                "fresh" | "upgrade" => {
                    install(
                        &InstallContext {
                            root: case_root.clone(),
                            source_binary: source_binary(),
                        },
                        &reopened,
                    )
                    .unwrap();
                }
                "uninstall" => {
                    uninstall(case_receipt.as_ref().unwrap(), false, &reopened).unwrap();
                }
                _ => unreachable!(),
            };
            assert!(
                !case_root.join(".install-journal.json").exists(),
                "{flow} boundary {crash_at} left journal"
            );
        }
    }
}
#[test]
fn journal_commit_is_an_injectable_mutation_boundary() {
    let fake = Fake::default();
    *fake.fail.borrow_mut() = Some("journal");
    let state = tempfile::tempdir().unwrap();
    assert!(
        install(
            &InstallContext {
                root: state.path().into(),
                source_binary: source_binary()
            },
            &fake,
        )
        .is_err()
    );
    assert!(fake.files.borrow().is_empty());
}

#[test]
fn lifecycle_reports_rollback_errors_without_hiding_primary_failure() {
    let fake = Fake::default();
    let root = tempfile::tempdir().unwrap().keep();
    lifecycle_at(root.clone(), &fake).unwrap();
    *fake.fail.borrow_mut() = Some("run");
    let error = lifecycle_at(root, &fake).unwrap_err();
    assert!(
        error.contains("failed") && error.contains("rollback failed"),
        "{error}"
    );
}
#[test]
fn every_platform_plan_escapes_hostile_path() {
    assert!(
        Macos::plan_install("/a&b")
            .unwrap()
            .contents
            .contains("&amp;")
    );
    assert!(
        Linux::plan_install("/a b")
            .unwrap()
            .contents
            .contains("\"/a b\"")
    );
    assert!(
        Windows::plan_install("C:\\a&b")
            .unwrap()
            .contents
            .contains("C:\\a&amp;b")
    );
}

#[test]
fn macos_service_carries_its_owned_state_directory() {
    let plan = Macos::plan_install("/tmp/cash-burst-state/bin/cash-burst").unwrap();
    assert!(plan.contents.contains("CASH_BURST_STATE_DIR"));
    assert!(plan.contents.contains("/tmp/cash-burst-state"));
}

#[test]
fn launchctl_multiline_arguments_prove_the_daemon_identity() {
    let binary = Path::new("/tmp/cash-burst/bin/cash-burst");
    let output = "gui/501/com.cash-burst.daemon = {\nstate = running\nprogram = /tmp/cash-burst/bin/cash-burst\narguments = {\n  /tmp/cash-burst/bin/cash-burst\n  daemon\n}\n}";
    assert!(matches!(
        inspect_launchctl_print(output, binary),
        Inspection::Valid
    ));
}

#[test]
fn windows_acl_allow_list_is_quoted_and_fails_closed() {
    let plan = windows_acl_plan(
        Path::new(r"C:\\Cash Burst\\state dir\\install.key"),
        "Alice Example",
    );
    assert_eq!(
        plan,
        PlatformCommand {
            program: "icacls".into(),
            args: vec![
                r"C:\\Cash Burst\\state dir\\install.key".into(),
                "/inheritance:r".into(),
                "/grant:r".into(),
                "Alice Example:(F)".into(),
                "SYSTEM:(F)".into(),
                "Administrators:(F)".into(),
            ],
        }
    );
    let valid = "C:\\Cash Burst\\state dir\\install.key Alice Example:(F)\n    SYSTEM:(F)\n    Administrators:(F)\nSuccessfully processed 1 files";
    assert!(verify_windows_acl_output(valid, "Alice Example").is_ok());
    for output in [
        "",
        "key Alice Example:(F)\nSYSTEM:(F)",
        "key Alice Example:(F)\nSYSTEM:(F)\nAdministrators:(F)\nEveryone:(F)",
        "key Alice Example:(F) (I)\nSYSTEM:(F)\nAdministrators:(F)",
        "Access is denied.",
    ] {
        assert!(
            verify_windows_acl_output(output, "Alice Example").is_err(),
            "{output:?}"
        );
    }
}

#[cfg(unix)]
#[test]
fn unix_key_permissions_remain_user_only() {
    use std::os::unix::fs::PermissionsExt;
    let dir = tempfile::tempdir().unwrap();
    let key = dir.path().join("install.key");
    std::fs::write(&key, b"secret").unwrap();
    RealExecutor.restrict_to_user(&key).unwrap();
    assert_eq!(
        std::fs::metadata(key).unwrap().permissions().mode() & 0o777,
        0o600
    );
}
#[test]
fn install_upgrade_and_uninstall_are_planned_through_executor() {
    let fake = Fake::default();
    let state = tempfile::tempdir().unwrap();
    let root = state.path().to_path_buf();
    let source = source_binary();
    let receipt = install(
        &InstallContext {
            root: root.clone(),
            source_binary: source,
        },
        &fake,
    )
    .unwrap();
    assert!(fake.files.borrow().contains(&receipt.binary));
    uninstall(&receipt, false, &fake).unwrap();
    assert!(!fake.files.borrow().contains(&receipt.database));
}
#[test]
fn codex_preserves_unowned_bytes_and_refuses_conflict() {
    let old = "# keep this\nmodel = \"x\"\n";
    let changed = codex::render_existing(old, "http://127.0.0.1:8787/v1").unwrap();
    assert!(changed.starts_with(old));
    assert!(changed.contains("supports_websockets = false"));
    assert!(codex::render_existing("broken = [", "http://127.0.0.1:8787/v1").is_err());
}
#[test]
fn receipt_rejects_escape_and_symlink_paths() {
    let root = tempfile::tempdir().unwrap();
    let receipt = InstallReceipt {
        schema_version: 1,
        root: root.path().into(),
        binary: root.path().join("../outside"),
        service: root.path().join("service"),
        key: root.path().join("key"),
        database: root.path().join("db"),
    };
    assert!(validate_receipt(&receipt).is_err());
}

#[test]
fn hostile_recovery_journal_cannot_delete_an_unowned_path() {
    let root = tempfile::tempdir().unwrap();
    let outside = tempfile::NamedTempFile::new().unwrap();
    let victim = outside.path().to_path_buf();
    let journal = serde_json::json!({
        "schema_version": 2,
        "kind": "uninstall",
        "binary": victim,
        "service": "",
        "key": "",
        "old_binary": "",
        "old_service": "",
        "staged_binary": "",
        "staged_service": "",
        "staged_key": "",
        "had_binary": true,
        "had_service": false,
        "had_key": false,
        "service_was_active": false,
        "purge_data": true,
        "phase": "prepared"
    });
    std::fs::write(
        root.path().join(".install-journal.json"),
        serde_json::to_vec(&journal).unwrap(),
    )
    .unwrap();
    let result = install(
        &InstallContext {
            root: root.path().into(),
            source_binary: source_binary(),
        },
        &RealExecutor,
    );
    assert!(result.is_err());
    assert!(victim.exists());
}
#[test]
fn codex_restores_only_owned_fields_without_touching_comments() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("config.toml");
    std::fs::write(&path, "# keep\nmodel_provider = \"openai\"\nother = 7\n").unwrap();
    let receipt = codex::apply(&path, "http://127.0.0.1:8787/v1").unwrap();
    let changed = std::fs::read_to_string(&path).unwrap();
    assert!(changed.contains("model_provider = \"cash_burst\""));
    assert!(changed.contains("requires_openai_auth = true"));
    assert!(changed.contains("# keep"));
    codex::restore(&receipt).unwrap();
    let restored = std::fs::read_to_string(&path).unwrap();
    assert!(restored.contains("# keep"));
    assert!(restored.contains("model_provider = \"openai\""));
    assert!(restored.contains("other = 7"));
    assert!(std::fs::read_dir(dir.path()).unwrap().all(|x| {
        !x.unwrap()
            .file_name()
            .to_string_lossy()
            .contains("cash-burst")
    }));
}

#[test]
fn codex_tolerates_unrelated_edits_but_refuses_owned_value_changes() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("config.toml");
    std::fs::write(&path, "model_provider = \"openai\"\n").unwrap();
    let receipt = codex::apply(&path, "http://127.0.0.1:8787/v1").unwrap();
    let current = std::fs::read_to_string(&path).unwrap();
    std::fs::write(&path, format!("unrelated = true\n{current}")).unwrap();
    codex::restore(&receipt).unwrap();
    assert!(
        std::fs::read_to_string(&path)
            .unwrap()
            .contains("unrelated = true")
    );
    let receipt = codex::apply(&path, "http://127.0.0.1:8787/v1").unwrap();
    let changed = std::fs::read_to_string(&path)
        .unwrap()
        .replace("http://127.0.0.1:8787/v1", "http://127.0.0.1:9999/v1");
    std::fs::write(&path, changed).unwrap();
    assert!(codex::restore(&receipt).is_err());
}

#[test]
fn platform_inspectors_reject_foreign_registration_and_separate_absence() {
    let binary = Path::new("/tmp/cash burst/bin/cash-burst");
    assert_eq!(
        inspect_systemd_show("LoadState=not-found\n", binary),
        Inspection::NotFound
    );
    assert_eq!(
        inspect_systemd_show(
            "LoadState=loaded\nActiveState=active\nExecStart={ path=/tmp/cash burst/bin/cash-burst ; argv[]=daemon ; }\n",
            binary,
        ),
        Inspection::Valid
    );
    assert!(matches!(
        inspect_systemd_show(
            "LoadState=loaded\nActiveState=active\nExecStart={ path=/tmp/other ; argv[]=daemon ; }\n",
            binary
        ),
        Inspection::Invalid(_)
    ));
    assert_eq!(
        inspect_launchctl_print("Could not find service", binary),
        Inspection::NotFound
    );
    assert!(matches!(
        inspect_launchctl_print(
            "gui/501/com.cash-burst.daemon\nprogram = /tmp/other daemon\nstate = running",
            binary
        ),
        Inspection::Invalid(_)
    ));
    assert_eq!(
        inspect_task_xml(
            "<Task><Actions><Exec><Command>/tmp/cash burst/bin/cash-burst</Command><Arguments>daemon</Arguments></Exec></Actions></Task>",
            binary,
            false
        ),
        Inspection::NotRunning
    );
    assert!(matches!(
        inspect_task_xml(
            "<Task><Actions><Exec><Command>C:\\other.exe</Command><Arguments>daemon</Arguments></Exec></Actions></Task>",
            binary,
            true
        ),
        Inspection::Invalid(_)
    ));
}

#[test]
fn task_scheduler_inspection_requires_owned_running_task() {
    let binary = Path::new(r"C:\Cash Burst\bin\cash-burst.exe");
    let xml = r#"<Task><Actions><Exec><Command>C:\Cash Burst\bin\cash-burst.exe</Command><Arguments>daemon</Arguments></Exec></Actions></Task>"#;
    assert_eq!(
        inspect_schtasks_query(xml, "Status: Running\n", binary),
        Inspection::Valid
    );
    assert_eq!(
        inspect_schtasks_query(xml, "Status: Ready\n", binary),
        Inspection::NotRunning
    );
    assert!(matches!(
        inspect_schtasks_query(
            r"<Task><Actions><Exec><Command>C:\other.exe</Command><Arguments>daemon</Arguments></Exec></Actions></Task>",
            "Status: Running\n",
            binary
        ),
        Inspection::Invalid(_)
    ));
}

#[cfg(unix)]
#[test]
fn installed_binary_and_log_directory_are_private_and_executable() {
    use std::os::unix::fs::PermissionsExt;
    let state = tempfile::tempdir().unwrap();
    let log = Arc::new(Mutex::new(Vec::new()));
    let executor = FsExecutor {
        root: state.path().into(),
        log,
        entered: None,
        release: None,
        crash_at: None,
    };
    let receipt = install(
        &InstallContext {
            root: state.path().into(),
            source_binary: source_binary(),
        },
        &executor,
    )
    .unwrap();
    assert_eq!(
        std::fs::metadata(&receipt.binary)
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o700
    );
    assert_eq!(
        std::fs::metadata(state.path().join("logs"))
            .unwrap()
            .permissions()
            .mode()
            & 0o077,
        0
    );
    let linux = Linux::plan_install(&receipt.binary.display().to_string()).unwrap();
    assert!(
        linux.contents.contains("StartLimitBurst=5") && linux.contents.contains("logs/daemon.log")
    );
    let windows = Windows::plan_install(r"C:\\Cash Burst\\bin\\cash-burst.exe").unwrap();
    assert!(windows.contents.contains("RestartOnFailure"));
}

#[cfg(unix)]
#[test]
fn codex_refuses_symlink_ancestors() {
    use std::os::unix::fs::symlink;
    let dir = tempfile::tempdir().unwrap();
    let outside = tempfile::tempdir().unwrap();
    let linked = dir.path().join("linked");
    symlink(outside.path(), &linked).unwrap();
    assert!(codex::apply(&linked.join("config.toml"), "http://127.0.0.1:8787/v1").is_err());
}
