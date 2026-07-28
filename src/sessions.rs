use std::{collections::HashMap, sync::Arc};
use tokio::sync::Mutex;
#[derive(Default, Clone)]
pub struct SessionRegistry(Arc<Mutex<HashMap<String, Session>>>);
#[derive(Default)]
struct Session {
    generation: u64,
    active: bool,
}
pub struct GenerationGuard {
    registry: SessionRegistry,
    id: String,
    pub generation: u64,
}
impl SessionRegistry {
    pub fn begin(&self, id: String) -> GenerationGuard {
        let registry = self.clone();
        let mut map = registry.0.blocking_lock();
        let s = map.entry(id.clone()).or_default();
        s.generation += 1;
        s.active = true;
        let generation = s.generation;
        drop(map);
        GenerationGuard {
            registry,
            id,
            generation,
        }
    }
    pub async fn current(&self, id: &str) -> Option<u64> {
        self.0.lock().await.get(id).map(|s| s.generation)
    }
    pub async fn idle_at(&self, id: &str, g: u64) -> bool {
        self.0
            .lock()
            .await
            .get(id)
            .is_some_and(|s| s.generation == g && !s.active)
    }
}
impl Drop for GenerationGuard {
    fn drop(&mut self) {
        let registry = self.registry.clone();
        let id = self.id.clone();
        let generation = self.generation;
        tokio::spawn(async move {
            if let Some(s) = registry.0.lock().await.get_mut(&id) {
                if s.generation == generation {
                    s.active = false
                }
            }
        });
    }
}
