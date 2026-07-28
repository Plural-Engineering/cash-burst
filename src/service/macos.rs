use super::{ServiceManager, ServicePlan};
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
                "<?xml version=\"1.0\"?><!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\"><plist version=\"1.0\"><dict><key>Label</key><string>com.cash-burst.daemon</string><key>ProgramArguments</key><array><string>{}</string><string>daemon</string></array><key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>StandardOutPath</key><string>{}</string><key>StandardErrorPath</key><string>{}</string></dict></plist>",
                xml(binary),
                xml(&log.to_string_lossy()),
                xml(&log.to_string_lossy())
            ),
            // `__SERVICE_PATH__` is replaced only after the plist has been atomically
            // installed in ~/Library/LaunchAgents.  bootstrap requires both operands.
            commands: vec![
                "launchctl bootstrap gui/$(id -u) '__SERVICE_PATH__'".into(),
                "launchctl kickstart -k gui/$(id -u)/com.cash-burst.daemon".into(),
            ],
        })
    }
}
fn xml(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}
