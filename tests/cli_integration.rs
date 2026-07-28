use std::process::Command;
#[test]
fn help_and_doctor_json_work() {
    let bin = env!("CARGO_BIN_EXE_cash-burst");
    assert!(Command::new(bin).arg("--help").status().unwrap().success());
    let x = Command::new(bin)
        .args(["doctor", "--json"])
        .output()
        .unwrap();
    assert!(x.status.success());
    assert!(serde_json::from_slice::<serde_json::Value>(&x.stdout).is_ok());
}
