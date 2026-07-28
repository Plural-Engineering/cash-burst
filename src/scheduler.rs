//! Cancellable idle work. Aborting a task is safe because callbacks must validate generation.
use std::sync::atomic::{AtomicU64, Ordering};
type Tasks = HashMap<String, (u64, JoinHandle<()>)>;
use std::{collections::HashMap, future::Future, sync::Arc, time::Duration};
use tokio::{sync::Mutex, task::JoinHandle};

#[derive(Default, Clone)]
pub struct Scheduler {
    tasks: Arc<Mutex<Tasks>>,
    next: Arc<AtomicU64>,
}
impl Scheduler {
    pub async fn schedule<F, Fut>(&self, key: String, generation: u64, after: Duration, callback: F)
    where
        F: FnOnce(u64) -> Fut + Send + 'static,
        Fut: Future<Output = ()> + Send + 'static,
    {
        let identity = self.next.fetch_add(1, Ordering::Relaxed);
        if let Some((_, old)) = self.tasks.lock().await.remove(&key) {
            old.abort();
        }
        let tasks = self.tasks.clone();
        let id = key.clone();
        let task = tokio::spawn(async move {
            tokio::time::sleep(after).await;
            callback(generation).await;
            let mut tasks = tasks.lock().await;
            if tasks
                .get(&id)
                .is_some_and(|(current, _)| *current == identity)
            {
                tasks.remove(&id);
            }
        });
        self.tasks.lock().await.insert(key, (identity, task));
    }
    pub async fn cancel(&self, key: &str) {
        if let Some((_, task)) = self.tasks.lock().await.remove(key) {
            task.abort();
        }
    }
    pub async fn cancel_all(&self) {
        for (_, (_, task)) in self.tasks.lock().await.drain() {
            task.abort();
        }
    }
}
