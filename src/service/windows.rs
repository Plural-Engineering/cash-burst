use super::{ServiceManager, ServicePlan};
pub struct Windows;
impl ServiceManager for Windows {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        if !(std::path::Path::new(binary).is_absolute()
            || (binary.len() >= 3
                && binary.as_bytes()[1] == b':'
                && matches!(binary.as_bytes()[2], b'\\' | b'/')))
        {
            return Err("Windows service binary path must be absolute".into());
        }
        // SCM is the discovery mechanism on Windows; there is deliberately no
        // relative Task Scheduler XML artifact to go stale.
        Ok(ServicePlan {
            file_name: "cash-burst.scm".into(),
            contents: String::new(),
            commands: vec![
                format!(
                    "sc.exe create CashBurst binPath= \\\"{} daemon\\\" start= auto",
                    cmd(binary)
                ),
                "sc.exe start CashBurst".into(),
            ],
        })
    }
}
fn cmd(s: &str) -> String {
    s.replace('"', "\\\"")
}
