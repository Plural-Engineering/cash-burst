//! Loopback-only Axum reverse proxy. Bodies are never logged or persisted here.
use crate::{
    config::Config,
    model::Usage,
    provider::{adapter, kind_for_path},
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
use futures_util::StreamExt;
use std::sync::Arc;
use tokio_util::sync::CancellationToken;
#[derive(Clone)]
pub struct ProxyState {
    pub config: Arc<Config>,
    pub client: reqwest::Client,
    pub sessions: SessionRegistry,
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
    let mut o = HeaderMap::new();
    for (k, v) in headers {
        let n = k.as_str().to_ascii_lowercase();
        if !matches!(
            n.as_str(),
            "x-cash-burst-session-id"
                | "connection"
                | "keep-alive"
                | "proxy-authenticate"
                | "proxy-authorization"
                | "te"
                | "trailer"
                | "transfer-encoding"
                | "upgrade"
        ) {
            o.insert(k.clone(), v.clone());
        }
    }
    o
}
async fn handle(State(s): State<ProxyState>, req: Request<Body>) -> Response<Body> {
    if s.shutdown.is_cancelled() {
        return (StatusCode::SERVICE_UNAVAILABLE, "daemon shutting down").into_response();
    }
    if req.method() != Method::POST {
        return (StatusCode::METHOD_NOT_ALLOWED, "POST required").into_response();
    }
    let path = req.uri().path().to_owned();
    let Some(kind) = kind_for_path(&path) else {
        return (StatusCode::NOT_FOUND, "unsupported endpoint").into_response();
    };
    let headers = forward_headers(req.headers());
    let body = match to_bytes(req.into_body(), s.config.request_limit).await {
        Ok(b) => b,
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
    let adapter = adapter(kind, s.codex_identity);
    let facts = match adapter.inspect_request(&json, &headers) {
        Ok(v) => v,
        Err(e) => return (StatusCode::BAD_REQUEST, e).into_response(),
    };
    let _guard = s.sessions.begin(facts.session_id.clone());
    let base = match kind {
        crate::model::ProviderKind::AnthropicMessages => &s.config.anthropic_url,
        _ => &s.config.openai_url,
    };
    let url = format!("{}{}", base.trim_end_matches('/'), path);
    let upstream = match s.client.post(url).headers(headers).body(body).send().await {
        Ok(x) => x,
        Err(_) => return (StatusCode::BAD_GATEWAY, "upstream unavailable").into_response(),
    };
    let status = upstream.status();
    let response_headers = forward_headers(upstream.headers());
    let stream = facts.stream;
    if !stream {
        let bytes = match upstream.bytes().await {
            Ok(v) => v,
            Err(_) => {
                return (StatusCode::BAD_GATEWAY, "upstream response interrupted").into_response();
            }
        };
        if status.is_success() {
            if let Ok(v) = serde_json::from_slice(&bytes) {
                record(&s, &facts, adapter.usage_from_json(&v));
            }
        }
        return response(status, &response_headers, Body::from(bytes));
    }
    let state = s.clone();
    let fact = facts.clone();
    let a = adapter;
    let accumulator = Arc::new(tokio::sync::Mutex::new(Vec::new()));
    let collect = accumulator.clone();
    let response_stream = upstream.bytes_stream().map(move |chunk| {
        if let Ok(ref b) = chunk {
            let collect = collect.clone();
            let b = b.clone();
            tokio::spawn(async move {
                let mut x = collect.lock().await;
                if x.len() < 1024 * 1024 {
                    x.extend_from_slice(&b)
                }
            });
        }
        chunk.map_err(std::io::Error::other)
    });
    let done = accumulator;
    tokio::spawn(async move {
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        let bytes = done.lock().await.clone();
        if let Ok(text) = std::str::from_utf8(&bytes) {
            for d in text.split("\n\n").filter_map(|x| x.strip_prefix("data: ")) {
                if let Ok(v) = serde_json::from_str(d) {
                    record(&state, &fact, a.usage_from_json(&v));
                }
            }
        }
    });
    response(
        status,
        &response_headers,
        Body::from_stream(response_stream),
    )
}
fn response(status: reqwest::StatusCode, headers: &HeaderMap, body: Body) -> Response<Body> {
    let mut r = Response::new(body);
    *r.status_mut() = StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
    *r.headers_mut() = headers.clone();
    r
}
fn record(s: &ProxyState, f: &crate::model::RequestFacts, u: Option<Usage>) {
    if let Some(u) = u {
        let _ = s.store.record_usage(MetricEvent::from_usage(f, u));
    }
}
