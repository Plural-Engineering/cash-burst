//! Per-session serialization and volatile state.  No transcript or auth escapes this module.
use crate::model::{ActiveCheckpoint, RequestFacts};
use http::HeaderMap;
use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
};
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
    ) -> GenerationGuard {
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
        let mut guard = cell.lock_owned().await;
        guard.generation = guard.generation.saturating_add(1);
        guard.active = true;
        guard.facts = Some(facts);
        guard.headers = headers;
        if guard.checkpoint.is_none() {
            guard.checkpoint = recovered;
        }
        let generation = guard.generation;
        GenerationGuard {
            id,
            generation,
            guard,
        }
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
