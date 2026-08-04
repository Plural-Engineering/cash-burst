//! Cancellable idle work.
//!
//! A scheduled callback has two phases.  Before it calls [`TaskPermit::accept`]
//! it is still idle/admission work and can be cancelled by a foreground
//! request.  After acceptance it owns a provider/network attempt; cancelling
//! the key only records the cancellation and lets that callback drain to one
//! terminal result.  This distinction prevents a foreground request from
//! aborting an accepted compaction and leaving an unaccounted upstream call.
use std::sync::atomic::{AtomicU8, AtomicU64, Ordering};
type Tasks = HashMap<String, TaskEntry>;
use std::{collections::HashMap, future::Future, sync::Arc, time::Duration};
use tokio::{sync::Mutex, task::JoinHandle};

const PENDING: u8 = 0;
const ACCEPTED: u8 = 1;
const CANCELLED: u8 = 2;
const FINISHED: u8 = 3;

#[derive(Clone)]
pub struct TaskPermit {
    state: Arc<AtomicU8>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CancelResult {
    CancelledBeforeAccept,
    Accepted,
    Finished,
}

impl TaskPermit {
    /// Mark the callback as owning provider/network work.  A cancellation
    /// that won the race returns `false`; the callback must then return
    /// without making an upstream request.
    pub fn accept(&self) -> bool {
        self.state
            .compare_exchange(PENDING, ACCEPTED, Ordering::AcqRel, Ordering::Acquire)
            .is_ok()
    }

    pub fn accepted(&self) -> bool {
        self.state.load(Ordering::Acquire) == ACCEPTED
    }

    pub fn cancelled(&self) -> bool {
        self.state.load(Ordering::Acquire) == CANCELLED
    }

    fn cancel(&self) -> CancelResult {
        match self
            .state
            .compare_exchange(PENDING, CANCELLED, Ordering::AcqRel, Ordering::Acquire)
        {
            Ok(_) => CancelResult::CancelledBeforeAccept,
            Err(ACCEPTED) => CancelResult::Accepted,
            Err(FINISHED) => CancelResult::Finished,
            Err(CANCELLED) => CancelResult::CancelledBeforeAccept,
            Err(_) => CancelResult::Finished,
        }
    }

    fn finish(&self) {
        self.state.store(FINISHED, Ordering::Release);
    }
}

struct TaskEntry {
    identity: u64,
    permit: TaskPermit,
    handle: JoinHandle<()>,
}

#[derive(Default, Clone)]
pub struct Scheduler {
    tasks: Arc<Mutex<Tasks>>,
    next: Arc<AtomicU64>,
}
impl Scheduler {
    /// Schedule legacy cancellable work.  Callbacks using this API remain
    /// cancellable until completion; provider-facing work should use
    /// [`Self::schedule_with_permit`] and accept immediately before its first
    /// network attempt.
    pub async fn schedule<F, Fut>(&self, key: String, generation: u64, after: Duration, callback: F)
    where
        F: FnOnce(u64) -> Fut + Send + 'static,
        Fut: Future<Output = ()> + Send + 'static,
    {
        self.schedule_with_permit(key, generation, after, move |generation, _permit| {
            callback(generation)
        })
        .await;
    }

    /// Schedule work with an explicit lifecycle permit.  The callback may do
    /// bounded local admission before calling `permit.accept()`.  Once
    /// accepted, [`Self::cancel`] never aborts its future.
    pub async fn schedule_with_permit<F, Fut>(
        &self,
        key: String,
        generation: u64,
        after: Duration,
        callback: F,
    ) where
        F: FnOnce(u64, TaskPermit) -> Fut + Send + 'static,
        Fut: Future<Output = ()> + Send + 'static,
    {
        let identity = self.next.fetch_add(1, Ordering::Relaxed);
        let (start, armed) = tokio::sync::oneshot::channel();
        let mut tasks = self.tasks.lock().await;
        if let Some(old) = tasks.get(&key) {
            match old.permit.cancel() {
                CancelResult::Accepted => return,
                CancelResult::Finished => {
                    // The callback has drained; its cleanup may not have
                    // acquired the map lock yet. Remove only this completed
                    // identity so a new schedule cannot be lost in the race.
                }
                CancelResult::CancelledBeforeAccept => {}
            }
        }
        if let Some(old) = tasks.remove(&key) {
            if matches!(old.permit.cancel(), CancelResult::CancelledBeforeAccept) {
                old.handle.abort();
            }
        }
        let cleanup_tasks = self.tasks.clone();
        let id = key.clone();
        let permit = TaskPermit {
            state: Arc::new(AtomicU8::new(PENDING)),
        };
        let callback_permit = permit.clone();
        let task = tokio::spawn(async move {
            if armed.await.is_err() {
                return;
            }
            tokio::time::sleep(after).await;
            if !callback_permit.cancelled() {
                callback(generation, callback_permit.clone()).await;
            }
            callback_permit.finish();
            let mut tasks = cleanup_tasks.lock().await;
            if tasks
                .get(&id)
                .is_some_and(|current| current.identity == identity)
            {
                tasks.remove(&id);
            }
        });
        tasks.insert(
            key,
            TaskEntry {
                identity,
                permit,
                handle: task,
            },
        );
        let _ = start.send(());
    }

    pub async fn cancel(&self, key: &str) {
        let mut tasks = self.tasks.lock().await;
        let Some(entry) = tasks.get(key) else {
            return;
        };
        if !matches!(entry.permit.cancel(), CancelResult::CancelledBeforeAccept) {
            return;
        }
        if let Some(entry) = tasks.remove(key) {
            entry.handle.abort();
        }
    }

    pub async fn cancel_all(&self) {
        let mut tasks = self.tasks.lock().await;
        let keys: Vec<_> = tasks.keys().cloned().collect();
        let mut accepted = Vec::new();
        for key in keys {
            let Some(entry) = tasks.get(&key) else {
                continue;
            };
            match entry.permit.cancel() {
                CancelResult::CancelledBeforeAccept => {
                    if let Some(entry) = tasks.remove(&key) {
                        entry.handle.abort();
                    }
                }
                CancelResult::Accepted => {
                    // Remove the accepted handle from the registry while
                    // retaining ownership here. The callback's own
                    // shutdown-aware terminal path must finish before the
                    // caller closes persistence.
                    if let Some(entry) = tasks.remove(&key) {
                        accepted.push(entry.handle);
                    }
                }
                CancelResult::Finished => {
                    tasks.remove(&key);
                }
            }
        }
        drop(tasks);
        for task in accepted {
            // An accepted callback owns provider I/O.  Its own request/header,
            // body, and stream-idle timeouts are the only bounds on that work;
            // do not add a scheduler timeout that can drop a live HTTP future
            // and leave the relay with an incomplete upstream attempt.  The
            // callback records its terminal metric before returning, so
            // persistence is closed only after this join completes.
            let _ = task.await;
        }
    }
}
