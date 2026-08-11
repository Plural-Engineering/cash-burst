use super::{PlatformCommand, ServiceManager, ServicePlan};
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
        reject_control(binary)?;
        let command = binary;
        let arguments = "daemon";
        Ok(ServicePlan {
            file_name: "cash-burst-task.xml".into(),
            contents: format!(
                "<?xml version=\"1.0\" encoding=\"UTF-16\"?><Task version=\"1.4\" xmlns=\"http://schemas.microsoft.com/windows/2004/02/mit/task\"><Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers><Principals><Principal id=\"Author\"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals><Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><StartWhenAvailable>true</StartWhenAvailable><RestartOnFailure><Interval>PT1M</Interval><Count>5</Count></RestartOnFailure></Settings><Actions Context=\"Author\"><Exec><Command>{}</Command><Arguments>{}</Arguments></Exec></Actions></Task>",
                xml(command),
                xml(arguments)
            ),
            commands: vec![
                PlatformCommand {
                    program: "schtasks.exe".into(),
                    args: vec![
                        "/Create".into(),
                        "/TN".into(),
                        "CashBurst".into(),
                        "/XML".into(),
                        "__SERVICE_PATH__".into(),
                        "/F".into(),
                    ],
                },
                PlatformCommand {
                    program: "schtasks.exe".into(),
                    args: vec!["/Run".into(), "/TN".into(), "CashBurst".into()],
                },
            ],
        })
    }
}
fn reject_control(value: &str) -> Result<(), String> {
    if value.contains('\0') || value.contains('\n') || value.contains('\r') {
        Err("Windows service binary path contains control characters".into())
    } else {
        Ok(())
    }
}
fn xml(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}
