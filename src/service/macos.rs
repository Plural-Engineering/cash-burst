use super::{ServiceManager, ServicePlan};
pub struct Macos;
impl ServiceManager for Macos {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        Ok(ServicePlan {
            file_name: "com.cash-burst.daemon.plist".into(),
            contents: format!(
                "<?xml version=\"1.0\"?><!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\"><plist version=\"1.0\"><dict><key>Label</key><string>com.cash-burst.daemon</string><key>ProgramArguments</key><array><string>{}</string><string>daemon</string></array><key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>StandardOutPath</key><string>/tmp/cash-burst.out</string><key>StandardErrorPath</key><string>/tmp/cash-burst.err</string></dict></plist>",
                xml(binary)
            ),
            commands: vec!["launchctl bootstrap gui/$UID".into()],
        })
    }
}
fn xml(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}
