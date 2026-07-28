//! Per-session serialization and volatile state.  No transcript or auth escapes this module.
use crate::model::{ActiveCheckpoint, RequestFacts};
use http::HeaderMap;
use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
};
use tokio::sync::Notify;
use tokio::sync::{Mutex as AsyncMutex, OwnedMutexGuard};

#[derive(Default, Clone)]
pub struct SessionRegistry(Arc<Mutex<HashMap<String, Arc<AsyncMutex<Session>>>>>);

#[derive(Default)]
struct Session {
    generation: u64,
    active: bool,
    facts: Option<RequestFacts>,
    headers: HeaderMap,
    checkpoint: Option<ActiveCheckpoint>,
    /// A checkpoint write owns this generation until the durable transaction
    /// commits or fails.  New requests wait rather than racing a durable CAS.
    activation_lease: Option<u64>,
    activation_notify: Arc<Notify>,
}

pub struct GenerationGuard {
    id: String,
    generation: u64,
    guard: OwnedMutexGuard<Session>,
}

impl SessionRegistry {
    /// Waits for an existing request for this opaque session before replacing its generation.
    pub async fn begin(
        &self,
        id: String,
        facts: RequestFacts,
        headers: HeaderMap,
        recovered: Option<ActiveCheckpoint>,
    ) -> Result<GenerationGuard, String> {
        let cell = {
            let mut sessions = self
                .0
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            sessions
                .entry(id.clone())
                .or_insert_with(|| Arc::new(AsyncMutex::new(Session::default())))
                .clone()
        };
        let mut guard = loop {
            let guard = cell.clone().lock_owned().await;
            if guard.activation_lease.is_some() {
                let notify = guard.activation_notify.clone();
                let notified = notify.notified();
                drop(guard);
                notified.await;
                continue;
            }
            break guard;
        };
        if guard.checkpoint.is_none() {
            if let Some(recovered) = recovered {
                guard.generation = recovered
                    .generation
                    .checked_add(1)
                    .ok_or("recovered checkpoint generation exhausted")?;
                guard.checkpoint = Some(recovered);
            } else {
                guard.generation = guard
                    .generation
                    .checked_add(1)
                    .ok_or("session generation exhausted")?;
            }
        } else {
            guard.generation = guard
                .generation
                .checked_add(1)
                .ok_or("session generation exhausted")?;
        }
        guard.active = true;
        guard.facts = Some(facts);
        guard.headers = headers;
        let generation = guard.generation;
        Ok(GenerationGuard {
            id,
            generation,
            guard,
        })
    }

    pub async fn current(&self, id: &str) -> Option<u64> {
        let cell = self.0.lock().ok()?.get(id)?.clone();
        Some(cell.lock().await.generation)
    }

    pub async fn idle_at(&self, id: &str, generation: u64) -> bool {
        let cell = match self.0.lock().ok().and_then(|m| m.get(id).cloned()) {
            Some(v) => v,
            None => return false,
        };
        let state = cell.lock().await;
        state.generation == generation && !state.active
    }

    pub async fn checkpoint(&self, id: &str) -> Option<ActiveCheckpoint> {
        let cell = self.0.lock().ok()?.get(id)?.clone();
        cell.lock().await.checkpoint.clone()
    }

    pub async fn idle_snapshot(
        &self,
        id: &str,
        generation: u64,
    ) -> Option<(RequestFacts, HeaderMap)> {
        let cell = self.0.lock().ok()?.get(id)?.clone();
        let state = cell.lock().await;
        (state.generation == generation && !state.active)
            .then(|| Some((state.facts.clone()?, state.headers.clone())))
            .flatten()
    }

    pub async fn activate_if_current(
        &self,
        id: &str,
        checkpoint: ActiveCheckpoint,
    ) -> Result<(), String> {
        let cell = self
            .0
            .lock()
            .map_err(|_| "session registry unavailable")?
            .get(id)
            .cloned()
            .ok_or("unknown session")?;
        let mut state = cell.lock().await;
        if state.active || state.generation != checkpoint.generation {
            return Err("stale checkpoint activation".into());
        }
        state.checkpoint = Some(checkpoint);
        state.facts = None;
        state.headers.clear();
        Ok(())
    }

    /// Atomically freezes an idle generation before its durable CAS.  Once
    /// reserved, `begin` waits until `finish_activation`, so a cancelled or
    /// newer generation can never be durably resurrected after restart.
    pub async fn reserve_activation(
        &self,
        id: &str,
        generation: u64,
    ) -> Option<(RequestFacts, HeaderMap)> {
        let cell = self.0.lock().ok()?.get(id)?.clone();
        let mut state = cell.lock().await;
        if state.generation != generation || state.active || state.activation_lease.is_some() {
            return None;
        }
        let snapshot = Some((state.facts.clone()?, state.headers.clone()));
        state.activation_lease = Some(generation);
        snapshot
    }

    pub async fn finish_activation(
        &self,
        id: &str,
        checkpoint: Option<ActiveCheckpoint>,
    ) -> Result<(), String> {
        let cell = self
            .0
            .lock()
            .map_err(|_| "session registry unavailable")?
            .get(id)
            .cloned()
            .ok_or("unknown session")?;
        let mut state = cell.lock().await;
        let generation = checkpoint
            .as_ref()
            .map(|c| c.generation)
            .or(state.activation_lease)
            .ok_or("no checkpoint activation lease")?;
        if state.activation_lease != Some(generation) {
            return Err("stale checkpoint activation".into());
        }
        if let Some(checkpoint) = checkpoint {
            state.checkpoint = Some(checkpoint);
            state.facts = None;
            state.headers.clear();
        }
        state.activation_lease = None;
        state.activation_notify.notify_waiters();
        Ok(())
    }
}

impl GenerationGuard {
    pub fn generation(&self) -> u64 {
        self.generation
    }
    pub fn facts(&self) -> Option<&RequestFacts> {
        self.guard.facts.as_ref()
    }
    pub fn authorization(&self) -> Option<&str> {
        self.guard
            .headers
            .get("authorization")
            .and_then(|v| v.to_str().ok())
    }
    pub fn active_checkpoint(&self) -> Option<&ActiveCheckpoint> {
        self.guard.checkpoint.as_ref()
    }
    pub fn activate(&mut self, checkpoint: ActiveCheckpoint) -> Result<(), String> {
        if checkpoint.generation != self.generation || !self.guard.active {
            return Err("stale checkpoint activation".into());
        }
        self.guard.checkpoint = Some(checkpoint);
        self.guard.facts = None;
        self.guard.headers.clear();
        Ok(())
    }
    pub fn complete(mut self) -> CompletedGeneration {
        self.guard.active = false;
        CompletedGeneration {
            id: self.id,
            generation: self.generation,
            facts: self.guard.facts.clone(),
            headers: self.guard.headers.clone(),
        }
    }
}

pub struct CompletedGeneration {
    pub id: String,
    pub generation: u64,
    pub facts: Option<RequestFacts>,
    pub headers: HeaderMap,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{model::ProviderKind, provider::model_profile};

    fn facts() -> RequestFacts {
        RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "s".into(),
            stream: false,
            ttl_secs: 1800,
            cacheable_prefix_tokens: 2048,
            profile: model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap(),
            canonical: serde_json::json!({"model":"gpt-5.6-terra","input":[]}),
            recent_turns: 2,
        }
    }

    #[tokio::test]
    async fn activation_lease_prevents_new_generation_until_durable_result() {
        let sessions = SessionRegistry::default();
        let generation = sessions
            .begin("s".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap()
            .complete()
            .generation;
        assert!(sessions.reserve_activation("s", generation).await.is_some());
        // A new request cannot invalidate the durable CAS while it is leased.
        let waiting = tokio::spawn({
            let sessions = sessions.clone();
            async move {
                sessions
                    .begin("s".into(), facts(), HeaderMap::new(), None)
                    .await
                    .unwrap()
                    .generation()
            }
        });
        tokio::task::yield_now().await;
        assert!(!waiting.is_finished());
        sessions.finish_activation("s", None).await.unwrap();
        assert!(waiting.await.unwrap() > generation);
    }
}
