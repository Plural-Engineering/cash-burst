use cash_burst::service::{ServiceManager, linux::Linux, macos::Macos, windows::Windows};
#[test]
fn plans_are_restartable() {
    assert!(
        Macos::plan_install("/a")
            .unwrap()
            .contents
            .contains("RunAtLoad")
    );
    assert!(
        Linux::plan_install("/a")
            .unwrap()
            .contents
            .contains("Restart")
    );
    assert!(Windows::plan_install("a&b").is_ok());
}
