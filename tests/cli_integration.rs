use std::process::Command;
use std::{
    io::{Read, Write},
    net::TcpListener,
    path::PathBuf,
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

#[cfg(unix)]
struct IsolatedCli {
    root: tempfile::TempDir,
    home: PathBuf,
    codex: PathBuf,
    state: PathBuf,
    xdg_config: PathBuf,
    fake_bin: PathBuf,
    listen: String,
}

#[cfg(unix)]
impl IsolatedCli {
    fn new() -> Self {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("home");
        let codex = root.path().join("codex");
        let state = root.path().join("state");
        let xdg_config = root.path().join("xdg-config");
        let fake_bin = root.path().join("bin");
        std::fs::create_dir_all(&fake_bin).unwrap();
        let port = TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap()
            .port();

        let write_program = |name: &str, body: &str| {
            let path = fake_bin.join(name);
            std::fs::write(&path, body).unwrap();
            let mut permissions = std::fs::metadata(&path).unwrap().permissions();
            permissions.set_mode(0o755);
            std::fs::set_permissions(path, permissions).unwrap();
        };
        #[cfg(target_os = "macos")]
        {
            write_program("id", "#!/bin/sh\n[ \"$1\" = -u ] && echo 501\n");
            write_program(
                "launchctl",
                "#!/bin/sh\nif [ \"$1\" = print ]; then echo 'Could not find service'; fi\n",
            );
        }
        #[cfg(not(target_os = "macos"))]
        write_program(
            "systemctl",
            "#!/bin/sh\nif [ \"$2\" = show ]; then echo LoadState=not-found; fi\n",
        );

        Self {
            root,
            home,
            codex,
            state,
            xdg_config,
            fake_bin,
            listen: format!("127.0.0.1:{port}"),
        }
    }

    fn config(&self) -> PathBuf {
        self.codex.join("config.toml")
    }

    fn service(&self) -> PathBuf {
        #[cfg(target_os = "macos")]
        {
            self.home
                .join("Library/LaunchAgents/com.cash-burst.daemon.plist")
        }
        #[cfg(not(target_os = "macos"))]
        {
            self.xdg_config.join("systemd/user/cash-burst.service")
        }
    }

    fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_cash-burst"));
        command
            .args(args)
            .env_clear()
            .env("HOME", &self.home)
            .env("CODEX_HOME", &self.codex)
            .env("CASH_BURST_STATE_DIR", &self.state)
            .env("CASH_BURST_LISTEN", &self.listen)
            .env("XDG_CONFIG_HOME", &self.xdg_config)
            .env("XDG_STATE_HOME", self.root.path().join("xdg-state"))
            .env("PATH", &self.fake_bin);
        if let Some(profile) = std::env::var_os("LLVM_PROFILE_FILE") {
            command.env("LLVM_PROFILE_FILE", profile);
        }
        command
    }

    fn output(&self, args: &[&str]) -> std::process::Output {
        self.command(args).output().unwrap()
    }
}

#[cfg(unix)]
fn json(output: &std::process::Output) -> serde_json::Value {
    let bytes = if output.stdout.is_empty() {
        &output.stderr
    } else {
        &output.stdout
    };
    serde_json::from_slice(bytes).unwrap()
}

#[cfg(unix)]
#[test]
fn isolated_cli_lifecycle_owns_and_restores_codex_config() {
    let fixture = IsolatedCli::new();
    let original = "model_provider = \"openai\"\n\n[model_providers.openai]\nname = \"OpenAI\"\n";
    std::fs::create_dir_all(&fixture.codex).unwrap();
    std::fs::write(fixture.config(), original).unwrap();

    let installed = fixture.output(&["--json", "install", "--client", "codex"]);
    assert!(installed.status.success());
    assert_eq!(json(&installed)["installed"], true);
    let owned = std::fs::read_to_string(fixture.config()).unwrap();
    assert!(owned.contains("model_provider = \"cash_burst\""));
    assert!(owned.contains("[model_providers.cash_burst]"));
    assert!(fixture.state.join("bin/cash-burst").is_file());
    assert!(fixture.state.join("install.key").is_file());
    assert!(fixture.service().is_file());

    // Simulate the pre-upgrade Codex configuration after a package update;
    // the second install exercises replacement of the existing service files.
    std::fs::write(fixture.config(), original).unwrap();
    for backup in std::fs::read_dir(&fixture.codex).unwrap() {
        let backup = backup.unwrap().path();
        if backup
            .file_name()
            .is_some_and(|name| name.to_string_lossy().contains(".cash-burst."))
        {
            std::fs::remove_file(backup).unwrap();
        }
    }
    let upgraded = fixture.output(&["--json", "install", "--client", "codex"]);
    assert!(upgraded.status.success());
    assert_eq!(json(&upgraded)["installed"], true);

    let stats = fixture.output(&["--json", "stats"]);
    assert!(stats.status.success());
    assert_eq!(json(&stats)["event_count"], 0);
    let sessions = fixture.output(&["stats", "sessions"]);
    assert!(sessions.status.success());
    assert!(sessions.stdout.is_empty());

    let status = fixture.output(&["--json", "status"]);
    assert_eq!(status.status.code(), Some(4));
    assert_eq!(json(&status)["loopback_healthy"], false);
    let doctor = fixture.output(&["--json", "doctor"]);
    assert_eq!(doctor.status.code(), Some(4));
    assert_eq!(json(&doctor)["healthy"], false);

    let uninstalled = fixture.output(&["--json", "uninstall"]);
    assert!(uninstalled.status.success());
    assert_eq!(json(&uninstalled)["installed"], false);
    assert_eq!(std::fs::read_to_string(fixture.config()).unwrap(), original);
    assert!(!fixture.state.join("bin/cash-burst").exists());
    assert!(!fixture.state.join("install.key").exists());
    assert!(!fixture.service().exists());

    let repeated = fixture.output(&["--json", "uninstall"]);
    assert_eq!(repeated.status.code(), Some(3));
    assert_eq!(json(&repeated)["installed"], false);
}
