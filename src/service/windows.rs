use super::{ServiceManager, ServicePlan};
pub struct Windows;
impl ServiceManager for Windows {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        Ok(ServicePlan {
            file_name: "cash-burst.xml".into(),
            contents: format!(
                "<?xml version=\"1.0\" encoding=\"UTF-16\"?><Task version=\"1.4\"><Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers><Principals><Principal id=\"Author\"><RunLevel>LeastPrivilege</RunLevel></Principal></Principals><Settings><RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure></Settings><Actions Context=\"Author\"><Exec><Command>{}</Command><Arguments>daemon</Arguments></Exec></Actions></Task>",
                xml(binary)
            ),
            commands: vec!["schtasks /Create /TN CashBurst /XML cash-burst.xml /F".into()],
        })
    }
}
fn xml(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}
