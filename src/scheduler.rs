use std::{collections::HashMap, sync::Arc, time::Duration};
use tokio::{sync::Mutex, task::JoinHandle};
#[derive(Default, Clone)]
pub struct Scheduler {
    tasks: Arc<Mutex<HashMap<String, JoinHandle<()>>>>,
}
impl Scheduler {
    pub async fn schedule<F>(&self, key: String, generation: u64, after: Duration, callback: F)
    where
        F: FnOnce(u64) + Send + 'static,
    {
        if let Some(old) = self.tasks.lock().await.remove(&key) {
            old.abort()
        }
        let tasks = self.tasks.clone();
        let id = key.clone();
        let h = tokio::spawn(async move {
            tokio::time::sleep(after).await;
            callback(generation);
            tasks.lock().await.remove(&id);
        });
        self.tasks.lock().await.insert(key, h);
    }
    pub async fn cancel(&self, key: &str) {
        if let Some(h) = self.tasks.lock().await.remove(key) {
            h.abort()
        }
    }
}
