//! Per-session serialization and volatile state.  No transcript or auth escapes this module.
use crate::model::{
    ActiveCheckpoint, ObservedProviderUsage, ProviderKind, RequestFacts, SourceLineage, Usage,
};
use http::HeaderMap;
use std::{
    collections::HashMap,
    sync::{
        Arc, Mutex,
        atomic::{AtomicU64, Ordering},
    },
};
use tokio::sync::Notify;
use tokio::sync::{Mutex as AsyncMutex, OwnedMutexGuard};

type SensitiveIntentMap = Arc<Mutex<HashMap<String, Vec<(ProviderKind, String)>>>>;

#[derive(Clone)]
pub struct SessionRegistry {
    sessions: Arc<Mutex<HashMap<String, Arc<AsyncMutex<Session>>>>>,
    /// Synchronous admission intent set by the proxy as soon as it has
    /// classified a foreground payload as sensitive.  The scheduler checks
    /// this map before any standalone provider attempt, so a callback cannot
    /// pass an async state check and then issue `/responses/compact` while
    /// sensitive ingress is being admitted.
    sensitive_intents: SensitiveIntentMap,
    max_sessions: usize,
    max_session_bytes: usize,
    clock: Arc<AtomicU64>,
}

#[derive(Default)]
struct Session {
    generation: u64,
    active: bool,
    facts: Option<RequestFacts>,
    headers: HeaderMap,
    checkpoint: Option<ActiveCheckpoint>,
    /// A completed foreground turn after a scheduler-observed idle boundary is
    /// evidence that this particular local session is actually resumed after
    /// idle. It is deliberately volatile and provider/model scoped: restart,
    /// eviction, or a different provider/model starts from no evidence.
    observed_post_idle_reuses: i64,
    /// Conservative provider cache-bin maxima for this exact lineage.
    ///
    /// A larger cached bin leaves less future savings to recover, so maxima
    /// are the fail-closed statistic for adaptive admission. These values are
    /// updated only after a completed post-idle resume; ordinary foreground
    /// turns must never erase or inflate admission evidence.
    observed_cache_read_max: Option<i64>,
    observed_cache_write_max: Option<i64>,
    /// Cumulative provider bins for this exact authenticated transcript
    /// lineage. These are outcome accounting only; Adaptive never reads them
    /// for live temporal-compaction admission.
    observed_provider_usage: Option<ObservedProviderUsage>,
    /// Provider-reported total input from the most recent completed
    /// foreground generation on this lineage, retained for accounting only.
    observed_total_input_tokens: Option<i64>,
    observed_provider_usage_invalid: bool,
    observed_provider_usage_lineage: Option<SourceLineage>,
    reuse_provider: Option<crate::model::ProviderKind>,
    reuse_model: Option<String>,
    idle_boundary_generation: Option<u64>,
    /// Last provider-confirmed cache hit for this authenticated provider
    /// lineage. A later explicit zero read can arm native compaction, but a
    /// missing counter never counts as a miss.
    verified_cache_hit_lineage: Option<SourceLineage>,
    /// The fixed one-hour Adaptive timer consumes one provider compaction for
    /// this exact completed generation.  A later successful foreground turn
    /// receives a new generation and may schedule its own idle-boundary
    /// attempt; retries of this generation must never create a second one.
    adaptive_idle_compaction_taken_generation: Option<u64>,
    /// Adaptive compaction is disabled for a generation whose exact request
    /// contains credential- or secret-bearing state.  The flag is volatile
    /// and replaced on every new request; the durable checkpoint is deleted
    /// by the proxy before the request is forwarded.
    sensitive_state: bool,
    /// A checkpoint write owns this generation until the durable transaction
    /// commits or fails.  New requests wait rather than racing a durable CAS.
    activation_lease: Option<u64>,
    activation_notify: Arc<Notify>,
    last_used: u64,
}

impl Session {
    fn clear_observed_provider_usage(&mut self) {
        self.observed_provider_usage = None;
        self.observed_total_input_tokens = None;
        self.observed_provider_usage_invalid = false;
        self.observed_provider_usage_lineage = None;
    }

    fn invalidate_observed_provider_usage(&mut self) {
        self.observed_provider_usage = None;
        self.observed_total_input_tokens = None;
        self.observed_provider_usage_invalid = true;
    }
}

pub struct GenerationGuard {
    id: String,
    generation: u64,
    guard: OwnedMutexGuard<Session>,
    /// The request waited for an in-flight activation and then could not
    /// safely reuse the newly committed checkpoint (branch/replay). The proxy
    /// uses this bit to delete that matching durable row before forwarding;
    /// pre-existing checkpoints remain available for a later valid lineage.
    checkpoint_invalidated: bool,
    post_idle_resume: bool,
    post_idle_cache_evidence: bool,
    post_idle_cache_read_tokens: Option<i64>,
    post_idle_cache_write_tokens: Option<i64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CacheObservation {
    None,
    Hit,
    VerifiedBurst,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AdaptiveCheckpointState {
    /// A valid checkpoint already owns this lineage. Adaptive policy never
    /// creates a second checkpoint until that checkpoint is no longer active.
    ActiveCheckpoint,
    /// Historical, provider-accounted post-idle resumes for this session.
    ObservedReuse(i64),
}

/// Owns the activation reservation.  Dropping it releases the reservation,
/// including when the scheduler task is aborted at an await point.
pub struct ActivationLease {
    registry: SessionRegistry,
    id: String,
    generation: u64,
    facts: RequestFacts,
    headers: HeaderMap,
    finished: bool,
}

impl SessionRegistry {
    pub fn with_limits(max_sessions: usize, max_session_bytes: usize) -> Result<Self, String> {
        if max_sessions == 0 || max_session_bytes == 0 {
            return Err("session limits must be positive".into());
        }
        max_sessions
            .checked_mul(max_session_bytes)
            .ok_or("session memory bound overflows")?;
        Ok(Self {
            sessions: Arc::new(Mutex::new(HashMap::new())),
            sensitive_intents: Arc::new(Mutex::new(HashMap::new())),
            max_sessions,
            max_session_bytes,
            clock: Arc::new(AtomicU64::new(1)),
        })
    }

    /// Waits for an existing request for this opaque session before replacing its generation.
    pub async fn begin(
        &self,
        id: String,
        facts: RequestFacts,
        headers: HeaderMap,
        recovered: Option<ActiveCheckpoint>,
    ) -> Result<GenerationGuard, String> {
        self.begin_with_sensitivity(id, facts, headers, recovered, false)
            .await
    }

    /// Begins a generation while optionally marking the exact request as
    /// sensitive.  The public `begin` wrapper keeps existing callers and
    /// explicit evaluation controls unchanged; production Adaptive uses this
    /// entry point to clear volatile checkpoint state before any rewrite.
    pub async fn begin_with_sensitivity(
        &self,
        id: String,
        mut facts: RequestFacts,
        headers: HeaderMap,
        recovered: Option<ActiveCheckpoint>,
        sensitive_state: bool,
    ) -> Result<GenerationGuard, String> {
        if retained_bytes(&facts, &headers)? > self.max_session_bytes {
            return Err("session state exceeds configured memory limit".into());
        }
        // Intent entries are identity-scoped.  Keep an older provider/model
        // marker until its idle callback has drained: clearing it here would
        // open a race in which a callback for the old sensitive lineage could
        // reserve a checkpoint while this request switches identities.
        let intent_sensitive = self.sensitive_intent(&id, facts.provider, &facts.model);
        let cell = {
            let mut sessions = self
                .sessions
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if !sessions.contains_key(&id) && sessions.len() >= self.max_sessions {
                let evict = sessions
                    .iter()
                    .filter_map(|(candidate, cell)| {
                        let state = cell.try_lock().ok()?;
                        (!state.active && state.activation_lease.is_none())
                            .then_some((candidate.clone(), state.last_used))
                    })
                    .min_by_key(|(_, last_used)| *last_used)
                    .map(|(candidate, _)| candidate);
                if let Some(evict) = evict {
                    sessions.remove(&evict);
                    if let Ok(mut intents) = self.sensitive_intents.lock() {
                        intents.remove(&evict);
                    }
                } else {
                    return Err("session registry capacity exhausted".into());
                }
            }
            sessions
                .entry(id.clone())
                .or_insert_with(|| Arc::new(AsyncMutex::new(Session::default())))
                .clone()
        };
        let mut waited_for_activation = false;
        let mut guard = loop {
            let guard = cell.clone().lock_owned().await;
            if guard.activation_lease.is_some() {
                waited_for_activation = true;
                let notify = guard.activation_notify.clone();
                let notified = notify.notified();
                drop(guard);
                notified.await;
                continue;
            }
            break guard;
        };
        if guard.reuse_provider != Some(facts.provider)
            || guard.reuse_model.as_deref() != Some(&facts.model)
        {
            guard.observed_post_idle_reuses = 0;
            guard.observed_cache_read_max = None;
            guard.observed_cache_write_max = None;
            guard.clear_observed_provider_usage();
            facts.observed_cache_read_tokens = None;
            facts.observed_cache_write_tokens = None;
            facts.observed_total_input_tokens = None;
            guard.reuse_provider = Some(facts.provider);
            guard.reuse_model = Some(facts.model.clone());
            guard.idle_boundary_generation = None;
            guard.verified_cache_hit_lineage = None;
            guard.sensitive_state = false;
        }
        if let Some(lineage) = guard.observed_provider_usage_lineage.clone() {
            if facts.source_lineage == lineage {
                // A retry of the same transcript remains in the same
                // observation lineage.
            } else if crate::provider::request_extends_checkpoint(&facts, &lineage) {
                // Advance the lineage as the transcript grows while keeping
                // the cumulative provider bins for this exact branch.
                guard.observed_provider_usage_lineage = Some(facts.source_lineage.clone());
            } else {
                // Rewinds, branches, and changed request identity cannot
                // inherit cache economics from the old transcript.
                guard.clear_observed_provider_usage();
                facts.observed_total_input_tokens = None;
                guard.observed_provider_usage_lineage = Some(facts.source_lineage.clone());
            }
        } else {
            guard.observed_provider_usage_lineage = Some(facts.source_lineage.clone());
        }
        // Sensitivity is sticky for one provider/model lineage.  Once a
        // credential-bearing transcript item has entered a session, later
        // turns cannot silently re-enable compaction from the same id.
        let sensitive_state = sensitive_state || intent_sensitive || guard.sensitive_state;
        guard.sensitive_state = sensitive_state;
        let mut checkpoint_invalidated = false;
        if sensitive_state {
            // A sensitive suffix must never be sent with an earlier
            // checkpoint, nor leave stale cache-burst evidence armed for a
            // later turn in this session.
            checkpoint_invalidated = guard.checkpoint.is_some() || recovered.is_some();
            guard.checkpoint = None;
            guard.observed_post_idle_reuses = 0;
            guard.observed_cache_read_max = None;
            guard.observed_cache_write_max = None;
            guard.clear_observed_provider_usage();
            guard.idle_boundary_generation = None;
            guard.verified_cache_hit_lineage = None;
            facts.observed_cache_read_tokens = None;
            facts.observed_cache_write_tokens = None;
            facts.observed_total_input_tokens = None;
        }
        if let Some(maximum) = guard.observed_cache_read_max {
            facts.observed_cache_read_tokens = Some(
                facts
                    .observed_cache_read_tokens
                    .map_or(maximum, |observed| observed.max(maximum)),
            );
        }
        if let Some(maximum) = guard.observed_cache_write_max {
            facts.observed_cache_write_tokens = Some(
                facts
                    .observed_cache_write_tokens
                    .map_or(maximum, |observed| observed.max(maximum)),
            );
        }
        if let Some(total) = guard.observed_total_input_tokens {
            facts.observed_total_input_tokens = Some(total);
        }
        if guard
            .verified_cache_hit_lineage
            .as_ref()
            .is_some_and(|lineage| !crate::provider::request_extends_checkpoint(&facts, lineage))
        {
            guard.verified_cache_hit_lineage = None;
            guard.observed_post_idle_reuses = 0;
            guard.observed_cache_read_max = None;
            guard.observed_cache_write_max = None;
            guard.clear_observed_provider_usage();
            facts.observed_cache_read_tokens = None;
            facts.observed_cache_write_tokens = None;
            facts.observed_total_input_tokens = None;
        }
        if guard.checkpoint.as_ref().is_some_and(|checkpoint| {
            !crate::provider::request_extends_checkpoint(&facts, &checkpoint.source_lineage)
        }) {
            checkpoint_invalidated = waited_for_activation;
            guard.checkpoint = None;
            // A transcript branch is not evidence that the newly selected
            // lineage will be resumed after idle.
            guard.observed_post_idle_reuses = 0;
            guard.observed_cache_read_max = None;
            guard.observed_cache_write_max = None;
            guard.clear_observed_provider_usage();
            facts.observed_cache_read_tokens = None;
            facts.observed_cache_write_tokens = None;
            facts.observed_total_input_tokens = None;
            guard.idle_boundary_generation = None;
        }
        let recovered = (!sensitive_state)
            .then_some(recovered)
            .flatten()
            .filter(|checkpoint| {
                crate::provider::request_extends_checkpoint(&facts, &checkpoint.source_lineage)
            });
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
        guard.last_used = self.clock.fetch_add(1, Ordering::Relaxed);
        guard.facts = Some(facts);
        guard.headers = headers;
        let generation = guard.generation;
        let post_idle_resume = guard.idle_boundary_generation.take().is_some();
        Ok(GenerationGuard {
            id,
            generation,
            guard,
            checkpoint_invalidated,
            post_idle_resume,
            post_idle_cache_evidence: false,
            post_idle_cache_read_tokens: None,
            post_idle_cache_write_tokens: None,
        })
    }

    pub async fn current(&self, id: &str) -> Option<u64> {
        let cell = self.sessions.lock().ok()?.get(id)?.clone();
        Some(cell.lock().await.generation)
    }

    /// Reports whether this exact idle generation is blocked from Adaptive
    /// compaction because its request contained sensitive state.
    pub async fn sensitive_state(&self, id: &str, generation: u64) -> bool {
        let Some(cell) = self.sessions.lock().ok().and_then(|m| m.get(id).cloned()) else {
            return false;
        };
        let state = cell.lock().await;
        state.generation == generation && state.sensitive_state
    }

    /// Mark sensitive admission before any scheduler cancellation or store
    /// await.  This is intentionally synchronous: the proxy has already
    /// classified the exact request body, and the scheduler must observe the
    /// gate even if it is concurrently between local admission checks.
    pub fn mark_sensitive_intent(&self, id: &str, provider: ProviderKind, model: &str) {
        if let Ok(mut intents) = self.sensitive_intents.lock() {
            let identities = intents.entry(id.to_owned()).or_default();
            if !identities.iter().any(|(intent_provider, intent_model)| {
                *intent_provider == provider && intent_model == model
            }) {
                identities.push((provider, model.to_owned()));
            }
        }
    }

    /// Returns whether a sensitive admission intent exists for this exact
    /// provider/model identity.  Only hash-free routing metadata is retained;
    /// no prompt content is copied into the intent map.
    pub fn sensitive_intent(&self, id: &str, provider: ProviderKind, model: &str) -> bool {
        match self.sensitive_intents.lock() {
            Ok(intents) => intents.get(id).is_some_and(|identities| {
                identities.iter().any(|(intent_provider, intent_model)| {
                    *intent_provider == provider && intent_model == model
                })
            }),
            // A poisoned admission map is not safe to treat as empty: the
            // scheduler must fail closed until the registry is replaced.
            Err(_) => true,
        }
    }

    /// Atomically checks the synchronous sensitivity intent and accepts a
    /// scheduler permit while holding the same admission lock used by
    /// [`Self::mark_sensitive_intent`].  This gives foreground ingress and
    /// standalone checkpoint admission a linearization point: whichever one
    /// acquires the lock first wins, and a sensitive mark cannot land between
    /// the final check and `TaskPermit::accept`.
    pub fn admit_checkpoint<F>(
        &self,
        id: &str,
        provider: ProviderKind,
        model: &str,
        accept: F,
    ) -> bool
    where
        F: FnOnce() -> bool,
    {
        let intents = match self.sensitive_intents.lock() {
            Ok(intents) => intents,
            Err(_) => return false,
        };
        if intents.get(id).is_some_and(|identities| {
            identities.iter().any(|(intent_provider, intent_model)| {
                *intent_provider == provider && intent_model == model
            })
        }) {
            return false;
        }
        accept()
    }

    pub async fn idle_at(&self, id: &str, generation: u64) -> bool {
        let cell = match self.sessions.lock().ok().and_then(|m| m.get(id).cloned()) {
            Some(v) => v,
            None => return false,
        };
        let state = cell.lock().await;
        state.generation == generation && !state.active
    }

    pub async fn checkpoint(&self, id: &str) -> Option<ActiveCheckpoint> {
        let cell = self.sessions.lock().ok()?.get(id)?.clone();
        cell.lock().await.checkpoint.clone()
    }

    pub async fn idle_snapshot(
        &self,
        id: &str,
        generation: u64,
    ) -> Option<(RequestFacts, HeaderMap)> {
        let cell = self.sessions.lock().ok()?.get(id)?.clone();
        let state = cell.lock().await;
        (state.generation == generation && !state.active)
            .then(|| Some((state.facts.clone()?, state.headers.clone())))
            .flatten()
    }

    /// Consume the fixed-time Adaptive admission only while the exact
    /// successful generation is still idle.  This is intentionally unrelated
    /// to provider cache bins or projected economics: those are recorded as
    /// outcome accounting, never used to decide whether the one-hour attempt
    /// is allowed.
    pub async fn take_adaptive_idle_compaction(&self, id: &str, generation: u64) -> bool {
        let Some(cell) = self.sessions.lock().ok().and_then(|m| m.get(id).cloned()) else {
            return false;
        };
        let mut state = cell.lock().await;
        let sensitive_identity = state
            .facts
            .as_ref()
            .is_some_and(|facts| self.sensitive_intent(id, facts.provider, &facts.model));
        if state.generation != generation
            || state.active
            || state.checkpoint.is_some()
            || state.sensitive_state
            || sensitive_identity
            || state.adaptive_idle_compaction_taken_generation == Some(generation)
        {
            return false;
        }
        state.adaptive_idle_compaction_taken_generation = Some(generation);
        true
    }

    /// Legacy cache-accounting marker retained for offline measurements. The
    /// temporal Adaptive path does not consult it for admission.
    pub async fn mark_idle_boundary(&self, id: &str, generation: u64) -> bool {
        let Some(cell) = self.sessions.lock().ok().and_then(|m| m.get(id).cloned()) else {
            return false;
        };
        let mut state = cell.lock().await;
        if state.generation != generation || state.active {
            return false;
        }
        state.idle_boundary_generation = Some(generation);
        true
    }

    /// Legacy cache-accounting state retained for offline measurements. The
    /// temporal Adaptive path does not consult it for admission.
    pub async fn adaptive_checkpoint_state(
        &self,
        id: &str,
        generation: u64,
    ) -> Option<AdaptiveCheckpointState> {
        let cell = self.sessions.lock().ok()?.get(id)?.clone();
        let state = cell.lock().await;
        if state.generation != generation || state.active {
            return None;
        }
        if state.checkpoint.is_some() {
            return Some(AdaptiveCheckpointState::ActiveCheckpoint);
        }
        Some(AdaptiveCheckpointState::ObservedReuse(
            state.observed_post_idle_reuses,
        ))
    }

    /// Returns cumulative provider bins for accounting on an idle,
    /// exact-generation lineage. This is never a live Adaptive gate.
    pub async fn observed_provider_usage(
        &self,
        id: &str,
        generation: u64,
    ) -> Option<ObservedProviderUsage> {
        let cell = self.sessions.lock().ok()?.get(id)?.clone();
        let state = cell.lock().await;
        if state.generation != generation
            || state.active
            || state.sensitive_state
            || state.observed_provider_usage_invalid
        {
            return None;
        }
        let facts = state.facts.as_ref()?;
        if state.observed_provider_usage_lineage.as_ref()? != &facts.source_lineage {
            return None;
        }
        state.observed_provider_usage
    }

    pub async fn activate_if_current(
        &self,
        id: &str,
        checkpoint: ActiveCheckpoint,
    ) -> Result<(), String> {
        let cell = self
            .sessions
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
        state.clear_observed_provider_usage();
        state.facts = None;
        state.headers.clear();
        Ok(())
    }

    /// Atomically freezes an idle generation before its durable CAS.  Once
    /// reserved, `begin` waits until `finish_activation`, so a cancelled or
    /// newer generation can never be durably resurrected after restart.
    pub async fn reserve_activation(&self, id: &str, generation: u64) -> Option<ActivationLease> {
        let cell = self.sessions.lock().ok()?.get(id)?.clone();
        let mut state = cell.lock().await;
        let sensitive_identity = state
            .facts
            .as_ref()
            .is_some_and(|facts| self.sensitive_intent(id, facts.provider, &facts.model));
        if state.generation != generation
            || state.active
            || state.activation_lease.is_some()
            || state.sensitive_state
            || sensitive_identity
        {
            return None;
        }
        let facts = state.facts.clone()?;
        let headers = state.headers.clone();
        state.activation_lease = Some(generation);
        Some(ActivationLease {
            registry: self.clone(),
            id: id.into(),
            generation,
            facts,
            headers,
            finished: false,
        })
    }

    pub async fn finish_activation(
        &self,
        id: &str,
        checkpoint: Option<ActiveCheckpoint>,
    ) -> Result<(), String> {
        let cell = self
            .sessions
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
            state.clear_observed_provider_usage();
            state.facts = None;
            state.headers.clear();
        }
        state.activation_lease = None;
        state.activation_notify.notify_waiters();
        Ok(())
    }

    async fn release_activation(&self, id: &str, generation: u64) {
        let Some(cell) = self.sessions.lock().ok().and_then(|m| m.get(id).cloned()) else {
            return;
        };
        let mut state = cell.lock().await;
        if state.activation_lease == Some(generation) {
            state.activation_lease = None;
            state.activation_notify.notify_waiters();
        }
    }
}

impl Default for SessionRegistry {
    fn default() -> Self {
        Self::with_limits(64, 8 * 1024 * 1024).expect("static session limits are valid")
    }
}

fn retained_bytes(facts: &RequestFacts, headers: &HeaderMap) -> Result<usize, String> {
    let mut total = serde_json::to_vec(&facts.canonical)
        .map_err(|_| "unable to measure session state")?
        .len();
    total = total
        .checked_add(facts.model.len())
        .and_then(|value| value.checked_add(facts.session_id.len()))
        .ok_or("session size overflow")?;
    for (name, value) in headers {
        total = total
            .checked_add(name.as_str().len())
            .and_then(|size| size.checked_add(value.as_bytes().len()))
            .ok_or("session size overflow")?;
    }
    Ok(total)
}

impl ActivationLease {
    pub fn facts(&self) -> &RequestFacts {
        &self.facts
    }

    pub fn headers(&self) -> &HeaderMap {
        &self.headers
    }

    pub async fn finish(mut self, checkpoint: Option<ActiveCheckpoint>) -> Result<(), String> {
        let result = self.registry.finish_activation(&self.id, checkpoint).await;
        self.finished = result.is_ok();
        result
    }
}

impl Drop for ActivationLease {
    fn drop(&mut self) {
        if self.finished {
            return;
        }
        let registry = self.registry.clone();
        let id = self.id.clone();
        let generation = self.generation;
        if let Ok(runtime) = tokio::runtime::Handle::try_current() {
            runtime.spawn(async move {
                // Do not clear a newer lease if an explicit finish won the race.
                registry.release_activation(&id, generation).await;
            });
        }
    }
}

impl GenerationGuard {
    pub fn generation(&self) -> u64 {
        self.generation
    }
    pub fn facts(&self) -> Option<&RequestFacts> {
        self.guard.facts.as_ref()
    }
    /// Snapshot cumulative provider bins for this exact authenticated
    /// transcript lineage. The value is accounting only.
    pub fn observed_provider_usage(&self) -> Option<ObservedProviderUsage> {
        self.guard.observed_provider_usage
    }
    pub fn authorization(&self) -> Option<&str> {
        self.guard
            .headers
            .get("authorization")
            .and_then(|v| v.to_str().ok())
    }
    /// The explicit ChatGPT OAuth route discriminator. This is metadata, not
    /// a credential value; the current Responses-lite route is a supported
    /// standalone-compaction surface, while native `context_management` was
    /// rejected by the recorded route probe.
    pub fn chatgpt_oauth_route(&self) -> bool {
        self.guard.headers.contains_key("chatgpt-account-id")
    }
    pub fn active_checkpoint(&self) -> Option<&ActiveCheckpoint> {
        self.guard.checkpoint.as_ref()
    }
    pub fn checkpoint_invalidated(&self) -> bool {
        self.checkpoint_invalidated
    }
    pub fn sensitive_state(&self) -> bool {
        self.guard.sensitive_state
    }
    pub fn set_forwarded_facts(&mut self, facts: RequestFacts) -> Result<(), String> {
        let current = self
            .guard
            .facts
            .as_ref()
            .ok_or("generation facts unavailable")?;
        if facts.provider != current.provider
            || facts.model != current.model
            || facts.session_id != current.session_id
            || facts.source_lineage != current.source_lineage
        {
            return Err("forwarded facts changed request identity".into());
        }
        self.guard.facts = Some(facts);
        Ok(())
    }
    pub fn set_observed_total_input_tokens(&mut self, tokens: i64) -> Result<(), String> {
        if tokens <= 0 {
            return Err("observed input tokens must be positive".into());
        }
        self.guard
            .facts
            .as_mut()
            .ok_or("generation facts unavailable")?
            .observed_total_input_tokens = Some(tokens);
        Ok(())
    }
    /// Propagate one successful provider usage record into the exact-session
    /// outcome-accounting facts. Cache bins never gate temporal admission.
    pub fn record_provider_usage(&mut self, usage: &Usage) -> bool {
        self.post_idle_cache_evidence = false;
        self.post_idle_cache_read_tokens = None;
        self.post_idle_cache_write_tokens = None;
        if self.guard.sensitive_state {
            // Keep provider usage available to the ordinary request ledger,
            // but never turn a sensitive generation into cache-burst or
            // post-idle reuse evidence for a future compaction.
            return false;
        }
        let Some(facts) = self.guard.facts.as_ref() else {
            return false;
        };
        let expected = match facts.provider {
            crate::model::ProviderKind::OpenAiResponses
            | crate::model::ProviderKind::OpenAiChat => {
                crate::model::UsagePricingSemantics::OpenAiInputIncludesCacheSubsets
            }
            crate::model::ProviderKind::AnthropicMessages => {
                crate::model::UsagePricingSemantics::Disjoint
            }
        };
        if usage.pricing_semantics != expected
            || usage.input_tokens < 0
            || usage.cache_read_tokens < 0
            || usage.cache_write_tokens < 0
            || (usage.cache_read_reported
                && usage
                    .cache_read_tokens
                    .checked_add(usage.cache_write_tokens)
                    .is_none_or(|cached| {
                        cached
                            > match expected {
                                crate::model::UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => {
                                    usage.input_tokens
                                }
                                crate::model::UsagePricingSemantics::Disjoint => usage
                                    .input_tokens
                                    .checked_add(usage.cache_read_tokens)
                                    .and_then(|value| value.checked_add(usage.cache_write_tokens))
                                    .unwrap_or(i64::MAX),
                            }
                    }))
        {
            self.guard.invalidate_observed_provider_usage();
            if self.post_idle_resume {
                // Do not let stale reuse observations admit a checkpoint after
                // a resumed turn with malformed provider accounting.
                self.guard.observed_post_idle_reuses = 0;
                self.guard.observed_cache_read_max = None;
                self.guard.observed_cache_write_max = None;
                if let Some(facts) = self.guard.facts.as_mut() {
                    facts.observed_cache_read_tokens = None;
                    facts.observed_cache_write_tokens = None;
                }
            }
            return false;
        }
        let total = match expected {
            crate::model::UsagePricingSemantics::OpenAiInputIncludesCacheSubsets => {
                usage.input_tokens
            }
            crate::model::UsagePricingSemantics::Disjoint => usage
                .input_tokens
                .checked_add(usage.cache_read_tokens)
                .and_then(|value| value.checked_add(usage.cache_write_tokens))
                .unwrap_or(0),
        };
        if total <= 0 {
            self.guard.invalidate_observed_provider_usage();
            if self.post_idle_resume {
                self.guard.observed_post_idle_reuses = 0;
                self.guard.observed_cache_read_max = None;
                self.guard.observed_cache_write_max = None;
                if let Some(facts) = self.guard.facts.as_mut() {
                    facts.observed_cache_read_tokens = None;
                    facts.observed_cache_write_tokens = None;
                }
            }
            return false;
        }
        self.guard.observed_total_input_tokens = Some(total);
        if self.post_idle_resume && !usage.cache_read_reported {
            // A resumed provider turn without a cache bin cannot support a
            // new exact-session reuse count. Discard prior post-idle count
            // rather than letting a missing telemetry field trigger paid
            // compaction on stale evidence.
            self.guard.observed_post_idle_reuses = 0;
            self.guard.observed_cache_read_max = None;
            self.guard.observed_cache_write_max = None;
            if let Some(facts) = self.guard.facts.as_mut() {
                facts.observed_cache_read_tokens = None;
                facts.observed_cache_write_tokens = None;
            }
        }
        if !usage.cache_read_reported {
            // A missing cache-read bin is not an observed miss. The
            // cumulative mix is therefore unusable for fail-closed economics
            // until this transcript lineage changes.
            self.guard.invalidate_observed_provider_usage();
        } else if !self.guard.observed_provider_usage_invalid {
            let added = match self.guard.observed_provider_usage.as_mut() {
                Some(observed) => observed.checked_add_usage(usage).is_some(),
                None => ObservedProviderUsage::from_usage(usage)
                    .map(|observed| {
                        self.guard.observed_provider_usage = Some(observed);
                    })
                    .is_some(),
            };
            if !added {
                self.guard.invalidate_observed_provider_usage();
            }
        }
        self.post_idle_cache_evidence = usage.cache_read_reported;
        if self.post_idle_resume && usage.cache_read_reported {
            self.post_idle_cache_read_tokens = Some(usage.cache_read_tokens);
            self.post_idle_cache_write_tokens = Some(usage.cache_write_tokens);
        }
        let read_max = self.guard.observed_cache_read_max;
        let write_max = self.guard.observed_cache_write_max;
        let facts = self.guard.facts.as_mut().expect("facts checked above");
        facts.observed_total_input_tokens = Some(total);
        if let Some(read_max) = read_max {
            facts.observed_cache_read_tokens = Some(read_max);
        }
        facts.observed_cache_write_tokens = write_max;
        true
    }
    /// Record provider cache evidence for accounting only.  Cache hits and
    /// explicit zero reads may be labeled as a verified burst, but never arm
    /// or veto the time-based Adaptive compaction path.
    pub fn observe_cache_usage(&mut self, usage: &Usage) -> CacheObservation {
        if self.guard.sensitive_state {
            // Provider cache observations from a credential-bearing request
            // must never arm a later compaction admission.
            return CacheObservation::None;
        }
        let Some(facts) = self.guard.facts.as_ref() else {
            return CacheObservation::None;
        };
        let lineage = facts.source_lineage.clone();
        if usage.cache_read_reported && usage.cache_read_tokens > 0 {
            self.guard.verified_cache_hit_lineage = Some(lineage);
            return CacheObservation::Hit;
        }
        if usage.cache_read_reported
            && usage.cache_read_tokens == 0
            && self
                .guard
                .verified_cache_hit_lineage
                .as_ref()
                .is_some_and(|hit| crate::provider::request_extends_checkpoint(facts, hit))
        {
            self.guard.verified_cache_hit_lineage = None;
            return CacheObservation::VerifiedBurst;
        }
        CacheObservation::None
    }
    /// Retains completed post-idle cache observations for offline accounting.
    /// Missing usage never creates an accounting observation.
    pub fn record_post_idle_reuse(&mut self) {
        if self.post_idle_resume
            && self.post_idle_cache_evidence
            && self.post_idle_cache_read_tokens.is_some()
        {
            self.guard.observed_post_idle_reuses =
                self.guard.observed_post_idle_reuses.saturating_add(1);
            let read_tokens = self
                .post_idle_cache_read_tokens
                .expect("post-idle cache evidence checked above");
            let write_tokens = self
                .post_idle_cache_write_tokens
                .expect("post-idle cache evidence checked above");
            self.guard.observed_cache_read_max = Some(
                self.guard
                    .observed_cache_read_max
                    .map_or(read_tokens, |maximum| maximum.max(read_tokens)),
            );
            self.guard.observed_cache_write_max = Some(
                self.guard
                    .observed_cache_write_max
                    .map_or(write_tokens, |maximum| maximum.max(write_tokens)),
            );
            let read_max = self.guard.observed_cache_read_max;
            let write_max = self.guard.observed_cache_write_max;
            if let Some(facts) = self.guard.facts.as_mut() {
                facts.observed_cache_read_tokens = read_max;
                facts.observed_cache_write_tokens = write_max;
            }
            self.post_idle_resume = false;
            self.post_idle_cache_evidence = false;
            self.post_idle_cache_read_tokens = None;
            self.post_idle_cache_write_tokens = None;
        }
    }
    pub fn activate(&mut self, checkpoint: ActiveCheckpoint) -> Result<(), String> {
        if checkpoint.generation != self.generation
            || !self.guard.active
            || self.guard.sensitive_state
        {
            return Err("stale checkpoint activation".into());
        }
        self.guard.checkpoint = Some(checkpoint);
        self.guard.clear_observed_provider_usage();
        self.guard.facts = None;
        self.guard.headers.clear();
        Ok(())
    }
    pub fn complete(mut self) -> CompletedGeneration {
        self.guard.active = false;
        CompletedGeneration {
            id: self.id.clone(),
            generation: self.generation,
            facts: self.guard.facts.clone(),
            headers: self.guard.headers.clone(),
        }
    }
}

impl Drop for GenerationGuard {
    fn drop(&mut self) {
        // Every request path owns a guard.  Clearing only its own generation
        // makes errors and client disconnects evictable without ever
        // deactivating a newer request.
        if self.guard.generation == self.generation {
            self.guard.active = false;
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
    use crate::{
        model::{Checkpoint, ProviderKind, SourceLineage},
        provider::{model_profile, source_lineage},
    };

    fn facts() -> RequestFacts {
        let canonical = serde_json::json!({
            "model":"gpt-5.6-terra",
            "input":[{"role":"user","content":"one"}]
        });
        RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "s".into(),
            stream: false,
            ttl_secs: 1800,
            whole_request_tokens: 2048,
            cacheable_prefix_tokens: 2048,
            estimated_compacted_input_tokens: 2048,
            observed_total_input_tokens: Some(2048),
            observed_cache_read_tokens: None,
            observed_cache_write_tokens: None,
            cache_write_price_known: true,
            profile: model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap(),
            source_lineage: crate::provider::source_lineage(
                ProviderKind::OpenAiResponses,
                &canonical,
            )
            .unwrap(),
            canonical,
            recent_turns: 2,
            keep_warm_safe: false,
        }
    }

    fn facts_for(input: serde_json::Value) -> RequestFacts {
        let mut facts = facts();
        facts.source_lineage = source_lineage(ProviderKind::OpenAiResponses, &input).unwrap();
        facts.canonical = input;
        facts
    }

    fn admission_facts() -> RequestFacts {
        let mut facts = facts();
        facts.whole_request_tokens = 40_000;
        facts.cacheable_prefix_tokens = 30_000;
        facts.estimated_compacted_input_tokens = 2_048;
        facts.observed_total_input_tokens = Some(40_000);
        facts
    }

    fn openai_usage(cache_read_tokens: i64) -> Usage {
        Usage {
            input_tokens: 40_000,
            cache_read_tokens,
            cache_read_reported: true,
            pricing_semantics: crate::model::UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
            ..Usage::default()
        }
    }

    fn recovered(lineage: SourceLineage) -> ActiveCheckpoint {
        ActiveCheckpoint {
            generation: 7,
            value: Checkpoint {
                facts: vec!["bounded".into()],
                decisions: Vec::new(),
                constraints: Vec::new(),
                open_tasks: Vec::new(),
                artifacts: Vec::new(),
                recent_context: "state".into(),
                provider_native_output: Vec::new(),
            },
            source_lineage: lineage,
        }
    }

    #[tokio::test]
    async fn checkpoint_requires_strict_source_extension_and_clears_branches() {
        let base = serde_json::json!({
            "model":"gpt-5.6-terra",
            "store":false,
            "input":[{"role":"user","content":"base fact"}]
        });
        let lineage = source_lineage(ProviderKind::OpenAiResponses, &base).unwrap();
        let extension = serde_json::json!({
            "model":"gpt-5.6-terra",
            "store":false,
            "input":[
                {"role":"user","content":"base fact"},
                {"role":"assistant","content":"new result"}
            ]
        });
        let sessions = SessionRegistry::default();
        let guard = sessions
            .begin(
                "lineage".into(),
                facts_for(extension),
                HeaderMap::new(),
                Some(recovered(lineage.clone())),
            )
            .await
            .unwrap();
        assert!(guard.active_checkpoint().is_some());
        guard.complete();

        for stale in [
            base.clone(),
            serde_json::json!({
                "model":"gpt-5.6-terra",
                "store":false,
                "input":[
                    {"role":"user","content":"rewound and changed"},
                    {"role":"assistant","content":"future branch"}
                ]
            }),
            serde_json::json!({
                "model":"gpt-5.6-terra",
                "store":false,
                "input":[
                    {"role":"user","content":"unrelated reused session"},
                    {"role":"assistant","content":"one"},
                    {"role":"user","content":"two"}
                ]
            }),
        ] {
            let guard = sessions
                .begin(
                    "lineage".into(),
                    facts_for(stale),
                    HeaderMap::new(),
                    Some(recovered(lineage.clone())),
                )
                .await
                .unwrap();
            assert!(
                guard.active_checkpoint().is_none(),
                "rewind, branch, replay, or reused identity must bypass"
            );
            guard.complete();
        }
        assert!(sessions.checkpoint("lineage").await.is_none());
    }

    #[tokio::test]
    async fn sensitive_generation_drops_recovered_checkpoint_and_admission_evidence() {
        let base = serde_json::json!({
            "model":"gpt-5.6-terra",
            "store":false,
            "input":[{"role":"user","content":"base fact"}]
        });
        let lineage = source_lineage(ProviderKind::OpenAiResponses, &base).unwrap();
        let extension = serde_json::json!({
            "model":"gpt-5.6-terra",
            "store":false,
            "input":[
                {"role":"user","content":"base fact"},
                {"role":"user","content":{"password":"do-not-forward-to-summary"}}
            ]
        });
        let sessions = SessionRegistry::default();
        let mut guard = sessions
            .begin_with_sensitivity(
                "sensitive".into(),
                facts_for(extension),
                HeaderMap::new(),
                Some(recovered(lineage)),
                true,
            )
            .await
            .unwrap();
        assert!(guard.sensitive_state());
        assert!(guard.active_checkpoint().is_none());
        assert_eq!(
            guard.observe_cache_usage(&openai_usage(4)),
            CacheObservation::None
        );
        let generation = guard.complete().generation;
        assert!(sessions.sensitive_state("sensitive", generation).await);
    }

    #[tokio::test]
    async fn sensitive_intent_blocks_background_reservation_and_stays_sticky() {
        let sessions = SessionRegistry::default();
        let guard = sessions
            .begin("intent".into(), admission_facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        let generation = guard.generation();
        guard.complete();

        sessions.mark_sensitive_intent("intent", ProviderKind::OpenAiResponses, "gpt-5.6-terra");
        assert!(sessions.sensitive_intent(
            "intent",
            ProviderKind::OpenAiResponses,
            "gpt-5.6-terra"
        ));
        assert!(
            sessions
                .reserve_activation("intent", generation)
                .await
                .is_none()
        );
        assert!(!sessions.admit_checkpoint(
            "intent",
            ProviderKind::OpenAiResponses,
            "gpt-5.6-terra",
            || panic!("sensitive admission must not accept a checkpoint permit")
        ));

        let guard = sessions
            .begin("intent".into(), admission_facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        assert!(guard.sensitive_state());
        let next_generation = guard.generation();
        guard.complete();
        assert!(sessions.sensitive_state("intent", next_generation).await);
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
        let lease = sessions.reserve_activation("s", generation).await.unwrap();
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
        drop(lease);
    }

    #[tokio::test]
    async fn dropped_activation_lease_releases_waiters() {
        let sessions = SessionRegistry::default();
        let generation = sessions
            .begin("s".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap()
            .complete()
            .generation;
        let (reserved_tx, reserved) = tokio::sync::oneshot::channel();
        let task = tokio::spawn({
            let sessions = sessions.clone();
            async move {
                let lease = sessions.reserve_activation("s", generation).await.unwrap();
                reserved_tx.send(()).unwrap();
                std::future::pending::<()>().await;
                drop(lease);
            }
        });
        reserved.await.unwrap();
        let waiting = tokio::spawn({
            let sessions = sessions.clone();
            async move {
                sessions
                    .begin("s".into(), facts(), HeaderMap::new(), None)
                    .await
            }
        });
        task.abort();
        assert!(
            tokio::time::timeout(std::time::Duration::from_secs(1), waiting)
                .await
                .unwrap()
                .unwrap()
                .is_ok()
        );
    }

    #[tokio::test]
    async fn bounded_registry_evicts_only_idle_sessions() {
        let sessions = SessionRegistry::with_limits(1, 1024).unwrap();
        sessions
            .begin("old".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap()
            .complete();
        sessions
            .begin("new".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap()
            .complete();
        assert!(sessions.current("old").await.is_none());
        assert!(sessions.current("new").await.is_some());

        let active = SessionRegistry::with_limits(1, 1024).unwrap();
        let _guard = active
            .begin("active".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        assert!(
            active
                .begin("other".into(), facts(), HeaderMap::new(), None)
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn abandoned_generation_becomes_evictable_at_capacity() {
        let sessions = SessionRegistry::with_limits(1, 1024).unwrap();
        let abandoned = sessions
            .begin("abandoned".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        let generation = abandoned.generation();
        drop(abandoned);

        assert!(sessions.idle_at("abandoned", generation).await);
        let replacement = sessions
            .begin("replacement".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        assert_eq!(replacement.generation(), 1);
        assert!(sessions.current("abandoned").await.is_none());
    }

    #[tokio::test]
    async fn bounded_registry_rejects_oversized_retained_state() {
        let sessions = SessionRegistry::with_limits(2, 64).unwrap();
        let mut oversized = facts();
        oversized.canonical = serde_json::json!({"input": "x".repeat(256)});
        assert!(
            sessions
                .begin("large".into(), oversized, HeaderMap::new(), None)
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn adaptive_reuse_requires_a_completed_post_idle_provider_turn() {
        let sessions = SessionRegistry::default();
        let first = sessions
            .begin("reuse".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap()
            .complete();
        assert!(sessions.mark_idle_boundary("reuse", first.generation).await);
        assert_eq!(
            sessions
                .adaptive_checkpoint_state("reuse", first.generation)
                .await,
            Some(AdaptiveCheckpointState::ObservedReuse(0))
        );

        let mut resumed = sessions
            .begin("reuse".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        // Merely beginning a request cannot create evidence; it must be a
        // completed provider-accounted foreground generation.
        resumed.record_post_idle_reuse();
        assert_eq!(
            resumed
                .facts()
                .and_then(|facts| facts.observed_cache_read_tokens),
            None
        );
        assert!(resumed.record_provider_usage(&Usage {
            input_tokens: 2_048,
            cache_read_tokens: 1_024,
            cache_read_reported: true,
            pricing_semantics: crate::model::UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
            ..Usage::default()
        }));
        assert_eq!(
            resumed
                .facts()
                .and_then(|facts| facts.observed_cache_read_tokens),
            None,
            "a provider bin is staged until the turn is recorded as post-idle reuse"
        );
        resumed.record_post_idle_reuse();
        assert_eq!(
            resumed
                .facts()
                .and_then(|facts| facts.observed_cache_read_tokens),
            Some(1_024)
        );
        let resumed = resumed.complete();
        assert!(
            sessions
                .mark_idle_boundary("reuse", resumed.generation)
                .await
        );
        assert_eq!(
            sessions
                .adaptive_checkpoint_state("reuse", resumed.generation)
                .await,
            Some(AdaptiveCheckpointState::ObservedReuse(1))
        );
    }

    #[tokio::test]
    async fn schema12_two_warm_reuses_precede_natural_miss() {
        let sessions = SessionRegistry::default();
        let facts_for_turn = |turn: usize| {
            let mut facts = admission_facts();
            let mut input = vec![serde_json::json!({
                "role": "user",
                "content": "schema12 base"
            })];
            for index in 0..turn {
                input.push(serde_json::json!({
                    "role": "assistant",
                    "content": format!("schema12 turn {index}")
                }));
            }
            let canonical = serde_json::json!({
                "model": "gpt-5.6-terra",
                "input": input
            });
            facts.source_lineage = source_lineage(ProviderKind::OpenAiResponses, &canonical)
                .expect("schema12 test lineage");
            facts.canonical = canonical;
            facts
        };
        let mut initial = sessions
            .begin("schema12".into(), facts_for_turn(0), HeaderMap::new(), None)
            .await
            .unwrap();
        assert_eq!(
            initial.observe_cache_usage(&openai_usage(0)),
            CacheObservation::None
        );
        assert!(initial.record_provider_usage(&openai_usage(0)));
        let mut completed = initial.complete();

        for expected_reuses in 1..=2 {
            assert!(
                sessions
                    .mark_idle_boundary("schema12", completed.generation)
                    .await
            );
            let mut resumed = sessions
                .begin(
                    "schema12".into(),
                    facts_for_turn(expected_reuses),
                    HeaderMap::new(),
                    None,
                )
                .await
                .unwrap();
            let usage = openai_usage(30_000);
            assert_eq!(resumed.observe_cache_usage(&usage), CacheObservation::Hit);
            assert!(resumed.record_provider_usage(&usage));
            resumed.record_post_idle_reuse();
            completed = resumed.complete();
            assert_eq!(
                sessions
                    .adaptive_checkpoint_state("schema12", completed.generation)
                    .await,
                Some(AdaptiveCheckpointState::ObservedReuse(
                    expected_reuses as i64,
                ))
            );
        }

        // The third registered boundary is the natural-expiry probe. It must
        // arm only after the two positive post-idle cache-hit reuses above.
        assert!(
            sessions
                .mark_idle_boundary("schema12", completed.generation)
                .await
        );
        let mut miss = sessions
            .begin("schema12".into(), facts_for_turn(3), HeaderMap::new(), None)
            .await
            .unwrap();
        let usage = openai_usage(0);
        assert_eq!(
            miss.observe_cache_usage(&usage),
            CacheObservation::VerifiedBurst
        );
        assert!(miss.record_provider_usage(&usage));
        miss.record_post_idle_reuse();
        let miss = miss.complete();
        assert_eq!(
            sessions
                .adaptive_checkpoint_state("schema12", miss.generation)
                .await,
            Some(AdaptiveCheckpointState::ObservedReuse(3))
        );
    }

    #[tokio::test]
    async fn initial_cache_miss_does_not_erase_post_idle_cache_evidence() {
        let sessions = SessionRegistry::default();
        let mut initial = sessions
            .begin(
                "admission".into(),
                admission_facts(),
                HeaderMap::new(),
                None,
            )
            .await
            .unwrap();
        assert!(initial.record_provider_usage(&openai_usage(0)));
        assert_eq!(
            initial
                .facts()
                .and_then(|facts| facts.observed_cache_read_tokens),
            None,
            "non-idle usage cannot become admission evidence"
        );
        let initial = initial.complete();
        assert!(
            sessions
                .mark_idle_boundary("admission", initial.generation)
                .await
        );

        let mut resumed = sessions
            .begin(
                "admission".into(),
                admission_facts(),
                HeaderMap::new(),
                None,
            )
            .await
            .unwrap();
        assert!(resumed.record_provider_usage(&openai_usage(30_000)));
        assert_eq!(
            resumed
                .facts()
                .and_then(|facts| facts.observed_cache_read_tokens),
            None,
            "post-idle evidence is staged until the turn completes"
        );
        resumed.record_post_idle_reuse();
        assert_eq!(
            resumed
                .facts()
                .and_then(|facts| facts.observed_cache_read_tokens),
            Some(30_000)
        );
        let resumed = resumed.complete();
        assert!(
            sessions
                .mark_idle_boundary("admission", resumed.generation)
                .await
        );
        assert_eq!(
            sessions
                .adaptive_checkpoint_state("admission", resumed.generation)
                .await,
            Some(AdaptiveCheckpointState::ObservedReuse(1))
        );
    }

    #[tokio::test]
    async fn cumulative_provider_bins_are_idle_exact_lineage_evidence() {
        let sessions = SessionRegistry::default();
        let mut first = sessions
            .begin("mix".into(), admission_facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        assert!(first.record_provider_usage(&openai_usage(0)));
        let first = first.complete();
        let observed = sessions
            .observed_provider_usage("mix", first.generation)
            .await
            .expect("completed provider bins should be retained");
        assert_eq!(observed.observation_count, 1);
        assert_eq!(observed.input_tokens, 40_000);
        assert_eq!(observed.cache_read_tokens, 0);

        let mut second = sessions
            .begin("mix".into(), admission_facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        assert!(second.record_provider_usage(&openai_usage(30_000)));
        let second = second.complete();
        let observed = sessions
            .observed_provider_usage("mix", second.generation)
            .await
            .expect("same lineage keeps cumulative bins");
        assert_eq!(observed.observation_count, 2);
        assert_eq!(observed.input_tokens, 80_000);
        assert_eq!(observed.cache_read_tokens, 30_000);

        // A branch cannot inherit the old session's cache economics.
        let branch = serde_json::json!({
            "model":"gpt-5.6-terra",
            "input":[
                {"role":"user","content":"different branch"},
                {"role":"assistant","content":"new"}
            ]
        });
        let branch = sessions
            .begin("mix".into(), facts_for(branch), HeaderMap::new(), None)
            .await
            .unwrap()
            .complete();
        assert!(
            sessions
                .observed_provider_usage("mix", branch.generation)
                .await
                .is_none()
        );

        // A missing cache-read field permanently invalidates this lineage;
        // it is not silently treated as an observed zero.
        let mut missing = sessions
            .begin("mix".into(), admission_facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        assert!(missing.record_provider_usage(&Usage {
            input_tokens: 40_000,
            cache_read_reported: false,
            pricing_semantics: crate::model::UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
            ..Usage::default()
        }));
        let missing = missing.complete();
        assert!(
            sessions
                .observed_provider_usage("mix", missing.generation)
                .await
                .is_none()
        );
    }

    #[tokio::test]
    async fn post_idle_admission_uses_max_cache_read_not_zero_biased_minimum() {
        let sessions = SessionRegistry::default();
        let first = sessions
            .begin(
                "max-evidence".into(),
                admission_facts(),
                HeaderMap::new(),
                None,
            )
            .await
            .unwrap()
            .complete();
        assert!(
            sessions
                .mark_idle_boundary("max-evidence", first.generation)
                .await
        );

        let mut miss = sessions
            .begin(
                "max-evidence".into(),
                admission_facts(),
                HeaderMap::new(),
                None,
            )
            .await
            .unwrap();
        assert!(miss.record_provider_usage(&openai_usage(0)));
        miss.record_post_idle_reuse();
        let miss = miss.complete();
        assert!(
            sessions
                .mark_idle_boundary("max-evidence", miss.generation)
                .await
        );

        let mut hit = sessions
            .begin(
                "max-evidence".into(),
                admission_facts(),
                HeaderMap::new(),
                None,
            )
            .await
            .unwrap();
        assert!(hit.record_provider_usage(&openai_usage(30_000)));
        hit.record_post_idle_reuse();
        assert_eq!(
            hit.facts()
                .and_then(|facts| facts.observed_cache_read_tokens),
            Some(30_000),
            "the lower-savings, cache-friendlier sample must win"
        );
        let _hit = hit.complete();

        // This turn is not post-idle. Neither a hit nor a miss may change the
        // count or the conservative cache-bin maximum.
        let mut ordinary = sessions
            .begin(
                "max-evidence".into(),
                admission_facts(),
                HeaderMap::new(),
                None,
            )
            .await
            .unwrap();
        assert!(ordinary.record_provider_usage(&openai_usage(0)));
        ordinary.record_post_idle_reuse();
        assert_eq!(
            ordinary
                .facts()
                .and_then(|facts| facts.observed_cache_read_tokens),
            Some(30_000)
        );
        let ordinary = ordinary.complete();
        assert_eq!(
            sessions
                .adaptive_checkpoint_state("max-evidence", ordinary.generation)
                .await,
            Some(AdaptiveCheckpointState::ObservedReuse(2))
        );
    }

    #[tokio::test]
    async fn adaptive_never_recompacts_an_active_checkpoint_lineage() {
        let sessions = SessionRegistry::default();
        let mut generation = sessions
            .begin("checkpointed".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        let number = generation.generation();
        generation
            .activate(ActiveCheckpoint {
                generation: number,
                value: recovered(generation.facts().unwrap().source_lineage.clone()).value,
                source_lineage: generation.facts().unwrap().source_lineage.clone(),
            })
            .unwrap();
        let completed = generation.complete();
        assert!(
            sessions
                .mark_idle_boundary("checkpointed", completed.generation)
                .await
        );
        assert_eq!(
            sessions
                .adaptive_checkpoint_state("checkpointed", completed.generation)
                .await,
            Some(AdaptiveCheckpointState::ActiveCheckpoint)
        );
    }

    #[tokio::test]
    async fn adaptive_idle_admission_is_one_shot_and_skips_an_active_checkpoint() {
        let sessions = SessionRegistry::default();
        let first = sessions
            .begin("one-hour".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap()
            .complete();

        assert!(
            sessions
                .take_adaptive_idle_compaction("one-hour", first.generation)
                .await
        );
        assert!(
            !sessions
                .take_adaptive_idle_compaction("one-hour", first.generation)
                .await
        );

        let mut checkpointed = sessions
            .begin("one-hour".into(), facts(), HeaderMap::new(), None)
            .await
            .unwrap();
        let generation = checkpointed.generation();
        checkpointed
            .activate(ActiveCheckpoint {
                generation,
                value: recovered(checkpointed.facts().unwrap().source_lineage.clone()).value,
                source_lineage: checkpointed.facts().unwrap().source_lineage.clone(),
            })
            .unwrap();
        let checkpointed = checkpointed.complete();
        assert!(
            !sessions
                .take_adaptive_idle_compaction("one-hour", checkpointed.generation)
                .await
        );
    }
}
