use super::{ServiceManager, ServicePlan};
pub struct Linux;
impl ServiceManager for Linux {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        Ok(ServicePlan {
            file_name: "cash-burst.service".into(),
            contents: format!(
                "[Unit]\nDescription=Cash Burst\n[Service]\nExecStart={binary} daemon\nRestart=on-failure\nRestartSec=5\nNoNewPrivileges=true\n[Install]\nWantedBy=default.target"
            ),
            commands: vec!["systemctl --user enable --now cash-burst".into()],
        })
    }
}
