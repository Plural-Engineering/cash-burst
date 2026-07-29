use super::{PlatformCommand, ServiceManager, ServicePlan};
pub struct Macos;
impl ServiceManager for Macos {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        let state = std::path::Path::new(binary)
            .parent()
            .and_then(|p| p.parent())
            .unwrap_or_else(|| std::path::Path::new("."));
        let log = state.join("logs/daemon.log");
        Ok(ServicePlan {
            file_name: "com.cash-burst.daemon.plist".into(),
            contents: format!(
                "<?xml version=\"1.0\"?><!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\"><plist version=\"1.0\"><dict><key>Label</key><string>com.cash-burst.daemon</string><key>ProgramArguments</key><array><string>{}</string><string>daemon</string></array><key>EnvironmentVariables</key><dict><key>CASH_BURST_STATE_DIR</key><string>{}</string></dict><key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>StandardOutPath</key><string>{}</string><key>StandardErrorPath</key><string>{}</string></dict></plist>",
                xml(binary),
                xml(&state.to_string_lossy()),
                xml(&log.to_string_lossy()),
                xml(&log.to_string_lossy())
            ),
            // `__SERVICE_PATH__` is replaced only after the plist has been atomically
            // installed in ~/Library/LaunchAgents.  bootstrap requires both operands.
            commands: vec![
                PlatformCommand {
                    program: "launchctl".into(),
                    args: vec![
                        "bootstrap".into(),
                        format!("gui/{}", current_uid()?),
                        "__SERVICE_PATH__".into(),
                    ],
                },
                PlatformCommand {
                    program: "launchctl".into(),
                    args: vec![
                        "kickstart".into(),
                        "-k".into(),
                        format!("gui/{}/com.cash-burst.daemon", current_uid()?),
                    ],
                },
            ],
        })
    }
}
fn current_uid() -> Result<String, String> {
    let out = std::process::Command::new("id")
        .arg("-u")
        .output()
        .map_err(|_| "unable to determine GUI user domain")?;
    if !out.status.success() {
        return Err("unable to determine GUI user domain".into());
    }
    let uid = String::from_utf8_lossy(&out.stdout).trim().to_owned();
    (!uid.is_empty() && uid.chars().all(|x| x.is_ascii_digit()))
        .then_some(uid)
        .ok_or_else(|| "unable to determine GUI user domain".into())
}
fn xml(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}
