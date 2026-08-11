pub mod codex;
#[derive(Debug, Clone)]
pub struct IntegrationPlan {
    pub changed_paths: Vec<String>,
    pub reversible: bool,
}
