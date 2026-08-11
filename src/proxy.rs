//! Loopback reverse proxy. Streaming bodies are forwarded byte-for-byte.
use crate::{
    checkpoint::{checkpoint_cost_micro_usd, request_economic_decision, validate},
    config::{CompactionPolicy, Config},
    model::{Checkpoint, RequestFacts, Usage},
    provider::{adapter, contains_sensitive_state_for_provider, kind_for_path},
    scheduler::Scheduler,
    sessions::{CacheObservation, SessionRegistry},
    store::{CheckpointRecoveryRequest, Store, metrics::MetricEvent},
};
use axum::{
    Router,
    body::{Body, to_bytes},
    extract::State,
    http::{HeaderMap, Method, Request, Response, StatusCode},
    response::IntoResponse,
    routing::{get, post},
};
use bytes::Bytes;
use futures_util::{Stream, StreamExt};
use std::{
    future::Future,
    net::{IpAddr, SocketAddr},
    pin::Pin,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    task::{Context, Poll},
    time::Duration,
};
use tokio_util::sync::CancellationToken;

/// Adaptive's cache-expiry policy is deliberately temporal. Provider cache
/// counters are outcome accounting only and cannot shorten, postpone, or veto
/// this one-hour boundary.
pub const ADAPTIVE_IDLE_COMPACTION_SECS: u64 = 60 * 60;

#[derive(Clone)]
pub struct ProxyState {
    pub config: Arc<Config>,
    pub client: reqwest::Client,
    pub sessions: SessionRegistry,
    pub scheduler: Scheduler,
    pub store: Store,
    pub shutdown: CancellationToken,
    pub codex_identity: bool,
    /// A failed durable write fails closed until a later write succeeds.
    pub persistence_healthy: Arc<AtomicBool>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum OpenAiRoute {
    Api,
    ChatGptCodex,
}

/// Route only from explicit protocol metadata, never credential contents.
/// Codex attaches `chatgpt-account-id` for ChatGPT OAuth; API-key requests do
/// not.  Missing/contradictory metadata is rejected rather than guessed.
fn openai_route(headers: &HeaderMap) -> Result<OpenAiRoute, &'static str> {
    let chatgpt = headers
        .get("chatgpt-account-id")
        .is_some_and(|value| !value.as_bytes().is_empty());
    let api_key = headers.contains_key("x-api-key") || headers.contains_key("api-key");
    let bearer = headers.contains_key(http::header::AUTHORIZATION);
    match (chatgpt, api_key, bearer) {
        (true, false, true) => Ok(OpenAiRoute::ChatGptCodex),
        (false, _, true) | (false, true, false) => Ok(OpenAiRoute::Api),
        (true, _, false) | (true, true, _) => Err("ambiguous OpenAI authentication route"),
        (false, false, false) => Err("missing OpenAI authentication metadata"),
    }
}

fn upstream_target<'a>(
    kind: crate::model::ProviderKind,
    headers: &HeaderMap,
    config: &'a Config,
) -> Result<(&'a str, &'static str), &'static str> {
    match kind {
        crate::model::ProviderKind::OpenAiResponses => match openai_route(headers)? {
            OpenAiRoute::Api => Ok((&config.openai_url, "/v1/responses")),
            OpenAiRoute::ChatGptCodex => Ok((&config.chatgpt_codex_url, "/responses")),
        },
        crate::model::ProviderKind::OpenAiChat => match openai_route(headers)? {
            OpenAiRoute::Api => Ok((&config.openai_url, "/v1/chat/completions")),
            OpenAiRoute::ChatGptCodex => Err("ChatGPT Codex supports Responses requests only"),
        },
        crate::model::ProviderKind::AnthropicMessages => {
            Ok((&config.anthropic_url, "/v1/messages"))
        }
    }
}

fn checkpoint_target<'a>(
    kind: crate::model::ProviderKind,
    headers: &HeaderMap,
    config: &'a Config,
) -> Result<(&'a str, &'static str), &'static str> {
    match kind {
        crate::model::ProviderKind::OpenAiResponses => match openai_route(headers)? {
            OpenAiRoute::Api => Ok((&config.openai_url, "/v1/responses/compact")),
            OpenAiRoute::ChatGptCodex => Ok((&config.chatgpt_codex_url, "/responses/compact")),
        },
        _ => upstream_target(kind, headers, config),
    }
}

fn api_prompt_cache_controls_allowed(
    kind: crate::model::ProviderKind,
    headers: &HeaderMap,
) -> bool {
    matches!(kind, crate::model::ProviderKind::OpenAiResponses)
        && matches!(openai_route(headers), Ok(OpenAiRoute::Api))
}

pub fn router(state: ProxyState) -> Router {
    Router::new()
        .route("/health", get(health))
        .route("/v1/models", get(models))
        .route("/v1/responses", post(handle))
        .route("/v1/chat/completions", post(handle))
        .route("/v1/messages", post(handle))
        .with_state(state)
}

async fn models() -> impl IntoResponse {
    axum::Json(serde_json::json!({
        "models": []
    }))
}

async fn health(State(state): State<ProxyState>) -> impl IntoResponse {
    let persistence = state.persistence_healthy.load(Ordering::Acquire)
        && state.store.writer_probe_async().await.is_ok();
    (
        if persistence {
            StatusCode::OK
        } else {
            StatusCode::SERVICE_UNAVAILABLE
        },
        axum::Json(serde_json::json!({
            "schema_version": 1,
            "ready": persistence,
            "persistence": persistence,
            "profile_ready": true,
            "version": env!("CARGO_PKG_VERSION"),
            "config_fingerprint": state.config.fingerprint(),
            "database": state.config.state_dir.join("metrics.sqlite").display().to_string()
        })),
    )
}

pub fn forward_headers(headers: &HeaderMap) -> HeaderMap {
    let connection_named: Vec<_> = headers
        .get("connection")
        .and_then(|v| v.to_str().ok())
        .into_iter()
        .flat_map(|v| v.split(','))
        .map(|v| v.trim().to_ascii_lowercase())
        .collect();
    let mut output = HeaderMap::new();
    for (key, value) in headers {
        let name = key.as_str().to_ascii_lowercase();
        if !connection_named.iter().any(|x| x == &name)
            && !matches!(
                name.as_str(),
                "x-cash-burst-session-id"
                    | "host"
                    // Cash Burst must inspect provider-native terminal events
                    // for accounting. Negotiating a compressed upstream body
                    // would make those bytes opaque while the downstream
                    // client could still decode them successfully.
                    | "accept-encoding"
                    | "connection"
                    | "keep-alive"
                    | "proxy-authenticate"
                    | "proxy-authorization"
                    | "te"
                    | "trailer"
                    | "transfer-encoding"
                    | "upgrade"
            )
        {
            output.insert(key.clone(), value.clone());
        }
    }
    output
}

async fn handle(State(state): State<ProxyState>, request: Request<Body>) -> Response<Body> {
    if state.shutdown.is_cancelled() {
        return (StatusCode::SERVICE_UNAVAILABLE, "daemon shutting down").into_response();
    }
    if request.method() != Method::POST {
        return (StatusCode::METHOD_NOT_ALLOWED, "POST required").into_response();
    }
    if request
        .headers()
        .iter()
        .map(|(k, v)| k.as_str().len() + v.as_bytes().len())
        .sum::<usize>()
        > 64 * 1024
    {
        return (
            StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE,
            "request headers exceed limit",
        )
            .into_response();
    }
    let path = request.uri().path().to_owned();
    let Some(kind) = kind_for_path(&path) else {
        return (StatusCode::NOT_FOUND, "unsupported endpoint").into_response();
    };
    // Inspect explicit private identity before removing it from the upstream
    // copy.  The private header must never leave the loopback proxy.
    let request_headers = request.headers().clone();
    let mut headers = forward_headers(&request_headers);
    let body = match to_bytes(request.into_body(), state.config.request_limit).await {
        Ok(v) => v,
        Err(_) => {
            return (
                StatusCode::PAYLOAD_TOO_LARGE,
                "request body exceeds configured limit",
            )
                .into_response();
        }
    };
    let json: serde_json::Value = match serde_json::from_slice(&body) {
        Ok(v) => v,
        Err(_) => return (StatusCode::BAD_REQUEST, "request must be JSON").into_response(),
    };
    let provider = adapter(kind, state.codex_identity);
    let mut facts = match provider.inspect_request(&json, &request_headers) {
        Ok(v) => v,
        Err(e) => return (StatusCode::BAD_REQUEST, e).into_response(),
    };
    let sensitive_state = matches!(state.config.compaction_policy, CompactionPolicy::Adaptive)
        && contains_sensitive_state_for_provider(facts.provider, &json);
    if sensitive_state {
        // Set the synchronous admission intent immediately after classifying
        // the body and before any scheduler cancellation, persistence, or
        // session await. A concurrently waking checkpoint must see this gate
        // before it can reserve a provider attempt; the body itself is never
        // retained in the intent.
        state
            .sessions
            .mark_sensitive_intent(&facts.session_id, facts.provider, &facts.model);
    }
    let configured_ttl = if matches!(
        facts.provider,
        crate::model::ProviderKind::AnthropicMessages
    ) {
        state.config.anthropic_ttl_secs
    } else {
        state.config.openai_ttl_secs
    };
    if state.config.ttl_is_explicit(facts.provider) {
        facts.ttl_secs = configured_ttl;
        facts.profile.ttl_secs = configured_ttl;
    }
    facts.profile = match state
        .config
        .model_profile(facts.provider, &facts.model, facts.ttl_secs)
    {
        Ok(profile) => profile,
        Err(e) => return (StatusCode::BAD_REQUEST, e).into_response(),
    };
    facts.profile.cache_write_price_known &= facts.cache_write_price_known;
    facts.recent_turns = state.config.recent_turns;
    if let Err(error) = provider.refresh_estimates(&mut facts) {
        return (StatusCode::BAD_REQUEST, error).into_response();
    }
    state.scheduler.cancel(&facts.session_id).await;
    if !state.persistence_healthy.load(Ordering::Acquire) {
        if state.store.writer_probe_async().await.is_ok() {
            state.persistence_healthy.store(true, Ordering::Release);
        } else {
            return (
                StatusCode::SERVICE_UNAVAILABLE,
                "persistence recovery required",
            )
                .into_response();
        }
    }
    if sensitive_state
        && state
            .store
            .invalidate_checkpoint(
                &facts.session_id,
                &format!("{:?}", facts.provider),
                &facts.model,
            )
            .await
            .is_err()
    {
        state.persistence_healthy.store(false, Ordering::Release);
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            "sensitive state recovery required",
        )
            .into_response();
    }
    let recovered = match state.store.recover_checkpoint(CheckpointRecoveryRequest {
        session_id: facts.session_id.clone(),
        provider: format!("{:?}", facts.provider),
        model: facts.model.clone(),
        now: now_secs(),
    }) {
        Ok(value) => value.map(|value| value.checkpoint),
        Err(_) => {
            state.persistence_healthy.store(false, Ordering::Release);
            return (
                StatusCode::SERVICE_UNAVAILABLE,
                "persistence recovery required",
            )
                .into_response();
        }
    };
    // The no-compaction control must be full-context: it may observe traffic
    // for provider accounting but never activates or rewrites from a saved
    // checkpoint.
    let recovered =
        if sensitive_state || matches!(state.config.compaction_policy, CompactionPolicy::None) {
            None
        } else {
            recovered
        };
    let mut guard = match state
        .sessions
        .begin_with_sensitivity(
            facts.session_id.clone(),
            facts.clone(),
            checkpoint_headers(&headers),
            recovered,
            sensitive_state,
        )
        .await
    {
        Ok(guard) => guard,
        Err(_) => return (StatusCode::SERVICE_UNAVAILABLE, "session unavailable").into_response(),
    };
    // A sensitive foreground can have waited for an already-accepted
    // checkpoint attempt. That attempt may have committed durable state after
    // the pre-begin invalidation above. Likewise, a replay/branch may have
    // invalidated a volatile checkpoint during begin. In either case remove
    // the matching durable row after the wait and before any rewrite decision.
    if (sensitive_state || guard.checkpoint_invalidated())
        && state
            .store
            .invalidate_checkpoint(
                &facts.session_id,
                &format!("{:?}", facts.provider),
                &facts.model,
            )
            .await
            .is_err()
    {
        state.persistence_healthy.store(false, Ordering::Release);
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            "sensitive state recovery required",
        )
            .into_response();
    }
    if sensitive_state {
        // This is a local zero-provider-work outcome.  The original request
        // remains byte-for-byte eligible for forwarding below; only Adaptive
        // checkpoint/native-compaction work is suppressed.
        record_background(&state, &facts, "checkpoint", "sensitive_state_skip", None).await;
    }
    let mut upstream_json = match guard.active_checkpoint() {
        Some(checkpoint) => match provider.rewrite_request(
            &facts,
            &checkpoint.value,
            checkpoint.source_lineage.item_count,
        ) {
            Ok(v) => v,
            Err(_) => {
                return (
                    StatusCode::CONFLICT,
                    "validated checkpoint cannot safely rewrite this request",
                )
                    .into_response();
            }
        },
        None => json,
    };
    // Adaptive never changes a foreground request to probe, preserve, or
    // infer cache state. Its one provider operation is the standalone
    // compaction scheduled after a full idle hour.
    let native_compaction_requested = false;
    // GPT-5.6 explicit prompt caching is metadata-only: derive a stable,
    // keyed session cache key and mark one reusable prefix breakpoint on the
    // official API route. The ChatGPT OAuth Responses-lite route is a
    // different provider surface: the smallest accepted control is its
    // caller-supplied `prompt_cache_key`; it rejects API-only options and
    // breakpoints. Preserve that native key untouched rather than injecting
    // fields the route cannot accept.
    let mut cache_controls_changed = false;
    // Generic clients' private header is deliberately not promoted to a
    // provider-visible cache key: doing so would rewrite otherwise untouched
    // traffic. Codex/explicit callers already carry the native key and opt in
    // to these GPT-5.6 controls.
    if !sensitive_state
        && api_prompt_cache_controls_allowed(kind, &request_headers)
        && upstream_json.get("prompt_cache_key").is_some()
    {
        let stable_key = state.store.session_hash(&facts.session_id);
        let prepared = match provider.prepare_prompt_cache(&facts, &upstream_json, &stable_key) {
            Ok(value) => value,
            Err(_) => {
                return (StatusCode::BAD_REQUEST, "invalid prompt cache controls").into_response();
            }
        };
        cache_controls_changed = prepared != upstream_json;
        upstream_json = prepared;
    }
    // Parsing is only for inspection.  An unrewritten client request must
    // retain its exact bytes (whitespace, key ordering, and numeric spelling)
    // when no provider-native cache metadata was added.
    let rewritten = guard.active_checkpoint().is_some();
    if rewritten {
        let mut forwarded_facts = facts.clone();
        forwarded_facts.canonical = upstream_json.clone();
        if provider.refresh_estimates(&mut forwarded_facts).is_err()
            || guard.set_forwarded_facts(forwarded_facts).is_err()
        {
            return (
                StatusCode::CONFLICT,
                "rewritten request state cannot be retained safely",
            )
                .into_response();
        }
    }
    let upstream_body = if !rewritten && !native_compaction_requested && !cache_controls_changed {
        body
    } else {
        match serde_json::to_vec(&upstream_json) {
            Ok(v) => Bytes::from(v),
            Err(_) => {
                return (StatusCode::BAD_REQUEST, "request cannot be serialized").into_response();
            }
        }
    };
    // Rewriting changes the byte length; reqwest must generate a fresh
    // Content-Length rather than forwarding the client's original value.
    if rewritten || native_compaction_requested || cache_controls_changed {
        headers.remove(http::header::CONTENT_LENGTH);
    }
    let (base, upstream_path) = match upstream_target(kind, &request_headers, &state.config) {
        Ok(target) => target,
        Err(message) => return (StatusCode::BAD_REQUEST, message).into_response(),
    };
    let client = match upstream_client(base, &state.config).await {
        Ok(client) => client,
        Err(_) => {
            return (StatusCode::BAD_GATEWAY, "upstream address rejected").into_response();
        }
    };
    let upstream = match send_with_header_timeout(
        client
            .post(format!("{}{}", base.trim_end_matches('/'), upstream_path))
            .headers(headers)
            .body(upstream_body),
        &state.config,
    )
    .await
    {
        Ok(v) => v,
        Err(_) => return (StatusCode::BAD_GATEWAY, "upstream unavailable").into_response(),
    };
    let status = upstream.status();
    let response_headers = forward_headers(upstream.headers());
    if !facts.stream {
        let bytes = match tokio::time::timeout(
            Duration::from_secs(state.config.upstream_request_timeout_secs),
            bounded_response(upstream, state.config.response_limit),
        )
        .await
        .ok()
        .and_then(Result::ok)
        {
            Some(v) => v,
            None => {
                return (StatusCode::BAD_GATEWAY, "upstream response interrupted").into_response();
            }
        };
        if status.is_success() {
            if let Ok(value) = serde_json::from_slice::<serde_json::Value>(&bytes) {
                if provider.successful_response(&value) {
                    let estimate = estimates(&facts, &upstream_json);
                    let usage = provider.usage_from_json(&value);
                    let native_checkpoint = if native_compaction_requested {
                        provider
                            .native_compaction_checkpoint(&value)
                            .unwrap_or_default()
                    } else {
                        None
                    };
                    let native_observed =
                        native_checkpoint.is_some() || provider.native_compaction_observed(&value);
                    complete_success(
                        &state,
                        facts,
                        guard,
                        usage,
                        estimate,
                        NativeCompactionResult {
                            requested: native_compaction_requested,
                            observed: native_observed,
                            checkpoint: native_checkpoint,
                        },
                    )
                    .await;
                }
            }
        }
        return response(status, &response_headers, Body::from(bytes));
    }
    // A provider error is never successful activity, even if its body happens
    // to look like an SSE terminal event.
    if !status.is_success() {
        return response(
            status,
            &response_headers,
            Body::from_stream(upstream.bytes_stream()),
        );
    }
    let completion = StreamCompletion {
        state: state.clone(),
        facts: facts.clone(),
        guard: Some(guard),
        parser: SseParser::new(facts.provider, state.config.sse_partial_event_limit, false),
        estimate: estimates(&facts, &upstream_json),
        native_compaction_requested,
        failed: false,
    };
    response(
        status,
        &response_headers,
        Body::from_stream(Tee {
            inner: Box::pin(IdleStream::new(
                upstream.bytes_stream(),
                Duration::from_secs(state.config.upstream_stream_idle_timeout_secs),
            )),
            completion: Arc::new(Mutex::new(completion)),
        }),
    )
}

async fn complete_success(
    state: &ProxyState,
    facts: RequestFacts,
    mut guard: crate::sessions::GenerationGuard,
    usage: Option<Usage>,
    estimate: RequestEstimate,
    native: NativeCompactionResult,
) {
    let cache_observation = usage.as_ref().map_or(CacheObservation::None, |usage| {
        guard.observe_cache_usage(usage)
    });
    if let Some(usage) = usage.as_ref() {
        // Preserve provider bins for the ordinary outcome ledger. They are
        // intentionally not an Adaptive admission input.
        let _ = guard.record_provider_usage(usage);
    }
    // Provider bins are only known after the response completes. Use the
    // generation's current facts for accounting; the decoder snapshot passed
    // into this function predates those bins and is retained only for lineage
    // and scheduling identity.
    let accounting_facts = guard.facts().cloned().unwrap_or(facts.clone());
    let recorded = record(
        state,
        &accounting_facts,
        usage,
        estimate,
        cache_observation,
        native.requested,
        native.observed,
    )
    .await;
    if recorded {
        if let Some(checkpoint) = native.checkpoint {
            let _ = install_native_checkpoint(state, &facts, &mut guard, checkpoint).await;
        }
    }
    let completed = guard.complete();
    schedule_checkpoint(state.clone(), facts.session_id, completed.generation).await;
}

struct NativeCompactionResult {
    requested: bool,
    observed: bool,
    checkpoint: Option<Checkpoint>,
}

async fn install_native_checkpoint(
    state: &ProxyState,
    facts: &RequestFacts,
    guard: &mut crate::sessions::GenerationGuard,
    checkpoint: Checkpoint,
) -> bool {
    if checkpoint.provider_native_output.is_empty()
        || facts.source_lineage.item_count == 0
        || guard.active_checkpoint().is_some()
    {
        return false;
    }
    let created_at = now_secs();
    let activation = crate::store::CheckpointActivation {
        session_id: facts.session_id.clone(),
        provider: format!("{:?}", facts.provider),
        model: facts.model.clone(),
        generation: guard.generation(),
        created_at,
        expires_at: created_at.saturating_add(
            i64::try_from(state.config.checkpoint_retention_secs).unwrap_or(i64::MAX),
        ),
        checkpoint,
        source_lineage: facts.source_lineage.clone(),
        provenance: format!("{}:native_foreground_compaction", facts.profile.name),
    };
    let active = match state
        .store
        .activate_checkpoint_without_event(activation)
        .await
    {
        Ok(active) => active,
        Err(_) => {
            state.persistence_healthy.store(false, Ordering::Release);
            return false;
        }
    };
    state.persistence_healthy.store(true, Ordering::Release);
    guard.activate(active).is_ok()
}

async fn schedule_checkpoint(state: ProxyState, id: String, generation: u64) {
    if matches!(state.config.compaction_policy, CompactionPolicy::None) {
        return;
    }
    let Some((scheduled_facts, _)) = state.sessions.idle_snapshot(&id, generation).await else {
        return;
    };
    let after = checkpoint_delay(&state.config, &scheduled_facts);
    if after.is_zero() {
        return;
    }
    state
        .scheduler
        .clone()
        .schedule_with_permit(id.clone(), generation, after, move |expected, permit| {
            let state = state.clone();
            let id = id.clone();
            async move { checkpoint_once(state, id, expected, permit).await }
        })
        .await;
}

fn checkpoint_delay(config: &Config, facts: &RequestFacts) -> Duration {
    if matches!(config.compaction_policy, CompactionPolicy::Adaptive) {
        return Duration::from_secs(ADAPTIVE_IDLE_COMPACTION_SECS);
    }
    let margin = if matches!(
        facts.provider,
        crate::model::ProviderKind::AnthropicMessages
    ) {
        config.safety_margin_anthropic_secs
    } else {
        config.safety_margin_openai_secs
    };
    Duration::from_secs(facts.ttl_secs.saturating_sub(margin))
}

async fn checkpoint_once(
    state: ProxyState,
    id: String,
    generation: u64,
    permit: crate::scheduler::TaskPermit,
) {
    if state.shutdown.is_cancelled() {
        return;
    }
    if !state.persistence_healthy.load(Ordering::Acquire) {
        return;
    }
    let Some((facts, headers)) = state.sessions.idle_snapshot(&id, generation).await else {
        return;
    };
    if state.sessions.sensitive_state(&id, generation).await
        || state
            .sessions
            .sensitive_intent(&id, facts.provider, &facts.model)
    {
        // The admission metric is recorded when the sensitive foreground
        // request begins.  Do not make a provider call or emit a second row
        // while the scheduler observes this blocked generation.
        return;
    }
    if matches!(state.config.compaction_policy, CompactionPolicy::KeepWarm) {
        if !facts.keep_warm_safe {
            record_background(&state, &facts, "keep_warm", "unsafe_stateful_skip", None).await;
            return;
        }
        // Deliberately synthetic and evaluation-only. The adapter has proved
        // this payload is non-persistent and tool-free; other requests are
        // skipped rather than described as side-effect-free.
        keep_warm_once(&state, &facts, headers).await;
        return;
    }
    if facts.source_lineage.item_count == 0 {
        record_background(&state, &facts, "checkpoint", "schema_error", None).await;
        return;
    }
    let profile = &facts.profile;
    let economic_estimate = if matches!(state.config.compaction_policy, CompactionPolicy::Adaptive)
    {
        // Exactly one attempt is admitted at the temporal boundary. Cache
        // usage and projected savings remain ledger data, never a live veto.
        if !state
            .sessions
            .take_adaptive_idle_compaction(&id, generation)
            .await
        {
            return;
        }
        None
    } else {
        let decision = request_economic_decision(&facts);
        if matches!(state.config.compaction_policy, CompactionPolicy::Always) {
            // Always is the explicit control: with no configured hurdle it
            // must still exercise the provider path even when the observed
            // request is below Adaptive's minimum. A positive configured
            // hurdle remains an opt-in safety rail and rejects conservatively
            // when the request cannot prove it.
            let enforce_hurdle = decision
                .as_ref()
                .is_some_and(|decision| decision.required_savings_micro_usd > 0);
            if decision.is_none()
                || (enforce_hurdle && !decision.as_ref().is_some_and(|d| d.accepted))
            {
                record_background(&state, &facts, "checkpoint", "economic_reject", None).await;
                return;
            }
        }
        decision
    };
    let provider = adapter(facts.provider, state.codex_identity);
    let request = match provider.checkpoint_request(&facts) {
        Ok(v) => v,
        Err(_) => {
            record_background(&state, &facts, "checkpoint", "schema_error", None).await;
            return;
        }
    };
    let (base, path) = match checkpoint_target(facts.provider, &headers, &state.config) {
        Ok(target) => target,
        Err(_) => {
            record_background(&state, &facts, "checkpoint", "transport_error", None).await;
            return;
        }
    };
    let client = match upstream_client(base, &state.config).await {
        Ok(client) => client,
        Err(_) => {
            return record_background(&state, &facts, "checkpoint", "transport_error", None).await;
        }
    };
    // Native Responses compaction is unary regardless of the foreground
    // transport.  Do not negotiate SSE or forward a streaming request flag.
    let headers = if matches!(facts.provider, crate::model::ProviderKind::OpenAiResponses) {
        headers
    } else {
        background_headers(headers, &facts)
    };
    // Freeze this idle generation before accepting the provider attempt. A
    // foreground request that arrives after acceptance waits on the lease in
    // `SessionRegistry::begin_with_sensitivity`; it can therefore consume a
    // completed checkpoint without racing the durable activation.
    let Some(lease) = state.sessions.reserve_activation(&id, generation).await else {
        record_background(&state, &facts, "checkpoint", "transport_error", None).await;
        return;
    };
    // Re-check session sensitivity after all bounded local admission work.
    // The synchronous intent is checked atomically with permit acceptance
    // below, closing the causal ordering window between the initial idle
    // check and the provider-facing attempt.
    if state.sessions.sensitive_state(&id, generation).await {
        let _ = lease.finish(None).await;
        return;
    }
    // The scheduler may still cancel admission work up to this exact point.
    // Once accepted, the callback must drain to one terminal metric instead
    // of being aborted by foreground ingress or shutdown cancellation.
    if !state
        .sessions
        .admit_checkpoint(&id, facts.provider, &facts.model, || permit.accept())
    {
        let _ = lease.finish(None).await;
        return;
    }
    // The permit is now accepted, so this callback owns provider I/O.  Do not
    // select it against daemon shutdown: dropping the request future here can
    // leave the provider/relay with an incomplete attempt and no truthful
    // terminal accounting.  The configured header timeout bounds connection
    // and response-header arrival; body consumption below applies the
    // configured body/stream-idle bounds.
    let response = send_with_header_timeout(
        client
            .post(format!("{}{}", base.trim_end_matches('/'), path))
            .headers(headers)
            .json(&request),
        &state.config,
    )
    .await;
    let response = match response {
        Ok(r) if r.status().is_success() => r,
        Ok(r) => {
            finish_checkpoint_failure(&state, &facts, lease, status_outcome(r.status()), None)
                .await;
            return;
        }
        Err(_) => {
            finish_checkpoint_failure(&state, &facts, lease, "transport_error", None).await;
            return;
        }
    };
    // As above, once the response headers arrive the body must be drained to
    // the configured body/stream-idle timeout, even if shutdown is already in
    // progress.  This preserves the provider's actual terminal status and
    // usage instead of synthesizing a local shutdown error.
    let response_json = consume_background_response(
        response,
        BackgroundResponseOptions {
            kind: facts.provider,
            provider: provider.as_ref(),
            config: &state.config,
            expect_sse: !matches!(facts.provider, crate::model::ProviderKind::OpenAiResponses)
                && facts.stream,
            limit: state.config.checkpoint_response_limit,
            require_usage: false,
            expectation: if matches!(facts.provider, crate::model::ProviderKind::OpenAiResponses) {
                BackgroundResponseExpectation::NativeOpenAiCheckpoint
            } else {
                BackgroundResponseExpectation::Ordinary
            },
        },
    )
    .await;
    let response_json = match response_json {
        Ok(value) => value,
        Err(BackgroundReadError::Transport) => {
            finish_checkpoint_failure(&state, &facts, lease, "transport_error", None).await;
            return;
        }
        Err(BackgroundReadError::SchemaSse) => {
            finish_checkpoint_failure(&state, &facts, lease, "schema_error_sse", None).await;
            return;
        }
        Err(BackgroundReadError::SchemaJson) => {
            finish_checkpoint_failure(&state, &facts, lease, "schema_error_json", None).await;
            return;
        }
        Err(BackgroundReadError::Provider(usage)) => {
            finish_checkpoint_failure(&state, &facts, lease, "provider_error", usage).await;
            return;
        }
    };
    let terminal_usage = response_json.usage.clone();
    let provider_checkpoint = match provider.checkpoint_from_json(&response_json.body) {
        Ok(v) => v,
        Err(_) => {
            finish_checkpoint_failure(
                &state,
                &facts,
                lease,
                checkpoint_schema_outcome(response_json.streamed),
                terminal_usage,
            )
            .await;
            return;
        }
    };
    let checkpoint_bytes = match serde_json::to_vec(&provider_checkpoint) {
        Ok(v) => v,
        Err(_) => {
            finish_checkpoint_failure(
                &state,
                &facts,
                lease,
                checkpoint_schema_outcome(response_json.streamed),
                terminal_usage,
            )
            .await;
            return;
        }
    };
    // Provider-native compaction is an opaque encrypted context item, not the
    // small plaintext summary used by chat/Anthropic adapters. The response
    // body was already read through the configured checkpoint bound, so do
    // not reapply the legacy 64 KiB summary limit to a valid native payload.
    let checkpoint_limit = if provider_checkpoint.provider_native_output.is_empty() {
        64 * 1024
    } else {
        state.config.checkpoint_response_limit
    };
    let checkpoint = match validate(&checkpoint_bytes, checkpoint_limit, 8 * 1024) {
        Ok(v) => v,
        Err(_) => {
            finish_checkpoint_failure(
                &state,
                &facts,
                lease,
                checkpoint_schema_outcome(response_json.streamed),
                terminal_usage,
            )
            .await;
            return;
        }
    };
    let usage = response_json.usage;
    let (cost, counting_method) = match usage
        .as_ref()
        .map(|usage| checkpoint_cost_micro_usd(usage, profile))
    {
        Some(Some(cost)) => (cost, "provider_reported_usage"),
        Some(None) => (0, "provider_reported_usage; pricing_unavailable"),
        None => (
            economic_estimate
                .as_ref()
                .map_or(0, |decision| decision.checkpoint_cost_micro_usd),
            if economic_estimate.is_some() {
                "conservative_local_checkpoint_estimate; usage_unavailable"
            } else {
                "usage_unavailable; pricing_unavailable"
            },
        ),
    };
    let mut event = MetricEvent::from_usage(&facts, usage.unwrap_or_default());
    event.event_kind = "checkpoint".into();
    event.outcome = "success".into();
    event.checkpoint_cost_micro_usd = cost;
    event.counting_method = counting_method.into();
    event.pricing_profile_version = profile.name.clone();
    let created_at = now_secs();
    // The lease spans the provider attempt, durable CAS, and volatile
    // activation, preventing a newer request from invalidating a checkpoint
    // after it has been accepted or reached disk.
    let activation = crate::store::CheckpointActivation {
        session_id: id.clone(),
        provider: format!("{:?}", lease.facts().provider),
        model: lease.facts().model.clone(),
        generation,
        created_at,
        expires_at: created_at.saturating_add(
            i64::try_from(state.config.checkpoint_retention_secs).unwrap_or(i64::MAX),
        ),
        checkpoint,
        source_lineage: facts.source_lineage.clone(),
        provenance: format!("{}:provider_native_compaction", profile.name),
    };
    match state
        .store
        .activate_checkpoint_async(activation, event)
        .await
    {
        Ok(active) => {
            state.persistence_healthy.store(true, Ordering::Release);
            if lease.finish(Some(active)).await.is_err() {
                state.persistence_healthy.store(false, Ordering::Release);
            }
        }
        Err(_) => {
            let _ = lease.finish(None).await;
            state.persistence_healthy.store(false, Ordering::Release);
            // The store has already rejected the activation write.  Do not
            // enqueue a second, doomed metric write: it can consume the first
            // writer probe that must prove recovery before another request is
            // admitted.
        }
    }
}

async fn keep_warm_once(state: &ProxyState, facts: &RequestFacts, headers: HeaderMap) {
    let (base, path) = match upstream_target(facts.provider, &headers, &state.config) {
        Ok(target) => target,
        Err(_) => {
            return record_background(state, facts, "keep_warm", "transport_error", None).await;
        }
    };
    // This is a separate evaluation request, never an injected conversation
    // turn.  Its cacheable prefix is the exact canonical provider request
    // from the completed user turn.  Do not inject a turn or change transport:
    // Codex uses SSE and cache eligibility depends on the exact prefix.
    let body = facts.canonical.clone();
    let headers = background_headers(headers, facts);
    let client = match upstream_client(base, &state.config).await {
        Ok(client) => client,
        Err(_) => {
            return record_background(state, facts, "keep_warm", "transport_error", None).await;
        }
    };
    let response = match send_with_header_timeout(
        client
            .post(format!("{}{}", base.trim_end_matches('/'), path))
            .headers(headers)
            .json(&body),
        &state.config,
    )
    .await
    {
        Ok(response) if response.status().is_success() => response,
        Ok(response) => {
            return record_background(
                state,
                facts,
                "keep_warm",
                status_outcome(response.status()),
                None,
            )
            .await;
        }
        Err(_) => {
            return record_background(state, facts, "keep_warm", "transport_error", None).await;
        }
    };
    let provider = adapter(facts.provider, state.codex_identity);
    let value = match consume_background_response(
        response,
        BackgroundResponseOptions {
            kind: facts.provider,
            provider: provider.as_ref(),
            config: &state.config,
            expect_sse: facts.stream,
            limit: state.config.response_limit,
            require_usage: true,
            expectation: BackgroundResponseExpectation::Ordinary,
        },
    )
    .await
    {
        Ok(value) => value,
        Err(BackgroundReadError::Transport) => {
            return record_background(state, facts, "keep_warm", "transport_error", None).await;
        }
        Err(BackgroundReadError::SchemaSse) => {
            return record_background(state, facts, "keep_warm", "schema_error_sse", None).await;
        }
        Err(BackgroundReadError::SchemaJson) => {
            return record_background(state, facts, "keep_warm", "schema_error_json", None).await;
        }
        Err(BackgroundReadError::Provider(usage)) => {
            return record_background(state, facts, "keep_warm", "provider_error", usage).await;
        }
    };
    record_background(state, facts, "keep_warm", "success", value.usage).await;
}

fn status_outcome(status: reqwest::StatusCode) -> &'static str {
    if status.is_client_error() {
        "status_4xx"
    } else {
        "status_5xx"
    }
}

fn checkpoint_schema_outcome(stream: bool) -> &'static str {
    if stream {
        "schema_error_sse"
    } else {
        "schema_error_json"
    }
}

async fn record_background(
    state: &ProxyState,
    facts: &RequestFacts,
    kind: &str,
    outcome: &str,
    usage: Option<Usage>,
) {
    let (cost, counting_method) = match usage.as_ref() {
        Some(usage) => match checkpoint_cost_micro_usd(usage, &facts.profile) {
            Some(cost) => (
                cost,
                "provider_reported_usage+configured_pricing; background_operation",
            ),
            None => (
                0,
                "provider_reported_usage; pricing_unavailable; background_operation",
            ),
        },
        None => (0, "usage_unavailable; background_operation"),
    };
    let iteration_suffix = usage
        .as_ref()
        .filter(|usage| usage.iteration_count > 1)
        .map_or_else(String::new, |usage| {
            format!(";provider_iterations={}", usage.iteration_count)
        });
    let mut event = MetricEvent::from_usage(facts, usage.unwrap_or_default());
    event.event_kind = kind.into();
    event.outcome = outcome.into();
    event.checkpoint_cost_micro_usd = cost;
    event.counting_method = format!("{counting_method}{iteration_suffix}");
    event.pricing_profile_version = facts.profile.name.clone();
    if state.store.record_usage_async(event).await.is_err() {
        state.persistence_healthy.store(false, Ordering::Release);
    }
}

/// Record exactly one terminal result for an accepted checkpoint attempt and
/// release the session's in-flight reservation.  Keeping these operations in
/// one helper makes every provider/transport/schema failure fail closed while
/// still unblocking the real foreground request.
async fn finish_checkpoint_failure(
    state: &ProxyState,
    facts: &RequestFacts,
    lease: crate::sessions::ActivationLease,
    outcome: &str,
    usage: Option<Usage>,
) {
    record_background(state, facts, "checkpoint", outcome, usage).await;
    let _ = lease.finish(None).await;
}

enum BackgroundReadError {
    Transport,
    /// A malformed or incomplete SSE terminal; no body content is persisted.
    SchemaSse,
    /// A malformed or incomplete JSON response; no body content is persisted.
    SchemaJson,
    Provider(Option<Usage>),
}

struct BackgroundResponse {
    body: serde_json::Value,
    usage: Option<Usage>,
    streamed: bool,
}

#[derive(Clone, Copy)]
enum BackgroundResponseExpectation {
    Ordinary,
    /// `/responses/compact` returns a provider-native compaction envelope,
    /// not an ordinary Responses completion.  Its semantic validation belongs
    /// to `checkpoint_from_json`; this gate admits only a compact envelope and
    /// never relaxes provider-error handling.
    NativeOpenAiCheckpoint,
}

struct BackgroundResponseOptions<'a> {
    kind: crate::model::ProviderKind,
    provider: &'a dyn crate::provider::ProviderAdapter,
    config: &'a Config,
    expect_sse: bool,
    limit: usize,
    require_usage: bool,
    expectation: BackgroundResponseExpectation,
}

async fn consume_background_response(
    response: reqwest::Response,
    options: BackgroundResponseOptions<'_>,
) -> Result<BackgroundResponse, BackgroundReadError> {
    let BackgroundResponseOptions {
        kind,
        provider,
        config,
        expect_sse,
        limit,
        require_usage,
        expectation,
    } = options;
    let sse = expect_sse
        || response
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| {
                v.split(';')
                    .next()
                    .is_some_and(|mime| mime.trim().eq_ignore_ascii_case("text/event-stream"))
            });
    if !sse {
        let bytes = tokio::time::timeout(
            Duration::from_secs(config.upstream_request_timeout_secs),
            bounded_response(response, limit),
        )
        .await
        .map_err(|_| BackgroundReadError::Transport)?
        .map_err(|_| BackgroundReadError::Transport)?;
        let value = serde_json::from_slice(&bytes).map_err(|_| BackgroundReadError::SchemaJson)?;
        let usage = provider.usage_from_json(&value);
        if !background_response_success(kind, provider, &value, expectation) {
            return Err(if is_provider_error(&value) {
                BackgroundReadError::Provider(usage)
            } else {
                BackgroundReadError::SchemaJson
            });
        }
        return match (require_usage, usage) {
            (true, None) => Err(BackgroundReadError::SchemaJson),
            (_, Some(usage)) => Ok(BackgroundResponse {
                body: value,
                usage: Some(usage),
                streamed: false,
            }),
            (false, None) => Ok(BackgroundResponse {
                body: value,
                usage: None,
                streamed: false,
            }),
        };
    }
    let mut parser = SseParser::new(kind, config.sse_partial_event_limit, true);
    let mut stream = response.bytes_stream();
    let mut total = 0usize;
    while let Some(chunk) = tokio::time::timeout(
        Duration::from_secs(config.upstream_stream_idle_timeout_secs),
        stream.next(),
    )
    .await
    .map_err(|_| BackgroundReadError::Transport)?
    {
        let chunk = chunk.map_err(|_| BackgroundReadError::Transport)?;
        total = total
            .checked_add(chunk.len())
            .filter(|n| *n <= limit)
            .ok_or(BackgroundReadError::Transport)?;
        parser
            .push(&chunk)
            .map_err(|_| BackgroundReadError::SchemaSse)?;
    }
    if parser.error {
        return Err(BackgroundReadError::Provider(parser.usage));
    }
    if !parser.terminal {
        return Err(BackgroundReadError::SchemaSse);
    }
    let body = parser.terminal_body.ok_or(BackgroundReadError::SchemaSse)?;
    let usage = parser.usage.or_else(|| provider.usage_from_json(&body));
    match (require_usage, usage) {
        (true, None) => Err(BackgroundReadError::SchemaSse),
        (_, Some(usage)) => Ok(BackgroundResponse {
            body,
            usage: Some(usage),
            streamed: true,
        }),
        (false, None) => Ok(BackgroundResponse {
            body,
            usage: None,
            streamed: true,
        }),
    }
}

fn background_response_success(
    kind: crate::model::ProviderKind,
    provider: &dyn crate::provider::ProviderAdapter,
    value: &serde_json::Value,
    expectation: BackgroundResponseExpectation,
) -> bool {
    if is_provider_error(value) {
        return false;
    }
    match expectation {
        BackgroundResponseExpectation::Ordinary => provider.successful_response(value),
        BackgroundResponseExpectation::NativeOpenAiCheckpoint => {
            matches!(kind, crate::model::ProviderKind::OpenAiResponses)
                && native_openai_compaction_envelope(value)
        }
    }
}

fn native_openai_compaction_envelope(value: &serde_json::Value) -> bool {
    value
        .get("output")
        .and_then(serde_json::Value::as_array)
        .filter(|output| !output.is_empty())
        .or_else(|| {
            value
                .pointer("/response/output")
                .and_then(serde_json::Value::as_array)
                .filter(|output| !output.is_empty())
        })
        .is_some()
}

fn is_provider_error(value: &serde_json::Value) -> bool {
    [Some(value), value.get("response")]
        .into_iter()
        .flatten()
        .any(|value| {
            value.get("error").is_some_and(|error| !error.is_null())
                || matches!(
                    value.get("object").and_then(serde_json::Value::as_str),
                    Some("error")
                )
                || matches!(
                    value.get("type").and_then(serde_json::Value::as_str),
                    Some("error" | "response.failed")
                )
                || value.get("status").and_then(serde_json::Value::as_str) == Some("failed")
        })
}
#[derive(Clone, Copy)]
struct RequestEstimate {
    original: i64,
    forwarded: i64,
}

fn estimates(facts: &RequestFacts, forwarded: &serde_json::Value) -> RequestEstimate {
    let original = crate::provider::estimated_tokens(&facts.canonical);
    let forwarded = crate::provider::estimated_tokens(forwarded);
    RequestEstimate {
        original,
        forwarded,
    }
}

async fn record(
    state: &ProxyState,
    facts: &RequestFacts,
    usage: Option<Usage>,
    estimate: RequestEstimate,
    cache_observation: CacheObservation,
    native_compaction_requested: bool,
    native_compaction_observed: bool,
) -> bool {
    if let Some(usage) = usage {
        let iteration_count = usage.iteration_count;
        let gross = crate::checkpoint::estimated_gross_savings_from_usage(
            facts,
            &usage,
            estimate.original,
            estimate.forwarded,
        );
        let mut event = MetricEvent::from_usage(facts, usage);
        event.estimated_uncompacted_input_tokens = estimate.original;
        event.estimated_forwarded_input_tokens = estimate.forwarded;
        event.estimated_avoided_tokens =
            estimate.original.saturating_sub(estimate.forwarded).max(0);
        event.estimated_gross_savings_micro_usd = gross;
        event.pricing_profile_version = facts.profile.name.clone();
        let cache_label = match cache_observation {
            CacheObservation::Hit => ";cache_hit",
            CacheObservation::VerifiedBurst => ";verified_cache_burst",
            CacheObservation::None => "",
        };
        let native_label = if native_compaction_observed {
            event.outcome = "native_compaction_observed".into();
            ";native_compaction_observed"
        } else if native_compaction_requested {
            event.outcome = "native_compaction_requested".into();
            ";native_compaction_requested"
        } else {
            ""
        };
        if matches!(cache_observation, CacheObservation::VerifiedBurst)
            && !native_compaction_requested
            && !native_compaction_observed
        {
            event.outcome = "verified_cache_burst".into();
        } else if matches!(cache_observation, CacheObservation::Hit)
            && !native_compaction_requested
            && !native_compaction_observed
        {
            event.outcome = "cache_hit".into();
        }
        event.counting_method = format!(
            "provider_reported_usage+conservative_bytes_div_3_estimate{cache_label}{native_label}{}",
            if iteration_count > 1 {
                format!(";provider_iterations={iteration_count}")
            } else {
                String::new()
            }
        );
        let result = state.store.record_usage_async(event).await;
        if result.is_err() {
            state.persistence_healthy.store(false, Ordering::Release);
            false
        } else {
            state.persistence_healthy.store(true, Ordering::Release);
            true
        }
    } else {
        false
    }
}
fn now_secs() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs() as i64)
}

async fn bounded_response(mut response: reqwest::Response, limit: usize) -> Result<Bytes, ()> {
    let mut output = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| ())? {
        let next = output.len().checked_add(chunk.len()).ok_or(())?;
        if next > limit {
            return Err(());
        }
        output.extend_from_slice(&chunk);
    }
    Ok(Bytes::from(output))
}

async fn send_with_header_timeout(
    request: reqwest::RequestBuilder,
    config: &Config,
) -> Result<reqwest::Response, ()> {
    match tokio::time::timeout(
        Duration::from_secs(config.upstream_connect_timeout_secs),
        request.send(),
    )
    .await
    {
        Ok(result) => result.map_err(|_| ()),
        Err(_) => Err(()),
    }
}

async fn upstream_client(base: &str, config: &Config) -> Result<reqwest::Client, String> {
    let url = url::Url::parse(base).map_err(|_| "invalid upstream URL")?;
    let host = url.host_str().ok_or("upstream URL requires a host")?;
    if url.username() != "" || url.password().is_some() {
        return Err("upstream URL must not contain credentials".into());
    }
    if url.scheme() != "https" && !config.allow_private_upstreams {
        return Err("upstream URL must use HTTPS".into());
    }
    let official = matches!(host, "api.openai.com" | "api.anthropic.com" | "chatgpt.com");
    if !official
        && !config
            .upstream_allow_hosts
            .iter()
            .any(|allowed| allowed == host)
    {
        return Err("upstream host is not allowed".into());
    }
    let port = url
        .port_or_known_default()
        .ok_or("upstream URL requires a port")?;
    let addresses: Vec<SocketAddr> = if let Ok(ip) = host.parse::<IpAddr>() {
        vec![SocketAddr::new(ip, port)]
    } else {
        tokio::net::lookup_host((host, port))
            .await
            .map_err(|_| "upstream host resolution failed")?
            .collect()
    };
    if addresses.is_empty()
        || (!config.allow_private_upstreams
            && addresses
                .iter()
                .any(|address| crate::config::private_address(address.ip())))
    {
        return Err("upstream host resolves to a forbidden address".into());
    }
    reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .resolve_to_addrs(host, &addresses)
        // Header arrival is separately bounded at the call site.  Do not set
        // reqwest's whole-request timeout: it aborts healthy long SSE runs.
        .connect_timeout(Duration::from_secs(config.upstream_connect_timeout_secs))
        .build()
        .map_err(|_| "unable to construct upstream client".into())
}
fn response(status: reqwest::StatusCode, headers: &HeaderMap, body: Body) -> Response<Body> {
    let mut response = Response::new(body);
    *response.status_mut() =
        StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
    *response.headers_mut() = headers.clone();
    response
}

struct SseParser {
    buffer: Vec<u8>,
    usage: Option<Usage>,
    terminal: bool,
    terminal_body: Option<serde_json::Value>,
    native_compaction_observed: bool,
    native_compaction_items: Vec<serde_json::Value>,
    native_compaction_invalid: bool,
    error: bool,
    provider: crate::model::ProviderKind,
    max_partial_event_bytes: usize,
    retain_terminal_body: bool,
}
impl SseParser {
    fn new(
        provider: crate::model::ProviderKind,
        max_partial_event_bytes: usize,
        retain_terminal_body: bool,
    ) -> Self {
        Self {
            buffer: Vec::new(),
            usage: None,
            terminal: false,
            terminal_body: None,
            native_compaction_observed: false,
            native_compaction_items: Vec::new(),
            native_compaction_invalid: false,
            error: false,
            provider,
            max_partial_event_bytes,
            retain_terminal_body,
        }
    }
    fn push(&mut self, bytes: &[u8]) -> Result<(), ()> {
        for byte in bytes {
            // Do not grow a partial record beyond its configured bound.  The
            // delimiter is a fixed <=4 byte allowance, and parsed data borrows
            // this buffer rather than allocating/draining a second event.
            if self.buffer.len() == self.max_partial_event_bytes.saturating_add(3) {
                return Err(());
            }
            self.buffer.push(*byte);
            let Some(end) = sse_boundary(&self.buffer) else {
                continue;
            };
            let delimiter = if self.buffer[..end].ends_with(b"\r\n\r\n") {
                4
            } else {
                2
            };
            if end - delimiter > self.max_partial_event_bytes {
                return Err(());
            }
            let event = &self.buffer[..end];
            let event_name = event
                .split(|b| *b == b'\n')
                .map(|line| line.strip_suffix(b"\r").unwrap_or(line))
                .find_map(|line| line.strip_prefix(b"event:"))
                .map(|name| std::str::from_utf8(name).unwrap_or("").trim());
            let data = event
                .split(|b| *b == b'\n')
                .map(|line| line.strip_suffix(b"\r").unwrap_or(line))
                .filter_map(|line| line.strip_prefix(b"data:"))
                .map(|line| {
                    if line.first() == Some(&b' ') {
                        &line[1..]
                    } else {
                        line
                    }
                })
                .fold(Vec::new(), |mut data, line| {
                    if !data.is_empty() {
                        data.push(b'\n');
                    }
                    data.extend_from_slice(line);
                    data
                });
            if data == b"[DONE]" {
                // Responses completion is proved only by response.completed.
                self.terminal = matches!(self.provider, crate::model::ProviderKind::OpenAiChat);
            } else if let Ok(value) = serde_json::from_slice::<serde_json::Value>(&data) {
                let provider = adapter(self.provider, false);
                if provider.native_compaction_observed(&value) {
                    self.native_compaction_observed = true;
                }
                match provider.native_compaction_items(&value) {
                    Ok(Some(items)) => {
                        for item in items {
                            if !self
                                .native_compaction_items
                                .iter()
                                .any(|existing| existing == &item)
                            {
                                self.native_compaction_items.push(item);
                            }
                        }
                    }
                    Ok(None) => {}
                    Err(_) => self.native_compaction_invalid = true,
                }
                self.error |= is_provider_error(&value)
                    || matches!(event_name, Some("error" | "response.failed"));
                let terminal = event_name == Some("response.completed")
                    || match self.provider {
                        crate::model::ProviderKind::AnthropicMessages => {
                            value.get("type").and_then(serde_json::Value::as_str)
                                == Some("message_stop")
                        }
                        _ => {
                            value.get("type").and_then(serde_json::Value::as_str)
                                == Some("response.completed")
                        }
                    };
                if terminal {
                    self.terminal = true;
                    if self.retain_terminal_body {
                        // Background checkpoint extraction needs the
                        // bounded terminal envelope. Foreground streams
                        // retain only normalized usage counters.
                        self.terminal_body = Some(value.clone());
                    }
                }
                if let Some(usage) = adapter(self.provider, false).usage_from_json(&value) {
                    self.usage = Some(usage);
                }
            }
            self.buffer.clear();
        }
        if self.buffer.len() > self.max_partial_event_bytes {
            return Err(());
        }
        Ok(())
    }
    fn native_compaction_checkpoint(&self) -> Option<Checkpoint> {
        if self.native_compaction_invalid || self.native_compaction_items.is_empty() {
            return None;
        }
        Some(Checkpoint {
            facts: Vec::new(),
            decisions: Vec::new(),
            constraints: Vec::new(),
            open_tasks: Vec::new(),
            artifacts: Vec::new(),
            recent_context: String::new(),
            provider_native_output: self.native_compaction_items.clone(),
        })
    }
}
fn checkpoint_headers(headers: &HeaderMap) -> HeaderMap {
    const ALLOWED: &[&str] = &[
        "authorization",
        "x-api-key",
        "api-key",
        "anthropic-version",
        "anthropic-beta",
        "openai-organization",
        "openai-project",
        "openai-beta",
        // Route metadata, not a credential: retaining this is required to
        // send background Codex work back to the same ChatGPT upstream.
        "chatgpt-account-id",
    ];
    headers
        .iter()
        .filter(|(name, _)| ALLOWED.contains(&name.as_str()))
        .fold(HeaderMap::new(), |mut saved, (name, value)| {
            saved.insert(name.clone(), value.clone());
            saved
        })
}

/// Background work is derived from canonical request facts, not arbitrary
/// client headers.  A canonical streaming request must negotiate the same SSE
/// envelope as its foreground counterpart; a non-streaming request must not
/// accidentally inherit a client preference for SSE.
fn background_headers(mut headers: HeaderMap, facts: &RequestFacts) -> HeaderMap {
    if facts.stream {
        headers.insert(
            http::header::ACCEPT,
            http::HeaderValue::from_static("text/event-stream"),
        );
    } else {
        headers.remove(http::header::ACCEPT);
    }
    headers
}

fn sse_boundary(bytes: &[u8]) -> Option<usize> {
    bytes
        .windows(2)
        .position(|w| w == b"\n\n")
        .map(|p| p + 2)
        .or_else(|| {
            bytes
                .windows(4)
                .position(|w| w == b"\r\n\r\n")
                .map(|p| p + 4)
        })
}
struct StreamCompletion {
    state: ProxyState,
    facts: RequestFacts,
    guard: Option<crate::sessions::GenerationGuard>,
    parser: SseParser,
    estimate: RequestEstimate,
    native_compaction_requested: bool,
    failed: bool,
}
struct Tee {
    inner: Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>>,
    completion: Arc<Mutex<StreamCompletion>>,
}

fn finish_stream(done: &mut StreamCompletion) {
    if done.failed || done.parser.error || !done.parser.terminal {
        return;
    }
    let Some(guard) = done.guard.take() else {
        return;
    };
    let state = done.state.clone();
    let facts = done.facts.clone();
    let usage = done.parser.usage.take();
    let estimate = done.estimate;
    let native_compaction_requested = done.native_compaction_requested;
    let native_compaction_observed = done.parser.native_compaction_observed;
    let native_checkpoint = if native_compaction_requested {
        done.parser.native_compaction_checkpoint()
    } else {
        None
    };
    tokio::spawn(async move {
        complete_success(
            &state,
            facts,
            guard,
            usage,
            estimate,
            NativeCompactionResult {
                requested: native_compaction_requested,
                observed: native_compaction_observed,
                checkpoint: native_checkpoint,
            },
        )
        .await;
    });
}

struct IdleStream<S> {
    inner: S,
    idle: Duration,
    timer: Pin<Box<tokio::time::Sleep>>,
}

impl<S> IdleStream<S> {
    fn new(inner: S, idle: Duration) -> Self {
        Self {
            inner,
            idle,
            timer: Box::pin(tokio::time::sleep(idle)),
        }
    }
}

impl<S> Stream for IdleStream<S>
where
    S: Stream<Item = Result<Bytes, reqwest::Error>> + Unpin,
{
    type Item = Result<Bytes, std::io::Error>;

    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        match Pin::new(&mut self.inner).poll_next(cx) {
            Poll::Ready(Some(item)) => {
                let idle = self.idle;
                self.timer
                    .as_mut()
                    .reset(tokio::time::Instant::now() + idle);
                Poll::Ready(Some(item.map_err(std::io::Error::other)))
            }
            Poll::Ready(None) => Poll::Ready(None),
            Poll::Pending => match self.timer.as_mut().poll(cx) {
                Poll::Ready(()) => Poll::Ready(Some(Err(std::io::Error::new(
                    std::io::ErrorKind::TimedOut,
                    "upstream stream idle",
                )))),
                Poll::Pending => Poll::Pending,
            },
        }
    }
}
impl Stream for Tee {
    type Item = Result<Bytes, std::io::Error>;
    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let this = self.get_mut();
        match this.inner.as_mut().poll_next(cx) {
            Poll::Ready(Some(Ok(bytes))) => {
                if let Ok(mut done) = this.completion.lock() {
                    if done.parser.push(&bytes).is_err() {
                        done.failed = true;
                        done.guard.take();
                        return Poll::Ready(Some(Err(std::io::Error::other(
                            "SSE partial event exceeds configured limit",
                        ))));
                    }
                    // A provider-native terminal event is the success
                    // boundary. Codex may stop polling or the upstream may
                    // keep the SSE connection open after that event, so
                    // waiting for transport EOF loses valid usage/accounting.
                    finish_stream(&mut done);
                }
                Poll::Ready(Some(Ok(bytes)))
            }
            Poll::Ready(Some(Err(error))) => {
                if let Ok(mut done) = this.completion.lock() {
                    done.failed = true;
                    done.guard.take();
                }
                Poll::Ready(Some(Err(std::io::Error::other(error))))
            }
            Poll::Ready(None) => {
                if let Ok(mut done) = this.completion.lock() {
                    finish_stream(&mut done);
                }
                Poll::Ready(None)
            }
            Poll::Pending => Poll::Pending,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{
        ADAPTIVE_IDLE_COMPACTION_SECS, BackgroundResponseExpectation, OpenAiRoute, SseParser,
        api_prompt_cache_controls_allowed, background_response_success, checkpoint_delay,
        estimates, forward_headers, native_openai_compaction_envelope, openai_route,
        upstream_client, upstream_target,
    };
    use crate::{
        checkpoint::estimated_gross_savings_from_usage,
        config::{CompactionPolicy, Config},
        model::{ProviderKind, RequestFacts, Usage, UsagePricingSemantics},
        provider::{adapter, model_profile},
    };
    use axum::{Router, http::header::HOST, routing::post};
    use std::sync::{Arc, Mutex};
    #[test]
    fn codex_auth_routes_by_metadata_and_checkpoint_uses_the_same_target() {
        let config = Config::default();
        let mut api = http::HeaderMap::new();
        api.insert(
            http::header::AUTHORIZATION,
            http::HeaderValue::from_static("Bearer redacted"),
        );
        assert_eq!(openai_route(&api), Ok(OpenAiRoute::Api));
        assert_eq!(
            upstream_target(ProviderKind::OpenAiResponses, &api, &config)
                .unwrap()
                .1,
            "/v1/responses"
        );
        let mut api_key = http::HeaderMap::new();
        api_key.insert("x-api-key", http::HeaderValue::from_static("redacted"));
        assert_eq!(openai_route(&api_key), Ok(OpenAiRoute::Api));
        assert_eq!(
            upstream_target(ProviderKind::OpenAiResponses, &api_key, &config)
                .unwrap()
                .1,
            "/v1/responses"
        );
        let mut chatgpt = api.clone();
        chatgpt.insert(
            "chatgpt-account-id",
            http::HeaderValue::from_static("account"),
        );
        assert_eq!(openai_route(&chatgpt), Ok(OpenAiRoute::ChatGptCodex));
        assert_eq!(
            upstream_target(ProviderKind::OpenAiResponses, &chatgpt, &config)
                .unwrap()
                .1,
            "/responses"
        );
        assert!(upstream_target(ProviderKind::OpenAiChat, &chatgpt, &config).is_err());
        chatgpt.insert("x-api-key", http::HeaderValue::from_static("redacted"));
        assert!(openai_route(&chatgpt).is_err());
        assert!(openai_route(&http::HeaderMap::new()).is_err());
    }
    #[test]
    fn api_only_prompt_cache_controls_never_target_chatgpt_oauth() {
        let mut api = http::HeaderMap::new();
        api.insert(
            http::header::AUTHORIZATION,
            http::HeaderValue::from_static("Bearer redacted"),
        );
        assert!(api_prompt_cache_controls_allowed(
            ProviderKind::OpenAiResponses,
            &api
        ));
        api.insert(
            "chatgpt-account-id",
            http::HeaderValue::from_static("account"),
        );
        assert!(!api_prompt_cache_controls_allowed(
            ProviderKind::OpenAiResponses,
            &api
        ));
        assert!(!api_prompt_cache_controls_allowed(
            ProviderKind::OpenAiChat,
            &api
        ));
    }
    #[test]
    fn adaptive_idle_delay_is_fixed_at_one_hour_not_the_provider_ttl() {
        let mut config = Config::default();
        config.compaction_policy = CompactionPolicy::Adaptive;
        config.safety_margin_openai_secs = 59;
        let facts = RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "one-hour".into(),
            stream: false,
            ttl_secs: 60,
            whole_request_tokens: 4096,
            cacheable_prefix_tokens: 4096,
            estimated_compacted_input_tokens: 128,
            observed_total_input_tokens: None,
            observed_cache_read_tokens: None,
            observed_cache_write_tokens: None,
            cache_write_price_known: true,
            profile: model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", Some(60))
                .expect("known model"),
            canonical: serde_json::json!({"input": "stable"}),
            recent_turns: 0,
            source_lineage: crate::model::SourceLineage {
                digest: [7; 32],
                item_count: 1,
            },
            keep_warm_safe: false,
        };
        assert_eq!(
            checkpoint_delay(&config, &facts),
            std::time::Duration::from_secs(ADAPTIVE_IDLE_COMPACTION_SECS)
        );
        config.compaction_policy = CompactionPolicy::Always;
        assert_eq!(
            checkpoint_delay(&config, &facts),
            std::time::Duration::from_secs(1)
        );
    }
    #[test]
    fn fragmented_crlf_and_eof_require_terminal_event() {
        let mut parser = SseParser::new(ProviderKind::OpenAiResponses, 1024, false);
        parser.push(b"data: {\"type\":\"response.com").unwrap();
        parser.push(b"pleted\",\"usage\":{}}\r\n\r\n").unwrap();
        assert!(parser.terminal);
        assert!(parser.terminal_body.is_none());
        let mut truncated = SseParser::new(ProviderKind::OpenAiResponses, 1024, false);
        truncated
            .push(b"data: {\"type\":\"response.completed\"}")
            .unwrap();
        assert!(!truncated.terminal);
        let mut done = SseParser::new(ProviderKind::OpenAiResponses, 1024, false);
        done.push(b"data: [DONE]\n\n").unwrap();
        assert!(!done.terminal);
    }
    #[test]
    fn partial_event_limit_fails_closed_without_delimiter() {
        let mut parser = SseParser::new(ProviderKind::OpenAiResponses, 3, false);
        assert!(parser.push(b"data").is_err());
    }
    #[test]
    fn delimited_limit_is_checked_before_event_parsing_or_copying() {
        let mut exact = SseParser::new(ProviderKind::OpenAiResponses, 8, false);
        assert!(exact.push(b"data: x\n\n").is_ok());
        let mut giant = SseParser::new(ProviderKind::OpenAiResponses, 8, false);
        for fragment in [b"data: xx".as_slice(), b"xxxxxxxx\n", b"\n"] {
            if giant.push(fragment).is_err() {
                break;
            }
        }
        assert!(giant.push(b"\n").is_err());
        assert!(giant.buffer.len() <= 11);
    }

    #[test]
    fn native_compact_envelope_bypasses_ordinary_success_only_after_fail_closed_discrimination() {
        let provider = adapter(ProviderKind::OpenAiResponses, false);
        let envelope = serde_json::json!({
            "output": [{"type": "compaction", "encrypted_content": "opaque"}],
            "usage": {"input_tokens": 11, "output_tokens": 2}
        });
        assert!(native_openai_compaction_envelope(&envelope));
        assert!(background_response_success(
            ProviderKind::OpenAiResponses,
            provider.as_ref(),
            &envelope,
            BackgroundResponseExpectation::NativeOpenAiCheckpoint,
        ));
        assert!(provider.checkpoint_from_json(&envelope).is_ok());

        let invalid = serde_json::json!({"output": [{"type": "message"}]});
        assert!(native_openai_compaction_envelope(&invalid));
        assert!(background_response_success(
            ProviderKind::OpenAiResponses,
            provider.as_ref(),
            &invalid,
            BackgroundResponseExpectation::NativeOpenAiCheckpoint,
        ));
        assert!(provider.checkpoint_from_json(&invalid).is_err());

        let provider_error = serde_json::json!({
            "output": [{"type": "compaction", "encrypted_content": "opaque"}],
            "error": {"message": "denied"}
        });
        assert!(!background_response_success(
            ProviderKind::OpenAiResponses,
            provider.as_ref(),
            &provider_error,
            BackgroundResponseExpectation::NativeOpenAiCheckpoint,
        ));

        let missing_encrypted_content = serde_json::json!({
            "output": [{"type": "compaction"}]
        });
        assert!(native_openai_compaction_envelope(
            &missing_encrypted_content
        ));
        assert!(
            provider
                .checkpoint_from_json(&missing_encrypted_content)
                .is_err()
        );
    }

    #[test]
    fn request_savings_estimate_is_nonzero_only_when_rewrite_avoids_input() {
        let mut profile =
            model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap();
        profile.input_micro_usd_per_million_tokens = 1_000_000;
        let facts = RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "opaque".into(),
            stream: false,
            ttl_secs: 1800,
            whole_request_tokens: 300_000,
            cacheable_prefix_tokens: 300_000,
            estimated_compacted_input_tokens: 2048,
            observed_total_input_tokens: Some(300_000),
            observed_cache_read_tokens: None,
            observed_cache_write_tokens: None,
            cache_write_price_known: true,
            profile,
            canonical: serde_json::json!({"input": "x".repeat(900_000)}),
            recent_turns: 2,
            source_lineage: crate::model::SourceLineage {
                digest: [1; 32],
                item_count: 1,
            },
            keep_warm_safe: false,
        };
        let compact = estimates(&facts, &serde_json::json!({"input":"summary"}));
        assert!(compact.original > compact.forwarded);
        assert_eq!(
            estimated_gross_savings_from_usage(
                &facts,
                &Usage::default(),
                compact.original,
                compact.forwarded
            ),
            0,
            "before provider usage completes, gross savings must remain unknown"
        );
        let unchanged = estimates(&facts, &facts.canonical);
        assert_eq!(unchanged.original, unchanged.forwarded);
        assert_eq!(
            estimated_gross_savings_from_usage(
                &facts,
                &Usage {
                    input_tokens: 300_000,
                    cache_read_reported: true,
                    pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                    ..Usage::default()
                },
                unchanged.original,
                unchanged.forwarded,
            ),
            0
        );
    }

    #[test]
    fn completed_usage_prices_miss_hit_and_missing_bins_conservatively() {
        let mut profile =
            model_profile(ProviderKind::OpenAiResponses, "gpt-5.6-terra", None).unwrap();
        profile.input_micro_usd_per_million_tokens = 1_000_000;
        profile.cache_read_micro_usd_per_million_tokens = 100_000;
        let facts = RequestFacts {
            provider: ProviderKind::OpenAiResponses,
            model: "gpt-5.6-terra".into(),
            session_id: "cache-estimate".into(),
            stream: false,
            ttl_secs: 1800,
            whole_request_tokens: 300_000,
            cacheable_prefix_tokens: 300_000,
            estimated_compacted_input_tokens: 2048,
            observed_total_input_tokens: Some(300_000),
            observed_cache_read_tokens: Some(200_000),
            observed_cache_write_tokens: Some(0),
            cache_write_price_known: true,
            profile,
            canonical: serde_json::json!({"input": "x".repeat(900_000)}),
            recent_turns: 2,
            source_lineage: crate::model::SourceLineage {
                digest: [2; 32],
                item_count: 1,
            },
            keep_warm_safe: false,
        };
        let forwarded = serde_json::json!({"input":"summary"});
        let estimate = estimates(&facts, &forwarded);
        let miss = estimated_gross_savings_from_usage(
            &facts,
            &Usage {
                input_tokens: 300_000,
                cache_read_tokens: 0,
                cache_read_reported: true,
                pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                ..Usage::default()
            },
            estimate.original,
            estimate.forwarded,
        );
        let hit = estimated_gross_savings_from_usage(
            &facts,
            &Usage {
                input_tokens: 300_000,
                cache_read_tokens: 200_000,
                cache_read_reported: true,
                pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                ..Usage::default()
            },
            estimate.original,
            estimate.forwarded,
        );
        assert!(miss > hit && hit > 0);
        assert_eq!(
            estimated_gross_savings_from_usage(
                &facts,
                &Usage {
                    input_tokens: 300_000,
                    pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                    ..Usage::default()
                },
                estimate.original,
                estimate.forwarded,
            ),
            0,
            "missing cache-read telemetry fails closed"
        );
        assert_eq!(
            estimated_gross_savings_from_usage(
                &facts,
                &Usage {
                    input_tokens: 10,
                    cache_read_tokens: 11,
                    cache_read_reported: true,
                    pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
                    ..Usage::default()
                },
                estimate.original,
                estimate.forwarded,
            ),
            0,
            "inconsistent provider bins fail closed"
        );
    }

    #[tokio::test]
    #[allow(clippy::field_reassign_with_default)]
    async fn upstream_resolution_rejects_private_addresses_without_explicit_opt_in() {
        let mut config = Config::default();
        config.upstream_allow_hosts = vec!["127.0.0.1".into()];
        assert!(
            upstream_client("https://127.0.0.1:443", &config)
                .await
                .is_err()
        );
        config.allow_private_upstreams = true;
        assert!(
            upstream_client("http://127.0.0.1:8080", &config)
                .await
                .is_ok()
        );
    }

    #[tokio::test]
    #[allow(clippy::field_reassign_with_default)]
    async fn forwarding_strips_inbound_host_so_reqwest_uses_upstream_authority() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let (observed_tx, observed_rx) = tokio::sync::oneshot::channel();
        let observed_tx = Arc::new(Mutex::new(Some(observed_tx)));
        let app = Router::new().route(
            "/v1/responses",
            post(move |headers: http::HeaderMap| {
                let observed_tx = observed_tx.clone();
                async move {
                    if let Some(observed_tx) = observed_tx.lock().unwrap().take() {
                        let _ = observed_tx.send(
                            headers
                                .get(HOST)
                                .and_then(|value| value.to_str().ok())
                                .map(str::to_owned),
                        );
                    }
                    http::StatusCode::OK
                }
            }),
        );
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

        let mut inbound = http::HeaderMap::new();
        inbound.insert(HOST, http::HeaderValue::from_static("proxy.invalid"));
        let forwarded = forward_headers(&inbound);
        assert!(!forwarded.contains_key(HOST));

        let mut config = Config::default();
        config.allow_private_upstreams = true;
        config.upstream_allow_hosts = vec!["127.0.0.1".into()];
        let base = format!("http://{address}");
        let response = upstream_client(&base, &config)
            .await
            .unwrap()
            .post(format!("{base}/v1/responses"))
            .headers(forwarded)
            .body("{}")
            .send()
            .await
            .unwrap();
        assert!(response.status().is_success());
        assert_eq!(observed_rx.await.unwrap(), Some(address.to_string()));
        server.abort();
    }
}
