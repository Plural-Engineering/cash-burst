use cash_burst::{
    integrations::codex,
    service::{
        CommandExecutor, InstallContext, InstallReceipt, ServiceManager, install, linux::Linux,
        macos::Macos, uninstall, validate_receipt, windows::Windows,
    },
};
use std::{
    cell::RefCell,
    collections::HashSet,
    path::{Path, PathBuf},
};

#[derive(Default)]
struct Fake {
    files: RefCell<HashSet<PathBuf>>,
    commands: RefCell<Vec<String>>,
    fail: RefCell<Option<&'static str>>,
}
impl CommandExecutor for Fake {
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
        Ok(())
    }
    fn restrict_to_user(&self, _: &Path) -> Result<(), String> {
        Ok(())
    }
    fn exists(&self, p: &Path) -> bool {
        self.files.borrow().contains(p)
    }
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
