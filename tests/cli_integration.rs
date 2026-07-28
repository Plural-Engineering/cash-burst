use std::process::Command;
use std::{
    io::{Read, Write},
    net::TcpListener,
    time::Duration,
};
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

#[test]
fn daemon_serves_loopback_health_until_stopped() {
    let state = tempfile::tempdir().unwrap();
    std::fs::write(state.path().join("install.key"), [9u8; 32]).unwrap();
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let mut child = Command::new(env!("CARGO_BIN_EXE_cash-burst"))
        .arg("daemon")
        .env("CASH_BURST_STATE_DIR", state.path())
        .env("CASH_BURST_LISTEN", format!("127.0.0.1:{port}"))
        .spawn()
        .unwrap();
    let mut response = String::new();
    for _ in 0..100 {
        if let Ok(mut stream) = std::net::TcpStream::connect(("127.0.0.1", port)) {
            stream
                .write_all(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                .unwrap();
            let mut candidate = String::new();
            let _ = stream.read_to_string(&mut candidate);
            if candidate.starts_with("HTTP/") {
                response = candidate;
                break;
            }
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    #[cfg(unix)]
    {
        assert!(
            Command::new("kill")
                .args(["-INT", &child.id().to_string()])
                .status()
                .unwrap()
                .success()
        );
        assert!(child.wait().unwrap().success());
    }
    #[cfg(not(unix))]
    {
        child.kill().unwrap();
        let _ = child.wait();
    }
    assert!(response.starts_with("HTTP/1.1 200"));
    assert!(response.contains("\"persistence\":true"));
}
