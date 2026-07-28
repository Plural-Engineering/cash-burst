use super::{ServiceManager, ServicePlan};
pub struct Macos;
impl ServiceManager for Macos {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        Ok(ServicePlan {
            file_name: "com.cash-burst.daemon.plist".into(),
            contents: format!(
                "<plist><key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ProgramArguments</key><array><string>{binary}</string><string>daemon</string></array><key>StandardOutPath</key><string>/tmp/cash-burst.out</string><key>StandardErrorPath</key><string>/tmp/cash-burst.err</string></plist>"
            ),
            commands: vec!["launchctl bootstrap gui/$UID".into()],
        })
    }
}
