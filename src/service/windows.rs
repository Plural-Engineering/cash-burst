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
        let state = std::path::Path::new(binary)
            .parent()
            .and_then(|p| p.parent())
            .unwrap_or_else(|| std::path::Path::new("."));
        let log = state.join("logs/daemon.log");
        // Task Scheduler has no stdout redirection for a direct Exec action.
        // Invoke cmd explicitly so both streams are retained under the same
        // user-only state directory created before registration.
        let command = "cmd.exe";
        let arguments = format!(
            "/d /c \"\\\"{}\\\" daemon >> \\\"{}\\\" 2>&1\"",
            binary,
            log.display()
        );
        Ok(ServicePlan {
            file_name: "cash-burst-task.xml".into(),
            contents: format!(
                "<?xml version=\"1.0\" encoding=\"UTF-16\"?><Task version=\"1.4\" xmlns=\"http://schemas.microsoft.com/windows/2004/02/mit/task\"><Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers><Principals><Principal id=\"Author\"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals><Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><StartWhenAvailable>true</StartWhenAvailable><RestartOnFailure><Interval>PT1M</Interval><Count>5</Count></RestartOnFailure></Settings><Actions Context=\"Author\"><Exec><Command>{}</Command><Arguments>{}</Arguments></Exec></Actions></Task>",
                command,
                xml(&arguments)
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
