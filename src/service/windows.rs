use super::{ServiceManager, ServicePlan};
pub struct Windows;
impl ServiceManager for Windows {
    fn plan_install(binary: &str) -> Result<ServicePlan, String> {
        Ok(ServicePlan {
            file_name: "cash-burst.xml".into(),
            contents: format!(
                "<Task><Actions><Exec><Command>{binary}</Command><Arguments>daemon</Arguments></Exec></Actions></Task>"
            ),
            commands: vec!["schtasks /Create /TN CashBurst".into()],
        })
    }
}
