use cash_burst::{
    integrations::codex,
    service::{
        CommandExecutor, InstallContext, ServiceManager, install, linux::Linux, macos::Macos,
        uninstall, windows::Windows,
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
        Windows::plan_install("a&b")
            .unwrap()
            .contents
            .contains("&amp;")
    );
}
#[test]
fn install_upgrade_and_uninstall_are_planned_through_executor() {
    let fake = Fake::default();
    let root = PathBuf::from("/tmp/cash burst test");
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
