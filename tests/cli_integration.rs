use std::process::Command;
#[test]
fn help_and_doctor_json_work() {
    let bin = env!("CARGO_BIN_EXE_cash-burst");
    assert!(Command::new(bin).arg("--help").status().unwrap().success());
    let x = Command::new(bin)
        .args(["doctor", "--json"])
        .output()
        .unwrap();
    assert_eq!(x.status.code(), Some(4));
    assert!(serde_json::from_slice::<serde_json::Value>(&x.stdout).is_ok());
    assert!(x.stderr.is_empty());
}
#[test]
fn invalid_stats_filter_is_a_usage_error() {
    let bin = env!("CARGO_BIN_EXE_cash-burst");
    let x = Command::new(bin)
        .args(["stats", "--since", "nope", "--json"])
        .output()
        .unwrap();
    assert_eq!(x.status.code(), Some(2));
    assert!(x.stdout.is_empty());
    assert!(serde_json::from_slice::<serde_json::Value>(&x.stderr).is_ok());
}
