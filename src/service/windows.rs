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
            file_name: "cash-burst-task.xml".into(),
            contents: format!(
                "<?xml version=\"1.0\" encoding=\"UTF-16\"?><Task version=\"1.4\" xmlns=\"http://schemas.microsoft.com/windows/2004/02/mit/task\"><Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers><Principals><Principal id=\"Author\"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals><Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><StartWhenAvailable>true</StartWhenAvailable></Settings><Actions Context=\"Author\"><Exec><Command>{}</Command><Arguments>daemon</Arguments></Exec></Actions></Task>",
                xml(binary)
            ),
            commands: vec![
                "schtasks.exe /Create /TN \"CashBurst\" /XML \"__SERVICE_PATH__\" /F".into(),
                "schtasks.exe /Run /TN \"CashBurst\"".into(),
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
