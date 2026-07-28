//! Cancellable idle work. Aborting a task is safe because callbacks must validate generation.
use std::{collections::HashMap, future::Future, sync::Arc, time::Duration};
use tokio::{sync::Mutex, task::JoinHandle};

#[derive(Default, Clone)]
pub struct Scheduler {
    tasks: Arc<Mutex<HashMap<String, JoinHandle<()>>>>,
}
impl Scheduler {
    pub async fn schedule<F, Fut>(&self, key: String, generation: u64, after: Duration, callback: F)
    where
        F: FnOnce(u64) -> Fut + Send + 'static,
        Fut: Future<Output = ()> + Send + 'static,
    {
        if let Some(old) = self.tasks.lock().await.remove(&key) {
            old.abort();
        }
        let tasks = self.tasks.clone();
        let id = key.clone();
        let task = tokio::spawn(async move {
            tokio::time::sleep(after).await;
            callback(generation).await;
            tasks.lock().await.remove(&id);
        });
        self.tasks.lock().await.insert(key, task);
    }
    pub async fn cancel(&self, key: &str) {
        if let Some(task) = self.tasks.lock().await.remove(key) {
            task.abort();
        }
    }
    pub async fn cancel_all(&self) {
        for (_, task) in self.tasks.lock().await.drain() {
            task.abort();
        }
    }
}
