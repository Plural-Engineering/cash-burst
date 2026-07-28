use super::{ServiceManager, ServicePlan};
pub struct Linux;
impl ServiceManager for Linux {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        if binary.contains('\n') {
            return Err("binary path contains newline".into());
        }
        Ok(ServicePlan {
            file_name: "cash-burst.service".into(),
            contents: format!(
                "[Unit]\nDescription=Cash Burst local checkpoint proxy\n[Service]\nExecStart={} daemon\nRestart=on-failure\nRestartSec=5\nNoNewPrivileges=true\nPrivateTmp=true\n[Install]\nWantedBy=default.target\n",
                quote(binary)
            ),
            commands: vec![
                "systemctl --user daemon-reload".into(),
                "systemctl --user enable --now cash-burst.service".into(),
            ],
        })
    }
}
fn quote(s: &str) -> String {
    format!("\"{}\"", s.replace('\\', "\\\\").replace('"', "\\\""))
}
