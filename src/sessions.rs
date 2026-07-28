use std::collections::HashMap;
use std::sync::{Arc, Mutex};
#[derive(Default, Clone)]
pub struct SessionRegistry(Arc<Mutex<HashMap<String, u64>>>);
impl SessionRegistry {
    pub fn begin(&self, id: &str) -> Result<u64, String> {
        let mut state = self.0.lock().map_err(|_| "session lock poisoned")?;
        let generation = state.entry(id.into()).and_modify(|g| *g += 1).or_insert(1);
        Ok(*generation)
    }
    pub fn current(&self, id: &str) -> Option<u64> {
        self.0.lock().ok()?.get(id).copied()
    }
}
