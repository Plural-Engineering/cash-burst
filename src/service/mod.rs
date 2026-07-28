pub mod linux;
pub mod macos;
pub mod windows;
#[derive(Debug, Clone)]
pub struct ServicePlan {
    pub file_name: String,
    pub contents: String,
    pub commands: Vec<String>,
}
pub trait ServiceManager {
    fn plan_install(binary: &str) -> Result<ServicePlan, String>;
}
pub trait CommandExecutor {
    fn run(&self, command: &str) -> Result<(), String>;
}
