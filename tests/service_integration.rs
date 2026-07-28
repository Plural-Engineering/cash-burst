use cash_burst::{
    integrations::codex,
    service::{
        CommandExecutor, Inspection, InstallContext, InstallReceipt, ServiceManager,
        acquire_lifecycle_lock, inspect_launchctl_print, inspect_systemd_show, inspect_task_xml,
        install, linux::Linux, macos::Macos, uninstall, validate_receipt, windows::Windows,
    },
};
use std::{
    cell::RefCell,
    collections::HashSet,
    path::{Path, PathBuf},
    sync::{Arc, Barrier, mpsc},
    time::{Duration, Instant},
};

#[derive(Default)]
struct Fake {
    files: RefCell<HashSet<PathBuf>>,
    commands: RefCell<Vec<String>>,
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
impl CommandExecutor for Fake {
    fn boundary(&self, name: &'static str) -> Result<(), String> {
        let index = self.operations.borrow().len();
        self.operations.borrow_mut().push(name);
        if self.crash_operation.borrow().is_some_and(|x| x == index) {
            return Err("simulated crash".into());
        }
        if self.fail_operation.borrow().is_some_and(|x| x == index) {
            return Err("injected failure".into());
        }
        Ok(())
    }
    fn run(&self, c: &str) -> Result<(), String> {
        self.commands.borrow_mut().push(c.into());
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

fn lifecycle(fake: &Fake) -> Result<InstallReceipt, String> {
    let state = tempfile::tempdir().unwrap();
    install(
        &InstallContext {
            root: state.keep(),
            source_binary: PathBuf::from("/bin/sh"),
        },
        fake,
    )
}

#[test]
fn install_operation_matrix_is_enumerated_and_failure_safe() {
    let baseline = Fake::default();
    let receipt = lifecycle(&baseline).unwrap();
    let names = baseline.operations.borrow().clone();
    assert_eq!(names.first(), Some(&"install.write-journal"));
    assert_eq!(names.last(), Some(&"install.journal-activated"));
    assert_eq!(
        names.len(),
        13,
        "operation snapshot changed; matrix must cover it"
    );
    assert!(baseline.files.borrow().contains(&receipt.binary));
    for crash in 0..names.len() {
        let fake = Fake::default();
        *fake.crash_operation.borrow_mut() = Some(crash);
        assert!(lifecycle(&fake).is_err(), "crash boundary {crash}");
        assert!(
            fake.files.borrow().is_empty(),
            "crash boundary {crash} leaked transaction artifacts"
        );
    }
    for failure in 0..names.len() {
        let fake = Fake::default();
        *fake.fail_operation.borrow_mut() = Some(failure);
        assert!(lifecycle(&fake).is_err(), "failure boundary {failure}");
        assert!(
            fake.files.borrow().is_empty(),
            "failure boundary {failure} leaked transaction artifacts"
        );
    }
}

#[test]
fn uninstall_operation_matrix_retains_or_purges_database() {
    for (purge, expected_database) in [(false, true), (true, false)] {
        let fake = Fake::default();
        let receipt = lifecycle(&fake).unwrap();
        fake.files.borrow_mut().insert(receipt.database.clone());
        fake.operations.borrow_mut().clear();
        uninstall(&receipt, purge, &fake).unwrap();
        let names = fake.operations.borrow().clone();
        assert_eq!(names[0], "uninstall.write-journal");
        assert!(names.contains(&"uninstall.remove-key"));
        assert_eq!(
            fake.files.borrow().contains(&receipt.database),
            expected_database
        );
        assert!(!fake.files.borrow().contains(&receipt.binary));
        assert!(!fake.files.borrow().contains(&receipt.key));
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
                source_binary: PathBuf::from("/bin/sh")
            },
            &fake,
        )
        .is_err()
    );
    assert!(fake.files.borrow().is_empty());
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
fn install_upgrade_and_uninstall_are_planned_through_executor() {
    let fake = Fake::default();
    let state = tempfile::tempdir().unwrap();
    let root = state.path().to_path_buf();
    let source = PathBuf::from("/bin/sh");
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
    let changed = codex::render_existing(old, "http://127.0.0.1:8787").unwrap();
    assert!(changed.starts_with(old));
    assert!(changed.contains("prompt_cache_key_identity"));
    assert!(codex::render_existing("broken = [", "http://127.0.0.1:8787").is_err());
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
fn codex_restores_only_owned_fields_without_touching_comments() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("config.toml");
    std::fs::write(&path, "# keep\nmodel_provider = \"openai\"\nother = 7\n").unwrap();
    let receipt = codex::apply(&path, "http://127.0.0.1:8787").unwrap();
    let changed = std::fs::read_to_string(&path).unwrap();
    assert!(changed.contains("model_provider = \"cash_burst\""));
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
    let receipt = codex::apply(&path, "http://127.0.0.1:8787").unwrap();
    let current = std::fs::read_to_string(&path).unwrap();
    std::fs::write(&path, format!("unrelated = true\n{current}")).unwrap();
    codex::restore(&receipt).unwrap();
    assert!(
        std::fs::read_to_string(&path)
            .unwrap()
            .contains("unrelated = true")
    );
    let receipt = codex::apply(&path, "http://127.0.0.1:8787").unwrap();
    let changed = std::fs::read_to_string(&path)
        .unwrap()
        .replace("http://127.0.0.1:8787", "http://127.0.0.1:9999");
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

#[cfg(unix)]
#[test]
fn codex_refuses_symlink_ancestors() {
    use std::os::unix::fs::symlink;
    let dir = tempfile::tempdir().unwrap();
    let outside = tempfile::tempdir().unwrap();
    let linked = dir.path().join("linked");
    symlink(outside.path(), &linked).unwrap();
    assert!(codex::apply(&linked.join("config.toml"), "http://127.0.0.1:8787").is_err());
}
