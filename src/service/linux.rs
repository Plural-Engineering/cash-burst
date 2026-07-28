use super::{PlatformCommand, ServiceManager, ServicePlan};
pub struct Linux;
impl ServiceManager for Linux {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        if binary.contains('\n') {
            return Err("binary path contains newline".into());
        }
        let state = std::path::Path::new(binary)
            .parent()
            .and_then(|p| p.parent())
            .unwrap_or_else(|| std::path::Path::new("."));
        let log = state.join("logs/daemon.log");
        Ok(ServicePlan {
            file_name: "cash-burst.service".into(),
            contents: format!(
                "[Unit]\nDescription=Cash Burst local checkpoint proxy\n[Service]\nExecStart={} daemon\nRestart=on-failure\nRestartSec=5\nStartLimitIntervalSec=300\nStartLimitBurst=5\nStandardOutput=append:{}\nStandardError=append:{}\nNoNewPrivileges=true\nPrivateTmp=true\n[Install]\nWantedBy=default.target\n",
                quote(binary),
                quote(&log.to_string_lossy()),
                quote(&log.to_string_lossy())
            ),
            commands: vec![
                PlatformCommand {
                    program: "systemctl".into(),
                    args: vec!["--user".into(), "daemon-reload".into()],
                },
                PlatformCommand {
                    program: "systemctl".into(),
                    args: vec![
                        "--user".into(),
                        "enable".into(),
                        "--now".into(),
                        "cash-burst.service".into(),
                    ],
                },
            ],
        })
    }
}
fn quote(s: &str) -> String {
    format!("\"{}\"", s.replace('\\', "\\\\").replace('"', "\\\""))
}
