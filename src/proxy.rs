//! Loopback reverse proxy. Streaming bodies are forwarded byte-for-byte.
use crate::{
    checkpoint::{economic_gate, validate},
    config::Config,
    model::{ActiveCheckpoint, RequestFacts, Usage},
    provider::{adapter, kind_for_path},
    scheduler::Scheduler,
    sessions::SessionRegistry,
    store::{Store, metrics::MetricEvent},
};
use axum::{
    Router,
    body::{Body, to_bytes},
    extract::State,
    http::{HeaderMap, Method, Request, Response, StatusCode},
    response::IntoResponse,
    routing::post,
};
use bytes::Bytes;
use futures_util::Stream;
use std::{
    pin::Pin,
    sync::{Arc, Mutex},
    task::{Context, Poll},
    time::Duration,
};
use tokio_util::sync::CancellationToken;

#[derive(Clone)]
pub struct ProxyState {
    pub config: Arc<Config>,
    pub client: reqwest::Client,
    pub sessions: SessionRegistry,
    pub scheduler: Scheduler,
    pub store: Store,
    pub shutdown: CancellationToken,
    pub codex_identity: bool,
}
pub fn router(state: ProxyState) -> Router {
    Router::new()
        .route("/v1/responses", post(handle))
        .route("/v1/chat/completions", post(handle))
        .route("/v1/messages", post(handle))
        .with_state(state)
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
    let headers = forward_headers(request.headers());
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
    let facts = match provider.inspect_request(&json, &headers) {
        Ok(v) => v,
        Err(e) => return (StatusCode::BAD_REQUEST, e).into_response(),
    };
    let auth = headers
        .get("authorization")
        .and_then(|v| v.to_str().ok())
        .map(str::to_owned);
    state.scheduler.cancel(&facts.session_id).await;
    let guard = state
        .sessions
        .begin(facts.session_id.clone(), facts.clone(), auth)
        .await;
    let upstream_json = match guard.active_checkpoint() {
        Some(checkpoint) => match provider.rewrite_request(&facts, &checkpoint.value) {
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
    let upstream_body = match serde_json::to_vec(&upstream_json) {
        Ok(v) => v,
        Err(_) => return (StatusCode::BAD_REQUEST, "request cannot be serialized").into_response(),
    };
    let base = if matches!(kind, crate::model::ProviderKind::AnthropicMessages) {
        &state.config.anthropic_url
    } else {
        &state.config.openai_url
    };
    let upstream = match state
        .client
        .post(format!("{}{}", base.trim_end_matches('/'), path))
        .headers(headers)
        .body(upstream_body)
        .send()
        .await
    {
        Ok(v) => v,
        Err(_) => return (StatusCode::BAD_GATEWAY, "upstream unavailable").into_response(),
    };
    let status = upstream.status();
    let response_headers = forward_headers(upstream.headers());
    if !facts.stream {
        let bytes = match upstream.bytes().await {
            Ok(v) => v,
            Err(_) => {
                return (StatusCode::BAD_GATEWAY, "upstream response interrupted").into_response();
            }
        };
        if status.is_success() {
            complete_success(
                &state,
                facts,
                provider,
                guard,
                serde_json::from_slice(&bytes).ok(),
            )
            .await;
        }
        return response(status, &response_headers, Body::from(bytes));
    }
    let completion = StreamCompletion {
        state: state.clone(),
        facts: facts.clone(),
        provider,
        guard: Some(guard),
        parser: SseParser::default(),
        failed: false,
    };
    response(
        status,
        &response_headers,
        Body::from_stream(Tee {
            inner: Box::pin(upstream.bytes_stream()),
            completion: Arc::new(Mutex::new(completion)),
        }),
    )
}

async fn complete_success(
    state: &ProxyState,
    facts: RequestFacts,
    provider: Box<dyn crate::provider::ProviderAdapter>,
    guard: crate::sessions::GenerationGuard,
    usage: Option<serde_json::Value>,
) {
    if let Some(value) = usage {
        record(state, &facts, provider.usage_from_json(&value));
    }
    let completed = guard.complete();
    schedule_checkpoint(state.clone(), facts.session_id, completed.generation).await;
}
async fn schedule_checkpoint(state: ProxyState, id: String, generation: u64) {
    let Some((scheduled_facts, _)) = state.sessions.idle_snapshot(&id, generation).await else {
        return;
    };
    let ttl = scheduled_facts.ttl_secs;
    let margin = if matches!(
        scheduled_facts.provider,
        crate::model::ProviderKind::AnthropicMessages
    ) {
        state.config.safety_margin_anthropic_secs
    } else {
        state.config.safety_margin_openai_secs
    };
    let after = Duration::from_secs(ttl.saturating_sub(margin));
    if after.is_zero() {
        return;
    }
    state
        .scheduler
        .clone()
        .schedule(id.clone(), generation, after, move |expected| {
            let state = state.clone();
            let id = id.clone();
            async move { checkpoint_once(state, id, expected).await }
        })
        .await;
}
async fn checkpoint_once(state: ProxyState, id: String, generation: u64) {
    if state.shutdown.is_cancelled() {
        return;
    }
    let Some((facts, authorization)) = state.sessions.idle_snapshot(&id, generation).await else {
        return;
    };
    if !economic_gate(
        1,
        facts.cacheable_prefix_tokens,
        1,
        facts.cacheable_prefix_tokens,
        1,
    ) {
        return;
    }
    let provider = adapter(facts.provider, state.codex_identity);
    let request = match provider.checkpoint_request(&facts) {
        Ok(v) => v,
        Err(_) => return,
    };
    let base = if matches!(
        facts.provider,
        crate::model::ProviderKind::AnthropicMessages
    ) {
        &state.config.anthropic_url
    } else {
        &state.config.openai_url
    };
    let mut headers = HeaderMap::new();
    if let Ok(value) = authorization.parse() {
        headers.insert("authorization", value);
    }
    let path = match facts.provider {
        crate::model::ProviderKind::OpenAiResponses => "/v1/responses",
        crate::model::ProviderKind::OpenAiChat => "/v1/chat/completions",
        crate::model::ProviderKind::AnthropicMessages => "/v1/messages",
    };
    let response = match state
        .client
        .post(format!("{}{}", base.trim_end_matches('/'), path))
        .headers(headers)
        .json(&request)
        .send()
        .await
    {
        Ok(r) if r.status().is_success() => r,
        _ => return,
    };
    let bytes = match response.bytes().await {
        Ok(v) => v,
        Err(_) => return,
    };
    let checkpoint = match validate(&bytes, 64 * 1024, 8 * 1024) {
        Ok(v) => v,
        Err(_) => return,
    };
    if state
        .sessions
        .activate_if_current(
            &id,
            ActiveCheckpoint {
                generation,
                value: checkpoint,
            },
        )
        .await
        .is_ok()
    {
        record(
            &state,
            &facts,
            provider.usage_from_json(&serde_json::from_slice(&bytes).unwrap_or_default()),
        );
    }
}
fn record(state: &ProxyState, facts: &RequestFacts, usage: Option<Usage>) {
    if let Some(usage) = usage {
        let _ = state
            .store
            .record_usage(MetricEvent::from_usage(facts, usage));
    }
}
fn response(status: reqwest::StatusCode, headers: &HeaderMap, body: Body) -> Response<Body> {
    let mut response = Response::new(body);
    *response.status_mut() =
        StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
    *response.headers_mut() = headers.clone();
    response
}

#[derive(Default)]
struct SseParser {
    buffer: Vec<u8>,
    usage: Option<serde_json::Value>,
}
impl SseParser {
    fn push(&mut self, bytes: &[u8]) {
        self.buffer.extend_from_slice(bytes);
        while let Some(end) = self.buffer.windows(2).position(|w| w == b"\n\n") {
            let event: Vec<u8> = self.buffer.drain(..end + 2).collect();
            let data = event
                .split(|b| *b == b'\n')
                .filter_map(|line| line.strip_prefix(b"data:"))
                .map(|line| {
                    if line.first() == Some(&b' ') {
                        &line[1..]
                    } else {
                        line
                    }
                })
                .collect::<Vec<_>>()
                .join(&b'\n');
            if data != b"[DONE]" {
                if let Ok(value) = serde_json::from_slice(&data) {
                    self.usage = Some(value);
                }
            }
        }
    }
}
struct StreamCompletion {
    state: ProxyState,
    facts: RequestFacts,
    provider: Box<dyn crate::provider::ProviderAdapter>,
    guard: Option<crate::sessions::GenerationGuard>,
    parser: SseParser,
    failed: bool,
}
struct Tee {
    inner: Pin<Box<dyn Stream<Item = Result<Bytes, reqwest::Error>> + Send>>,
    completion: Arc<Mutex<StreamCompletion>>,
}
impl Stream for Tee {
    type Item = Result<Bytes, std::io::Error>;
    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let this = self.get_mut();
        match this.inner.as_mut().poll_next(cx) {
            Poll::Ready(Some(Ok(bytes))) => {
                if let Ok(mut done) = this.completion.lock() {
                    done.parser.push(&bytes);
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
                    if !done.failed {
                        if let Some(guard) = done.guard.take() {
                            let state = done.state.clone();
                            let facts = done.facts.clone();
                            let provider = std::mem::replace(
                                &mut done.provider,
                                adapter(facts.provider, false),
                            );
                            let usage = done.parser.usage.take();
                            tokio::spawn(async move {
                                complete_success(&state, facts, provider, guard, usage).await;
                            });
                        }
                    }
                }
                Poll::Ready(None)
            }
            Poll::Pending => Poll::Pending,
        }
    }
}
