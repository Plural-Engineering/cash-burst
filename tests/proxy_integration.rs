//! Real loopback pipeline proof: client -> Cash Burst -> ephemeral upstream.
use axum::{
    Router,
    body::{Body, to_bytes},
    extract::State,
    http::{HeaderMap, HeaderName, HeaderValue, Request, StatusCode},
    response::Response,
    routing::any,
};
use cash_burst::{
    config::{CompactionPolicy, Config},
    model::{Checkpoint, ProviderKind},
    provider::source_lineage,
    proxy::{ProxyState, router},
    scheduler::Scheduler,
    sessions::SessionRegistry,
    store::{CheckpointActivation, CheckpointRecoveryRequest, Store, metrics::StatsFilter},
};
use futures_util::{StreamExt, stream};
use std::{
    collections::VecDeque,
    sync::{Arc, atomic::AtomicUsize},
    time::{Duration, Instant},
};
use tokio::{net::TcpListener, sync::Mutex, time::timeout};
use tokio_util::sync::CancellationToken;

#[derive(Clone)]
struct Fixture {
    status: StatusCode,
    headers: Vec<(&'static str, &'static str)>,
    chunks: Vec<Vec<u8>>,
    delay: Duration,
}

#[derive(Clone, Default)]
struct Upstream {
    fixtures: Arc<Mutex<VecDeque<Fixture>>>,
    seen: Arc<Mutex<Vec<Vec<u8>>>>,
    headers: Arc<Mutex<Vec<HeaderMap>>>,
    paths: Arc<Mutex<Vec<String>>>,
}

async fn upstream_handler(
    State(upstream): State<Upstream>,
    request: Request<Body>,
) -> Response<Body> {
    upstream
        .paths
        .lock()
        .await
        .push(request.uri().path().to_owned());
    upstream
        .headers
        .lock()
        .await
        .push(request.headers().clone());
    upstream.seen.lock().await.push(
        to_bytes(request.into_body(), 16 * 1024 * 1024)
            .await
            .unwrap()
            .to_vec(),
    );
    let fixture = upstream.fixtures.lock().await.pop_front().expect("fixture");
    let delay = fixture.delay;
    let chunks = stream::iter(fixture.chunks).then(move |chunk| async move {
        if !delay.is_zero() {
            tokio::time::sleep(delay).await;
        }
        Ok::<_, std::io::Error>(chunk)
    });
    let mut response = Response::new(Body::from_stream(chunks));
    *response.status_mut() = fixture.status;
    for (name, value) in fixture.headers {
        response.headers_mut().insert(
            HeaderName::from_static(name),
            HeaderValue::from_static(value),
        );
    }
    response
}

async fn serve(app: Router) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    format!("http://{address}")
}

async fn serve_until_cancelled(
    app: Router,
    shutdown: CancellationToken,
) -> (String, tokio::task::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let task = tokio::spawn(async move {
        axum::serve(listener, app)
            .with_graceful_shutdown(async move { shutdown.cancelled().await })
            .await
            .unwrap();
    });
    (format!("http://{address}"), task)
}

async fn pipeline(fixtures: Vec<Fixture>) -> (String, Upstream, Store) {
    let upstream = Upstream {
        fixtures: Arc::new(Mutex::new(fixtures.into())),
        ..Default::default()
    };
    let upstream_url = serve(
        Router::new()
            .fallback(any(upstream_handler))
            .with_state(upstream.clone()),
    )
    .await;
    let mut config = Config::default();
    config.openai_url = upstream_url.clone();
    config.chatgpt_codex_url = upstream_url.clone();
    config.anthropic_url = upstream_url;
    config.allow_private_upstreams = true;
    config.upstream_allow_hosts = vec!["127.0.0.1".into()];
    config.sse_partial_event_limit = 256;
    let store = Store::memory_with_key([42; 32]);
    let state = ProxyState {
        config: Arc::new(config),
        client: reqwest::Client::new(),
        sessions: SessionRegistry::default(),
        scheduler: Scheduler::default(),
        store: store.clone(),
        shutdown: CancellationToken::new(),
        codex_identity: false,
        persistence_healthy: Arc::new(std::sync::atomic::AtomicBool::new(true)),
    };
    (serve(router(state)).await, upstream, store)
}

async fn pipeline_with(
    mut config: Config,
    store: Store,
    fixtures: Vec<Fixture>,
) -> (String, Upstream, SessionRegistry) {
    let upstream = Upstream {
        fixtures: Arc::new(Mutex::new(fixtures.into())),
        ..Default::default()
    };
    let upstream_url = serve(
        Router::new()
            .fallback(any(upstream_handler))
            .with_state(upstream.clone()),
    )
    .await;
    config.openai_url = upstream_url.clone();
    config.chatgpt_codex_url = upstream_url.clone();
    config.anthropic_url = upstream_url;
    config.allow_private_upstreams = true;
    config.upstream_allow_hosts = vec!["127.0.0.1".into()];
    let state = ProxyState {
        config: Arc::new(config),
        client: reqwest::Client::new(),
        sessions: SessionRegistry::default(),
        scheduler: Scheduler::default(),
        store,
        shutdown: CancellationToken::new(),
        codex_identity: false,
        persistence_healthy: Arc::new(std::sync::atomic::AtomicBool::new(true)),
    };
    let sessions = state.sessions.clone();
    (serve(router(state)).await, upstream, sessions)
}

struct RestartablePipeline {
    proxy: String,
    upstream_url: String,
    upstream: Upstream,
    sessions: SessionRegistry,
    scheduler: Scheduler,
    shutdown: CancellationToken,
    #[allow(dead_code)] // exercised by the recovery test when that fixture is enabled
    persistence_healthy: Arc<std::sync::atomic::AtomicBool>,
    server: tokio::task::JoinHandle<()>,
}

impl RestartablePipeline {
    async fn close(self, store: &Store) {
        self.shutdown.cancel();
        self.scheduler.cancel_all().await;
        self.server.await.unwrap();
        store.close_writer().unwrap();
    }
}

async fn restartable_pipeline(
    mut config: Config,
    store: Store,
    fixtures: Vec<Fixture>,
) -> RestartablePipeline {
    let upstream = Upstream {
        fixtures: Arc::new(Mutex::new(fixtures.into())),
        ..Default::default()
    };
    let upstream_url = serve(
        Router::new()
            .fallback(any(upstream_handler))
            .with_state(upstream.clone()),
    )
    .await;
    config.openai_url = upstream_url.clone();
    config.chatgpt_codex_url = upstream_url.clone();
    config.anthropic_url = upstream_url.clone();
    config.allow_private_upstreams = true;
    config.upstream_allow_hosts = vec!["127.0.0.1".into()];
    let scheduler = Scheduler::default();
    let shutdown = CancellationToken::new();
    let persistence_healthy = Arc::new(std::sync::atomic::AtomicBool::new(true));
    let state = ProxyState {
        config: Arc::new(config),
        client: reqwest::Client::new(),
        sessions: SessionRegistry::default(),
        scheduler: scheduler.clone(),
        store,
        shutdown: shutdown.clone(),
        codex_identity: false,
        persistence_healthy: persistence_healthy.clone(),
    };
    let (proxy, server) = serve_until_cancelled(router(state.clone()), shutdown.clone()).await;
    RestartablePipeline {
        proxy,
        upstream_url,
        upstream,
        sessions: state.sessions,
        scheduler,
        shutdown,
        persistence_healthy,
        server,
    }
}

fn short_ttl_config() -> Config {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("cash-burst.toml");
    std::fs::write(
        &path,
        r#"
openai_ttl_secs=2
safety_margin_openai_secs=1
[[model_economics]]
provider="openai"
model="gpt-5.6-terra"
input_micro_usd_per_million_tokens=2500000
output_micro_usd_per_million_tokens=15000000
cache_read_micro_usd_per_million_tokens=250000
cache_write_micro_usd_per_million_tokens=3125000
minimum_cacheable_tokens=1024
estimated_checkpoint_uncached_input_tokens=32
estimated_checkpoint_cache_write_tokens=32
expected_output_tokens=1
estimated_compacted_input_tokens=128
expected_resume_cache_reads=4
required_savings_micro_usd=0
safety_margin_micro_usd=0
"#,
    )
    .unwrap();
    let mut config = Config::load(Some(&path)).unwrap();
    // This fixture exercises adaptive scheduling explicitly.  Production
    // defaults are metrics-only and must not be inferred by the test helper.
    config.compaction_policy = CompactionPolicy::Adaptive;
    config
}

fn rejected_hurdle_config() -> Config {
    let mut config = short_ttl_config();
    config
        .model_economics
        .get_mut(&(
            cash_burst::model::ProviderKind::OpenAiResponses,
            "gpt-5.6-terra".into(),
        ))
        .unwrap()
        .required_savings_micro_usd = 1_000_000;
    config
}

async fn eventually_seen(upstream: &Upstream, count: usize) {
    timeout(Duration::from_secs(4), async {
        loop {
            if upstream.seen.lock().await.len() >= count {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
}

fn long_responses_request() -> Vec<u8> {
    format!(r#"{{"model":"gpt-5.6-terra","store":false,"input":[{{"role":"user","content":"{}"}},{{"role":"assistant","content":"middle"}},{{"role":"user","content":"tail"}}]}}"#, "x".repeat(4096)).into_bytes()
}

fn extended_long_responses_request(label: &str) -> Vec<u8> {
    append_responses_turn(&long_responses_request(), label)
}

fn append_responses_turn(bytes: &[u8], label: &str) -> Vec<u8> {
    let mut value: serde_json::Value = serde_json::from_slice(bytes).expect("valid fixture");
    value["input"]
        .as_array_mut()
        .expect("Responses input")
        .push(serde_json::json!({"role":"assistant","content":label}));
    serde_json::to_vec(&value).unwrap()
}

async fn post(proxy: &str, path: &str, session: &str, bytes: Vec<u8>) -> reqwest::Response {
    timeout(
        Duration::from_secs(3),
        reqwest::Client::new()
            .post(format!("{proxy}{path}"))
            .header("x-cash-burst-session-id", session)
            .header("authorization", "Bearer private")
            .header("x-api-key", "private-key")
            .header("accept", "application/json")
            .header("accept-encoding", "gzip, br, zstd")
            .header("x-unrelated-client-header", "must-not-persist")
            .header("x-extra-sensitive-header", "must-not-persist")
            .header("content-type", "application/json")
            .body(bytes)
            .send(),
    )
    .await
    .unwrap()
    .unwrap()
}

async fn post_chatgpt(proxy: &str, path: &str, session: &str, bytes: Vec<u8>) -> reqwest::Response {
    timeout(
        Duration::from_secs(3),
        reqwest::Client::new()
            .post(format!("{proxy}{path}"))
            .header("x-cash-burst-session-id", session)
            .header("authorization", "Bearer private")
            .header("chatgpt-account-id", "account")
            .header("accept", "application/json")
            .header("content-type", "application/json")
            .body(bytes)
            .send(),
    )
    .await
    .unwrap()
    .unwrap()
}

async fn eventually_events(store: &Store, count: usize) {
    timeout(Duration::from_secs(3), async {
        loop {
            if let Ok(report) = store.stats(StatsFilter::default()) {
                if report.event_count == count {
                    break;
                }
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap_or_else(|_| {
        panic!(
            "expected {count} events, got {}",
            store.stats(StatsFilter::default()).unwrap().event_count
        )
    });
}

async fn eventually_checkpoint(sessions: &SessionRegistry, session: &str) {
    timeout(Duration::from_secs(3), async {
        loop {
            if sessions.checkpoint(session).await.is_some() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap_or_else(|_| panic!("expected activated checkpoint for {session}"));
}

async fn checkpoint_never_activates_within(
    sessions: &SessionRegistry,
    upstream: &Upstream,
    session: &str,
    window: Duration,
) {
    let deadline = Instant::now() + window;
    timeout(window + Duration::from_secs(1), async {
        while Instant::now() < deadline {
            assert!(sessions.checkpoint(session).await.is_none());
            assert_eq!(upstream.seen.lock().await.len(), 1);
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
}

fn json(kind: &str, stream: bool) -> Vec<u8> {
    match kind {
        "chat" => format!(r#"{{ "model" : "gpt-5.6-terra", "stream":{stream}, "messages":[{{"role":"user","content":"hello"}}] }}"#).into_bytes(),
        "responses" => format!(r#"{{ "model" : "gpt-5.6-terra", "store":false, "stream":{stream}, "input":[{{"role":"user","content":"hello"}}] }}"#).into_bytes(),
        _ => format!(r#"{{ "model" : "claude-sonnet-4-20250514", "stream":{stream}, "max_tokens":4, "messages":[{{"role":"user","content":"hello"}}] }}"#).into_bytes(),
    }
}

#[tokio::test]
async fn codex_models_probe_is_local_minimal_and_does_not_touch_upstream() {
    let (proxy, upstream, store) = pipeline(vec![]).await;
    let response = reqwest::Client::new()
        .get(format!("{proxy}/v1/models"))
        .header("authorization", "Bearer private")
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(
        response.json::<serde_json::Value>().await.unwrap(),
        serde_json::json!({"models":[]})
    );
    assert!(upstream.seen.lock().await.is_empty());
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 0);
}

#[tokio::test]
async fn loopback_unrewritten_bytes_and_buffered_metrics_cover_all_protocols() {
    let fixtures = vec![
        Fixture { status: StatusCode::OK, headers: vec![("x-upstream", "chat")], chunks: vec![br#"{"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":3,"prompt_tokens_details":{"cached_tokens":2},"cache_write_tokens":1}}"#.to_vec()], delay: Duration::ZERO },
        Fixture { status: StatusCode::OK, headers: vec![("x-upstream", "responses")], chunks: vec![br#"{"output":[],"usage":{"input_tokens":12,"output_tokens":4,"input_tokens_details":{"cached_tokens":3},"cache_write_tokens":2}}"#.to_vec()], delay: Duration::ZERO },
        Fixture { status: StatusCode::OK, headers: vec![("x-upstream", "anthropic")], chunks: vec![br#"{"type":"message","content":[],"usage":{"input_tokens":13,"output_tokens":5,"cache_read_input_tokens":4,"cache_creation_input_tokens":3}}"#.to_vec()], delay: Duration::ZERO },
    ];
    let (proxy, upstream, store) = pipeline(fixtures).await;
    for (path, kind) in [
        ("/v1/chat/completions", "chat"),
        ("/v1/responses", "responses"),
        ("/v1/messages", "anthropic"),
    ] {
        let client_bytes = json(kind, false);
        let response = post(&proxy, path, kind, client_bytes.clone()).await;
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()["x-upstream"], kind);
        let _ = response.bytes().await.unwrap();
        assert_eq!(upstream.seen.lock().await.last().unwrap(), &client_bytes);
    }
    eventually_events(&store, 3).await;
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(
        (
            report.provider_reported_input_tokens,
            report.provider_reported_output_tokens
        ),
        (36, 12)
    );
    assert_eq!(
        (
            report.provider_reported_cache_read_tokens,
            report.provider_reported_cache_write_tokens
        ),
        (9, 6)
    );
    let headers = upstream.headers.lock().await;
    for seen in headers.iter() {
        assert_eq!(seen["authorization"], "Bearer private");
        assert_eq!(seen["x-api-key"], "private-key");
        assert!(!seen.contains_key("accept-encoding"));
        assert!(!seen.contains_key("x-cash-burst-session-id"));
    }
}

#[tokio::test]
async fn loopback_sse_is_byte_exact_slow_and_accepts_only_native_terminals() {
    let chat = b"data: first\r\ndata: line\r\n\r\ndata: {\"usage\":{\"prompt_tokens\":7,\"completion_tokens\":1}}\r\n\r\ndata: [DONE]\r\n\r\n".to_vec();
    let responses =
        br#"data: {"type":"response.completed","usage":{"input_tokens":8,"output_tokens":1}}

"#
        .to_vec();
    let anthropic = br#"data: {"type":"message_stop","usage":{"input_tokens":9,"output_tokens":2}}

"#
    .to_vec();
    let error = br#"data: {"type":"error"}

data: [DONE]

"#
    .to_vec();
    let (proxy, _upstream, store) = pipeline(vec![
        Fixture {
            status: StatusCode::OK,
            headers: vec![("content-type", "text/event-stream"), ("x-stream", "yes")],
            chunks: chat.chunks(3).map(ToOwned::to_owned).collect(),
            delay: Duration::from_millis(1),
        },
        Fixture {
            status: StatusCode::OK,
            headers: vec![("content-type", "text/event-stream")],
            chunks: responses.chunks(5).map(ToOwned::to_owned).collect(),
            delay: Duration::ZERO,
        },
        Fixture {
            status: StatusCode::OK,
            headers: vec![("content-type", "text/event-stream")],
            chunks: anthropic.chunks(4).map(ToOwned::to_owned).collect(),
            delay: Duration::ZERO,
        },
        Fixture {
            status: StatusCode::OK,
            headers: vec![("content-type", "text/event-stream")],
            chunks: vec![error.clone()],
            delay: Duration::ZERO,
        },
    ])
    .await;
    for (path, kind, expected) in [
        ("/v1/chat/completions", "chat", chat),
        ("/v1/responses", "responses", responses),
        ("/v1/messages", "anthropic", anthropic),
    ] {
        let response = post(&proxy, path, kind, json(kind, true)).await;
        assert_eq!(response.headers()["content-type"], "text/event-stream");
        let mut actual = Vec::new();
        let mut stream = response.bytes_stream();
        while let Some(chunk) = timeout(
            Duration::from_secs(2),
            futures_util::StreamExt::next(&mut stream),
        )
        .await
        .unwrap()
        {
            actual.extend_from_slice(&chunk.unwrap());
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
        assert_eq!(actual, expected);
    }
    let response = post(&proxy, "/v1/chat/completions", "error", json("chat", true)).await;
    assert_eq!(response.bytes().await.unwrap(), error);
    eventually_events(&store, 3).await;
}

#[tokio::test]
async fn productive_sse_outlives_nonstream_bound_and_records_provider_usage() {
    let mut config = short_ttl_config();
    // Scaled timing: the 1.4 s stream exceeds the 1 s non-stream request
    // bound while each chunk arrives within the 1 s stream-idle bound.
    config.upstream_request_timeout_secs = 1;
    config.upstream_stream_idle_timeout_secs = 1;
    let store = Store::memory_with_key([105; 32]);
    let (proxy, _upstream, _sessions) = pipeline_with(
        config,
        store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![("content-type", "text/event-stream")],
            chunks: vec![
                b": ping\n\n".to_vec(),
                b": ping\n\n".to_vec(),
                b": ping\n\n".to_vec(),
                b"data: {\"type\":\"response.completed\",\"usage\":{\"input_tokens\":9,\"output_tokens\":2}}\n\n".to_vec(),
            ],
            delay: Duration::from_millis(350),
        }],
    )
    .await;
    let response = post(
        &proxy,
        "/v1/responses",
        "productive",
        json("responses", true),
    )
    .await;
    assert_eq!(response.status(), StatusCode::OK);
    assert!(response.bytes().await.unwrap().ends_with(b"\n\n"));
    eventually_events(&store, 1).await;
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.provider_reported_input_tokens, 9);
    assert_eq!(report.provider_reported_output_tokens, 2);
}

#[tokio::test]
async fn codex_terminal_records_usage_and_schedules_before_sse_eof() {
    let calls = Arc::new(AtomicUsize::new(0));
    let upstream_calls = calls.clone();
    let terminal = br#"event: response.created
data: {"type":"response.created","response":{"status":"in_progress","error":null}}

event: response.completed
data: {"type":"response.completed","response":{"status":"completed","usage":{"input_tokens":13661,"output_tokens":17,"input_tokens_details":{"cached_tokens":4352}}}}

"#
    .to_vec();
    let background_terminal = br#"event: response.completed
data: {"type":"response.completed","response":{"status":"completed","usage":{"input_tokens":7,"output_tokens":1,"input_tokens_details":{"cached_tokens":6}}}}

"#
    .to_vec();
    let upstream_url = serve(Router::new().fallback(any(move |request: Request<Body>| {
        let calls = upstream_calls.clone();
        let terminal = terminal.clone();
        let background_terminal = background_terminal.clone();
        async move {
            let _ = to_bytes(request.into_body(), 16 * 1024 * 1024).await;
            let call = calls.fetch_add(1, std::sync::atomic::Ordering::AcqRel);
            let body = if call == 0 {
                Body::from_stream(
                    stream::once(async move { Ok::<_, std::io::Error>(terminal) })
                        .chain(stream::pending::<Result<Vec<u8>, std::io::Error>>()),
                )
            } else {
                Body::from(background_terminal)
            };
            // ChatGPT Codex's backend currently omits Content-Type on this
            // otherwise provider-native SSE response.
            Response::new(body)
        }
    })))
    .await;

    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::KeepWarm;
    config.openai_url = upstream_url.clone();
    config.chatgpt_codex_url = upstream_url.clone();
    config.anthropic_url = upstream_url;
    config.allow_private_upstreams = true;
    config.upstream_allow_hosts = vec!["127.0.0.1".into()];
    config.upstream_stream_idle_timeout_secs = 10;
    let store = Store::memory_with_key([108; 32]);
    let state = ProxyState {
        config: Arc::new(config),
        client: reqwest::Client::new(),
        sessions: SessionRegistry::default(),
        scheduler: Scheduler::default(),
        store: store.clone(),
        shutdown: CancellationToken::new(),
        codex_identity: false,
        persistence_healthy: Arc::new(std::sync::atomic::AtomicBool::new(true)),
    };
    let proxy = serve(router(state)).await;

    let mut response = post(
        &proxy,
        "/v1/responses",
        "codex-open-stream",
        json("responses", true),
    )
    .await;
    assert_eq!(response.status(), StatusCode::OK);
    assert!(response.chunk().await.unwrap().is_some());
    timeout(Duration::from_millis(750), async {
        loop {
            if store
                .stats(StatsFilter::default())
                .is_ok_and(|report| report.event_count >= 1)
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("terminal event must account before transport EOF");
    assert_eq!(calls.load(std::sync::atomic::Ordering::Acquire), 1);

    timeout(Duration::from_secs(4), async {
        loop {
            if calls.load(std::sync::atomic::Ordering::Acquire) >= 2
                && store
                    .stats(StatsFilter::default())
                    .is_ok_and(|report| report.event_count >= 2)
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("terminal event must schedule the configured background policy");

    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.provider_reported_input_tokens, 13_668);
    assert_eq!(report.provider_reported_output_tokens, 18);
    assert_eq!(report.provider_reported_cache_read_tokens, 4_358);
    assert!(report.background_outcomes.iter().any(|outcome| {
        outcome.event_kind == "keep_warm"
            && outcome.outcome == "success"
            && outcome.event_count == 1
    }));
    drop(response);
}

#[tokio::test]
async fn stalled_sse_fails_at_idle_bound_without_successful_activity() {
    let mut config = short_ttl_config();
    config.upstream_stream_idle_timeout_secs = 1;
    let store = Store::memory_with_key([106; 32]);
    let (proxy, _upstream, sessions) = pipeline_with(
        config,
        store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![("content-type", "text/event-stream")],
            chunks: vec![b"data: {\"type\":\"response.completed\"}\n\n".to_vec()],
            delay: Duration::from_secs(2),
        }],
    )
    .await;
    let response = post(&proxy, "/v1/responses", "stalled", json("responses", true)).await;
    let start = Instant::now();
    assert!(response.bytes().await.is_err());
    assert!(start.elapsed() < Duration::from_millis(1500));
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 0);
    assert!(sessions.idle_at("stalled", 1).await);
}

#[tokio::test]
async fn client_disconnect_drops_stream_guard_and_releases_session() {
    let mut config = short_ttl_config();
    config.upstream_stream_idle_timeout_secs = 5;
    let store = Store::memory_with_key([107; 32]);
    let (proxy, _upstream, sessions) = pipeline_with(
        config,
        store,
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![("content-type", "text/event-stream")],
            chunks: vec![b": delayed\n\n".to_vec()],
            delay: Duration::from_secs(2),
        }],
    )
    .await;
    let response = post(
        &proxy,
        "/v1/responses",
        "disconnect",
        json("responses", true),
    )
    .await;
    drop(response);
    timeout(Duration::from_secs(1), async {
        loop {
            if sessions.idle_at("disconnect", 1).await {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn loopback_non_success_truncation_and_oversized_event_never_activate_or_hang() {
    let huge = vec![b'x'; 257];
    let (proxy, _upstream, store) = pipeline(vec![
        Fixture {
            status: StatusCode::BAD_GATEWAY,
            headers: vec![("x-error", "upstream")],
            chunks: vec![b"data: [DONE]\n\n".to_vec()],
            delay: Duration::ZERO,
        },
        Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"data: {"type":"response.completed"}"#.to_vec()],
            delay: Duration::ZERO,
        },
        Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![huge],
            delay: Duration::ZERO,
        },
    ])
    .await;
    let non_success = post(
        &proxy,
        "/v1/chat/completions",
        "non-success",
        json("chat", true),
    )
    .await;
    assert_eq!(non_success.status(), StatusCode::BAD_GATEWAY);
    assert_eq!(non_success.headers()["x-error"], "upstream");
    let _ = non_success.bytes().await.unwrap();
    let truncated = post(
        &proxy,
        "/v1/responses",
        "truncated",
        json("responses", true),
    )
    .await;
    assert_eq!(
        truncated.bytes().await.unwrap().as_ref(),
        br#"data: {"type":"response.completed"}"#
    );
    let oversized = timeout(
        Duration::from_secs(3),
        reqwest::Client::new()
            .post(format!("{proxy}/v1/responses"))
            .header("x-cash-burst-session-id", "oversized")
            .header("authorization", "Bearer private")
            .header("content-type", "application/json")
            .body(json("responses", true))
            .send(),
    )
    .await
    .unwrap();
    if let Ok(response) = oversized {
        assert!(response.bytes().await.is_err());
    }
    tokio::time::sleep(Duration::from_millis(500)).await;
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 0);
}

#[tokio::test]
async fn buffered_provider_error_envelopes_are_never_successful_activity() {
    let (proxy, _upstream, store) = pipeline(vec![
        Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"{"error":{"message":"no"}}"#.to_vec()],
            delay: Duration::ZERO,
        },
        Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"{"object":"error","error":{"message":"no"}}"#.to_vec()],
            delay: Duration::ZERO,
        },
        Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"{"type":"error","error":{"message":"no"}}"#.to_vec()],
            delay: Duration::ZERO,
        },
    ])
    .await;
    for (path, kind) in [
        ("/v1/chat/completions", "chat"),
        ("/v1/responses", "responses"),
        ("/v1/messages", "anthropic"),
    ] {
        assert_eq!(
            post(&proxy, path, kind, json(kind, false)).await.status(),
            StatusCode::OK
        );
    }
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 0);
}

#[tokio::test]
async fn short_ttl_pipeline_durably_activates_once() {
    let store = Store::memory_with_key([91; 32]);
    let mut config = short_ttl_config();
    // This test exercises durable activation itself. Adaptive policy now
    // fail-closes until a provider-accounted post-idle resume is observed;
    // that admission behavior is covered by the dedicated adaptive test.
    config.compaction_policy = CompactionPolicy::Always;
    let (proxy, upstream, sessions) = pipeline_with(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[{"type":"compaction","encrypted_content":"opaque"}],"usage":{"input_tokens":7,"output_tokens":1}}"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    assert_eq!(
        post(&proxy, "/v1/responses", "ttl", long_responses_request())
            .await
            .bytes()
            .await
            .unwrap()
            .as_ref(),
        br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#
    );
    eventually_events(&store, 1).await;
    eventually_seen(&upstream, 2).await;
    eventually_events(&store, 2).await;
    eventually_checkpoint(&sessions, "ttl").await;
    assert_eq!(upstream.paths.lock().await[1], "/v1/responses/compact");
    assert!(
        store
            .recover_checkpoint(cash_burst::store::CheckpointRecoveryRequest {
                session_id: "ttl".into(),
                provider: "OpenAiResponses".into(),
                model: "gpt-5.6-terra".into(),
                now: std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap()
                    .as_secs() as i64
            })
            .unwrap()
            .is_some()
    );
    assert!(!format!("{:?}", store.stats(StatsFilter::default()).unwrap()).contains("private"));
}

#[tokio::test]
async fn foreground_waits_for_accepted_checkpoint_and_reuses_single_result() {
    let store = Store::memory_with_key([92; 32]);
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::Always;
    let compact = br#"{"output":[{"type":"compaction","encrypted_content":"opaque-race"}],"usage":{"input_tokens":7,"output_tokens":1}}"#.to_vec();
    let (proxy, upstream, sessions) = pipeline_with(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![compact.clone()],
                // `seen` is recorded before this delay, proving that the
                // foreground arrives after the provider attempt starts.
                delay: Duration::from_millis(600),
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2100,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            // A duplicate attempt would consume this fixture; the path and
            // metric assertions below still fail the test if that happens.
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![compact],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;

    assert_eq!(
        post(
            &proxy,
            "/v1/responses",
            "in-flight",
            long_responses_request()
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_events(&store, 1).await;

    // The short-TTL scheduler reaches the compact endpoint after one second.
    // Waiting for its request body to be observed, rather than sleeping a
    // guessed fraction of the response delay, proves the race ordering.
    tokio::time::sleep(Duration::from_millis(1_100)).await;
    eventually_seen(&upstream, 2).await;
    let resumed = extended_long_responses_request("foreground during checkpoint");
    let response = post(&proxy, "/v1/responses", "in-flight", resumed.clone()).await;
    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(
        response.bytes().await.unwrap().as_ref(),
        br#"{"output":[],"usage":{"input_tokens":2100,"output_tokens":1}}"#
    );

    eventually_events(&store, 3).await;
    eventually_checkpoint(&sessions, "in-flight").await;
    let paths = upstream.paths.lock().await.clone();
    assert_eq!(
        paths,
        vec![
            "/v1/responses".to_owned(),
            "/v1/responses/compact".to_owned(),
            "/v1/responses".to_owned()
        ],
        "an accepted checkpoint is single-flight and cannot be relaunched by ingress"
    );
    let seen = upstream.seen.lock().await.clone();
    assert_eq!(seen.len(), 3);
    let forwarded: serde_json::Value = serde_json::from_slice(&seen[2]).unwrap();
    assert!(
        forwarded["input"]
            .as_array()
            .is_some_and(|items| items.iter().any(|item| item
                == &serde_json::json!({
                    "role": "assistant",
                    "content": "foreground during checkpoint"
                }))),
        "the real foreground suffix must be forwarded after checkpoint reuse"
    );
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.event_count, 3);
    assert_eq!(
        report
            .checkpoint_outcomes
            .iter()
            .filter(|outcome| outcome.outcome == "success")
            .map(|outcome| outcome.event_count)
            .sum::<usize>(),
        1,
        "one accepted provider attempt produces one terminal checkpoint metric"
    );
}

#[tokio::test]
async fn foreground_cancels_idle_checkpoint_before_provider_work_starts() {
    let store = Store::memory_with_key([93; 32]);
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::Always;
    let (proxy, upstream, _sessions) = pipeline_with(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2100,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    assert_eq!(
        post(
            &proxy,
            "/v1/responses",
            "cancel-before-start",
            long_responses_request()
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_events(&store, 1).await;
    // The configured idle delay is one second. Ingress cancels the pending
    // callback while it is still local admission work, so no compact request
    // can reach the upstream before the real second turn.
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert_eq!(
        post(
            &proxy,
            "/v1/responses",
            "cancel-before-start",
            extended_long_responses_request("foreground arrival"),
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_events(&store, 2).await;
    tokio::time::sleep(Duration::from_millis(100)).await;
    let paths = upstream.paths.lock().await.clone();
    assert_eq!(paths, vec!["/v1/responses".to_owned(); 2]);
    assert!(
        store
            .stats(StatsFilter::default())
            .unwrap()
            .checkpoint_outcomes
            .is_empty()
    );
}

#[tokio::test]
async fn sensitive_ingress_marks_gate_before_idle_checkpoint_admission() {
    let store = Store::memory_with_key([94; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        short_ttl_config(),
        store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![
                br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1,"input_tokens_details":{"cached_tokens":0}}}"#.to_vec(),
            ],
            delay: Duration::ZERO,
        }],
    )
    .await;
    let mut sensitive =
        serde_json::from_slice::<serde_json::Value>(&long_responses_request()).unwrap();
    sensitive["input"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({"role":"user","content":"password=live-secret"}));
    let sensitive = serde_json::to_vec(&sensitive).unwrap();

    let response = post(&proxy, "/v1/responses", "sensitive-ordering", sensitive).await;
    assert_eq!(response.status(), StatusCode::OK);
    let _ = response.bytes().await.unwrap();
    eventually_events(&store, 2).await;
    // The sensitive intent is installed before scheduler cancellation and
    // remains sticky for the provider/model lineage.  No standalone provider
    // call or durable checkpoint may appear after the idle boundary.
    checkpoint_never_activates_within(
        &sessions,
        &upstream,
        "sensitive-ordering",
        Duration::from_millis(1_500),
    )
    .await;
    let paths = upstream.paths.lock().await.clone();
    assert_eq!(paths, vec!["/v1/responses".to_owned()]);
    let report = store.stats(StatsFilter::default()).unwrap();
    assert!(report.background_outcomes.iter().any(|outcome| {
        outcome.event_kind == "checkpoint" && outcome.outcome == "sensitive_state_skip"
    }));
    assert_eq!(
        report
            .checkpoint_outcomes
            .iter()
            .map(|outcome| outcome.event_count)
            .sum::<usize>(),
        1,
        "the fail-closed sensitive skip is one zero-charge terminal metric"
    );
}

#[tokio::test]
async fn adaptive_native_compaction_uses_provider_cache_burst_on_next_foreground_request() {
    let store = Store::memory_with_key([118; 32]);
    let (proxy, upstream, _sessions) = pipeline_with(
        short_ttl_config(),
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1,"input_tokens_details":{"cached_tokens":4352}}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2100,"output_tokens":1,"input_tokens_details":{"cached_tokens":0}}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[{"type":"message","content":"unchanged"}],"usage":{"input_tokens":2200,"output_tokens":2}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;

    let first = long_responses_request();
    let second = extended_long_responses_request("cache burst");
    let mut third_value: serde_json::Value = serde_json::from_slice(&second).unwrap();
    third_value["input"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({"role":"user","content":"native compaction"}));
    let third = serde_json::to_vec(&third_value).unwrap();

    assert_eq!(
        post(&proxy, "/v1/responses", "adaptive-wire", first)
            .await
            .status(),
        StatusCode::OK
    );
    assert_eq!(
        post(&proxy, "/v1/responses", "adaptive-wire", second)
            .await
            .status(),
        StatusCode::OK
    );
    let response = post(&proxy, "/v1/responses", "adaptive-wire", third).await;
    assert_eq!(response.status(), StatusCode::OK);
    let client_bytes = response.bytes().await.unwrap();
    assert_eq!(
        client_bytes.as_ref(),
        br#"{"output":[{"type":"message","content":"unchanged"}],"usage":{"input_tokens":2200,"output_tokens":2}}"#,
        "native compaction must not rewrite the provider response"
    );

    eventually_seen(&upstream, 3).await;
    eventually_events(&store, 3).await;
    let seen = upstream.seen.lock().await.clone();
    assert_eq!(
        seen.len(),
        3,
        "adaptive must use only the three foreground requests"
    );
    assert_eq!(seen[0], long_responses_request());
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&seen[1]).unwrap(),
        serde_json::from_slice::<serde_json::Value>(&extended_long_responses_request(
            "cache burst"
        ))
        .unwrap()
    );
    let injected: serde_json::Value = serde_json::from_slice(&seen[2]).unwrap();
    let context_management = injected["context_management"]
        .as_array()
        .expect("native compaction context_management array");
    assert_eq!(context_management.len(), 1);
    assert_eq!(context_management[0]["type"], "compaction");
    assert!(context_management[0]["compact_threshold"].as_u64().unwrap() > 0);
    assert_eq!(
        injected["input"], third_value["input"],
        "native compaction must preserve the genuine client transcript"
    );
    let paths = upstream.paths.lock().await.clone();
    assert_eq!(paths, vec!["/v1/responses".to_owned(); 3]);

    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.event_count, 3);
    assert_eq!(report.provider_reported_cache_read_tokens, 4352);
    assert!(report.background_outcomes.is_empty());
}

#[tokio::test]
async fn adaptive_selects_standalone_compaction_after_observed_reuse() {
    let store = Store::memory_with_key([123; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        short_ttl_config(),
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":5000,"output_tokens":1,"input_tokens_details":{"cached_tokens":2000}}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":5200,"output_tokens":1,"input_tokens_details":{"cached_tokens":2000}}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":5200,"output_tokens":1,"input_tokens_details":{"cached_tokens":2000}}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":5200,"output_tokens":1,"input_tokens_details":{"cached_tokens":0}}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[{"type":"compaction","encrypted_content":"opaque-chatgpt"}],"usage":{"input_tokens":5200,"output_tokens":8}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let mut current = long_responses_request();
    assert_eq!(
        post_chatgpt(
            &proxy,
            "/v1/responses",
            "chatgpt-standalone",
            current.clone(),
        )
        .await
        .status(),
        StatusCode::OK
    );
    // The adaptive admission is deliberately conservative: two completed
    // provider-accounted resumes after an authenticated idle boundary are
    // required before a paid standalone compaction can be selected.
    tokio::time::sleep(Duration::from_millis(1_200)).await;
    for label in ["observed reuse one", "observed reuse two"] {
        current = append_responses_turn(&current, label);
        assert_eq!(
            post_chatgpt(
                &proxy,
                "/v1/responses",
                "chatgpt-standalone",
                current.clone(),
            )
            .await
            .status(),
            StatusCode::OK
        );
        tokio::time::sleep(Duration::from_millis(1_200)).await;
    }
    current = append_responses_turn(&current, "chatgpt cache burst");
    assert_eq!(
        post_chatgpt(&proxy, "/v1/responses", "chatgpt-standalone", current,)
            .await
            .status(),
        StatusCode::OK
    );
    // Let the scheduler's authenticated idle boundary select the one-shot
    // standalone route after the verified hit -> explicit zero-read burst.
    tokio::time::sleep(Duration::from_millis(1_200)).await;
    eventually_seen(&upstream, 5).await;
    eventually_events(&store, 5).await;
    eventually_checkpoint(&sessions, "chatgpt-standalone").await;
    let paths = upstream.paths.lock().await.clone();
    assert_eq!(
        paths,
        vec![
            "/responses".to_owned(),
            "/responses".to_owned(),
            "/responses".to_owned(),
            "/responses".to_owned(),
            "/responses/compact".to_owned()
        ]
    );
    let report = store.stats(StatsFilter::default()).unwrap();
    assert!(
        report
            .background_outcomes
            .iter()
            .any(|outcome| outcome.event_kind == "checkpoint" && outcome.outcome == "success")
    );
}

#[tokio::test]
async fn adaptive_standalone_requires_observed_reuse() {
    let store = Store::memory_with_key([124; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        short_ttl_config(),
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":5000,"output_tokens":1,"input_tokens_details":{"cached_tokens":2000}}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":5200,"output_tokens":1,"input_tokens_details":{"cached_tokens":0}}}"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    for body in [
        long_responses_request(),
        extended_long_responses_request("burst without reuse"),
    ] {
        assert_eq!(
            post_chatgpt(&proxy, "/v1/responses", "chatgpt-no-reuse", body)
                .await
                .status(),
            StatusCode::OK
        );
    }
    tokio::time::sleep(Duration::from_millis(1_200)).await;
    eventually_seen(&upstream, 2).await;
    eventually_events(&store, 3).await;
    assert!(sessions.checkpoint("chatgpt-no-reuse").await.is_none());
    assert_eq!(upstream.paths.lock().await.len(), 2);
    let report = store.stats(StatsFilter::default()).unwrap();
    assert!(
        report
            .background_outcomes
            .iter()
            .any(|outcome| outcome.event_kind == "checkpoint"
                && outcome.outcome == "economic_reject")
    );
}

#[tokio::test]
async fn adaptive_missing_cache_counter_does_not_inject_native_compaction() {
    let store = Store::memory_with_key([119; 32]);
    let (proxy, upstream, _sessions) = pipeline_with(
        short_ttl_config(),
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1,"input_tokens_details":{"cached_tokens":7}}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2100,"output_tokens":1}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2200,"output_tokens":1}}"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let first = long_responses_request();
    let second = extended_long_responses_request("missing cache counter");
    let mut third_value: serde_json::Value = serde_json::from_slice(&second).unwrap();
    third_value["input"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({"role":"user","content":"next"}));
    let third = serde_json::to_vec(&third_value).unwrap();

    for body in [first, second, third] {
        assert_eq!(
            post(&proxy, "/v1/responses", "missing-cache-counter", body)
                .await
                .status(),
            StatusCode::OK
        );
    }
    eventually_seen(&upstream, 3).await;
    eventually_events(&store, 3).await;
    let seen = upstream.seen.lock().await.clone();
    assert!(
        serde_json::from_slice::<serde_json::Value>(&seen[2])
            .unwrap()
            .get("context_management")
            .is_none(),
        "a missing provider cache counter must not arm native compaction"
    );
    assert!(
        upstream
            .paths
            .lock()
            .await
            .iter()
            .all(|path| path == "/v1/responses")
    );
    assert!(
        store
            .stats(StatsFilter::default())
            .unwrap()
            .background_outcomes
            .is_empty()
    );
}

#[tokio::test]
async fn adaptive_zero_cache_without_prior_hit_does_not_inject_native_compaction() {
    let store = Store::memory_with_key([120; 32]);
    let (proxy, upstream, _sessions) = pipeline_with(
        short_ttl_config(),
        store.clone(),
        (0..3)
            .map(|index| Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    format!(
                        r#"{{"output":[],"usage":{{"input_tokens":{},"output_tokens":1,"input_tokens_details":{{"cached_tokens":0}}}}}}"#,
                        2000 + index * 100
                    )
                    .into_bytes(),
                ],
                delay: Duration::ZERO,
            })
            .collect(),
    )
    .await;
    let first = long_responses_request();
    let second = extended_long_responses_request("zero without hit");
    let mut third_value: serde_json::Value = serde_json::from_slice(&second).unwrap();
    third_value["input"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({"role":"user","content":"next"}));
    let third = serde_json::to_vec(&third_value).unwrap();

    for body in [first, second, third] {
        assert_eq!(
            post(&proxy, "/v1/responses", "zero-without-hit", body)
                .await
                .status(),
            StatusCode::OK
        );
    }
    eventually_seen(&upstream, 3).await;
    eventually_events(&store, 3).await;
    let seen = upstream.seen.lock().await.clone();
    assert!(
        seen.iter().all(|body| {
            serde_json::from_slice::<serde_json::Value>(body)
                .unwrap()
                .get("context_management")
                .is_none()
        }),
        "an explicit zero cache read without a prior hit must not inject"
    );
    assert!(
        store
            .stats(StatsFilter::default())
            .unwrap()
            .background_outcomes
            .is_empty()
    );
}

#[tokio::test]
async fn adaptive_native_compaction_preserves_caller_context_management() {
    let store = Store::memory_with_key([121; 32]);
    let (proxy, upstream, _sessions) = pipeline_with(
        short_ttl_config(),
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1,"input_tokens_details":{"cached_tokens":7}}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2100,"output_tokens":1,"input_tokens_details":{"cached_tokens":0}}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2200,"output_tokens":1}}"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let first = long_responses_request();
    let second = extended_long_responses_request("caller-owned arm");
    let mut third_value: serde_json::Value = serde_json::from_slice(&second).unwrap();
    third_value["input"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({"role":"user","content":"caller-owned"}));
    third_value["context_management"] = serde_json::json!({
        "mode": "caller-owned",
        "compact_threshold": 99
    });
    let third = serde_json::to_vec(&third_value).unwrap();

    assert_eq!(
        post(&proxy, "/v1/responses", "caller-context", first)
            .await
            .status(),
        StatusCode::OK
    );
    assert_eq!(
        post(&proxy, "/v1/responses", "caller-context", second)
            .await
            .status(),
        StatusCode::OK
    );
    assert_eq!(
        post(&proxy, "/v1/responses", "caller-context", third.clone())
            .await
            .status(),
        StatusCode::OK
    );
    eventually_seen(&upstream, 3).await;
    eventually_events(&store, 3).await;
    let seen = upstream.seen.lock().await.clone();
    assert_eq!(
        seen[2], third,
        "caller-owned context management must be forwarded unchanged"
    );
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&seen[2]).unwrap()["context_management"],
        serde_json::json!({"mode":"caller-owned","compact_threshold":99})
    );
    assert!(
        store
            .stats(StatsFilter::default())
            .unwrap()
            .background_outcomes
            .is_empty()
    );
}

#[tokio::test]
async fn adaptive_native_compaction_installs_opaque_state_for_next_stateless_request() {
    let store = Store::memory_with_key([122; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        short_ttl_config(),
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1,"input_tokens_details":{"cached_tokens":7}}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2100,"output_tokens":1,"input_tokens_details":{"cached_tokens":0}}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[{"type":"compaction","encrypted_content":"opaque-native"},{"type":"message","content":"reply"}],"usage":{"input_tokens":2200,"output_tokens":2}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":240,"output_tokens":1}}"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;

    let first = long_responses_request();
    let second = extended_long_responses_request("cache burst");
    let mut third_value: serde_json::Value = serde_json::from_slice(&second).unwrap();
    third_value["input"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({"role":"user","content":"trigger native"}));
    let third = serde_json::to_vec(&third_value).unwrap();

    assert_eq!(
        post(&proxy, "/v1/responses", "adaptive-install", first)
            .await
            .status(),
        StatusCode::OK
    );
    assert_eq!(
        post(&proxy, "/v1/responses", "adaptive-install", second)
            .await
            .status(),
        StatusCode::OK
    );
    let third_response = post(&proxy, "/v1/responses", "adaptive-install", third.clone()).await;
    assert_eq!(third_response.status(), StatusCode::OK);
    let third_bytes = third_response.bytes().await.unwrap();
    assert_eq!(
        third_bytes.as_ref(),
        br#"{"output":[{"type":"compaction","encrypted_content":"opaque-native"},{"type":"message","content":"reply"}],"usage":{"input_tokens":2200,"output_tokens":2}}"#,
        "the native response must reach the client unchanged"
    );
    eventually_seen(&upstream, 3).await;
    eventually_events(&store, 3).await;
    eventually_checkpoint(&sessions, "adaptive-install").await;

    let checkpoint = sessions
        .checkpoint("adaptive-install")
        .await
        .expect("native checkpoint installed");
    assert_eq!(
        checkpoint.value.provider_native_output,
        vec![serde_json::json!({
            "type":"compaction",
            "encrypted_content":"opaque-native"
        })],
        "only the validated opaque native item may be persisted"
    );

    // A stateless client may append the provider output to its local input.
    // The proxy must bind the source prefix, install the opaque item once, and
    // retain only the new client-owned suffix.
    let mut fourth_value = third_value;
    fourth_value["input"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({
            "type":"compaction",
            "encrypted_content":"opaque-native"
        }));
    fourth_value["input"]
        .as_array_mut()
        .unwrap()
        .push(serde_json::json!({"role":"user","content":"after compact"}));
    let fourth = serde_json::to_vec(&fourth_value).unwrap();
    assert_eq!(
        post(&proxy, "/v1/responses", "adaptive-install", fourth)
            .await
            .status(),
        StatusCode::OK
    );
    eventually_seen(&upstream, 4).await;
    eventually_events(&store, 4).await;
    let seen = upstream.seen.lock().await.clone();
    let rewritten: serde_json::Value = serde_json::from_slice(&seen[3]).unwrap();
    assert_eq!(
        rewritten["input"],
        serde_json::json!([
            {"type":"compaction","encrypted_content":"opaque-native"},
            {"role":"user","content":"after compact"}
        ])
    );
    assert!(
        seen[3].len() < seen[2].len() / 2,
        "compacted request is materially smaller"
    );
    assert!(
        upstream
            .paths
            .lock()
            .await
            .iter()
            .all(|path| path == "/v1/responses")
    );
    assert!(
        store
            .stats(StatsFilter::default())
            .unwrap()
            .background_outcomes
            .is_empty()
    );
}

#[tokio::test]
async fn rewritten_generation_checkpoints_the_exact_forwarded_canonical_prefix() {
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::Always;
    let store = Store::memory_with_key([116; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    serde_json::to_vec(&serde_json::json!({"output":[
                        {"type":"message","id":"canonical-first","content":"first"},
                        {"type":"compaction","encrypted_content":"opaque-first"}
                    ]}))
                    .unwrap(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":300,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    serde_json::to_vec(&serde_json::json!({"output":[
                        {"type":"message","id":"canonical-second","content":"second"},
                        {"type":"compaction","encrypted_content":"opaque-second"}
                    ]}))
                    .unwrap(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;

    let _ = post(
        &proxy,
        "/v1/responses",
        "forwarded-generation",
        long_responses_request(),
    )
    .await
    .bytes()
    .await
    .unwrap();
    eventually_seen(&upstream, 2).await;
    eventually_checkpoint(&sessions, "forwarded-generation").await;

    let _ = post(
        &proxy,
        "/v1/responses",
        "forwarded-generation",
        extended_long_responses_request("new turn"),
    )
    .await
    .bytes()
    .await
    .unwrap();
    eventually_seen(&upstream, 4).await;
    eventually_events(&store, 4).await;
    timeout(Duration::from_secs(3), async {
        loop {
            if sessions
                .checkpoint("forwarded-generation")
                .await
                .is_some_and(|checkpoint| checkpoint.generation == 2)
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();

    let seen = upstream.seen.lock().await;
    let forwarded: serde_json::Value = serde_json::from_slice(&seen[2]).unwrap();
    let next_checkpoint: serde_json::Value = serde_json::from_slice(&seen[3]).unwrap();
    let forwarded_input = forwarded["input"].as_array().unwrap();
    let checkpoint_input = next_checkpoint["input"].as_array().unwrap();
    assert_eq!(
        &checkpoint_input[..forwarded_input.len()],
        forwarded_input.as_slice(),
        "the next checkpoint must extend the exact payload observed upstream"
    );
    assert_eq!(checkpoint_input.len(), forwarded_input.len());
    assert_eq!(next_checkpoint["model"], forwarded["model"]);
}

#[tokio::test]
async fn explicit_policies_preserve_control_checkpoint_and_canonical_keep_warm_semantics() {
    let original = long_responses_request();

    let mut none = short_ttl_config();
    none.compaction_policy = CompactionPolicy::None;
    let none_store = Store::memory_with_key([101; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        none,
        none_store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"{"output":[],"usage":{"input_tokens":100,"output_tokens":1,"input_tokens_details":{"cached_tokens":7}}}"#.to_vec()],
            delay: Duration::ZERO,
        }],
    )
    .await;
    let _ = post(&proxy, "/v1/responses", "none", original.clone())
        .await
        .bytes()
        .await
        .unwrap();
    eventually_events(&none_store, 1).await;
    assert_eq!(
        upstream.seen.lock().await[0],
        original,
        "none must not rewrite traffic"
    );
    checkpoint_never_activates_within(&sessions, &upstream, "none", Duration::from_secs(2)).await;
    assert_eq!(
        none_store
            .stats(StatsFilter::default())
            .unwrap()
            .provider_reported_cache_read_tokens,
        7
    );

    let mut warm = short_ttl_config();
    warm.compaction_policy = CompactionPolicy::KeepWarm;
    let warm_original =
        br#"{"input":[{"content":"warm","role":"user"}],"model":"gpt-5.6-terra","store":false,"stream":true}"#
            .to_vec();
    let warm_store = Store::memory_with_key([102; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        warm,
        warm_store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![("content-type", "text/event-stream")],
                chunks: vec![b"event: response.completed\ndata: {\"response\":{\"usage\":{\"input_tokens\":100,\"output_tokens\":1}}}\n\n".to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![("content-type", "text/event-stream")],
                chunks: vec![br#"event: response.completed
data: {"response":{"usage":{"input_tokens":99,"output_tokens":1,"input_tokens_details":{"cached_tokens":88},"cache_write_tokens":3}}}

"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let _ = post(&proxy, "/v1/responses", "warm", warm_original.clone())
        .await
        .bytes()
        .await
        .unwrap();
    eventually_seen(&upstream, 2).await;
    eventually_events(&warm_store, 2).await;
    assert!(sessions.checkpoint("warm").await.is_none());
    assert_eq!(
        upstream.seen.lock().await[1],
        warm_original,
        "keep-warm must replay the exact canonical request"
    );
    let headers = upstream.headers.lock().await;
    assert_eq!(headers[1]["accept"], "text/event-stream");
    assert!(!headers[1].contains_key("x-unrelated-client-header"));
    assert!(!headers[1].contains_key("x-extra-sensitive-header"));
    let report = warm_store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.provider_reported_cache_read_tokens, 88);
    assert_eq!(report.provider_reported_cache_write_tokens, 3);

    let mut always = short_ttl_config();
    always.compaction_policy = CompactionPolicy::Always;
    let always_store = Store::memory_with_key([103; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        always,
        always_store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![("content-type", "text/event-stream")],
                chunks: vec![b"event: response.completed\ndata: {\"response\":{\"output\":[{\"type\":\"compaction\",\"encrypted_content\":\"always\"}],\"usage\":{\"input_tokens\":7,\"output_tokens\":1}}}\n\n".to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let _ = post(&proxy, "/v1/responses", "always", original)
        .await
        .bytes()
        .await
        .unwrap();
    eventually_seen(&upstream, 2).await;
    eventually_checkpoint(&sessions, "always").await;
    eventually_events(&always_store, 2).await;
}

#[tokio::test]
async fn default_policy_records_foreground_metrics_without_background_traffic() {
    let store = Store::memory_with_key([117; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        Config::default(),
        store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![
                br#"{"output":[],"usage":{"input_tokens":17,"output_tokens":2}}"#.to_vec(),
            ],
            delay: Duration::ZERO,
        }],
    )
    .await;

    assert_eq!(
        post(
            &proxy,
            "/v1/responses",
            "default-policy",
            long_responses_request(),
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_events(&store, 1).await;
    assert_eq!(upstream.seen.lock().await.len(), 1);
    assert!(sessions.checkpoint("default-policy").await.is_none());
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.provider_reported_input_tokens, 17);
    assert!(report.background_outcomes.is_empty());
}

#[tokio::test]
async fn keep_warm_skips_stateful_responses_without_replay() {
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::KeepWarm;
    let store = Store::memory_with_key([115; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        config,
        store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![
                br#"{"output":[],"usage":{"input_tokens":100,"output_tokens":1}}"#.to_vec(),
            ],
            delay: Duration::ZERO,
        }],
    )
    .await;
    let mut stateful: serde_json::Value =
        serde_json::from_slice(&long_responses_request()).unwrap();
    stateful.as_object_mut().unwrap().remove("store");
    let _ = post(
        &proxy,
        "/v1/responses",
        "stateful-warm",
        serde_json::to_vec(&stateful).unwrap(),
    )
    .await
    .bytes()
    .await
    .unwrap();
    eventually_events(&store, 2).await;
    assert_eq!(
        upstream.seen.lock().await.len(),
        1,
        "unsafe keep-warm must not emit provider traffic"
    );
    assert!(sessions.checkpoint("stateful-warm").await.is_none());
    assert!(
        store
            .stats(StatsFilter::default())
            .unwrap()
            .background_outcomes
            .iter()
            .any(|outcome| {
                outcome.event_kind == "keep_warm"
                    && outcome.outcome == "unsafe_stateful_skip"
                    && outcome.event_count == 1
            })
    );
}

#[tokio::test]
async fn background_sse_truncation_and_status_failures_are_accounted() {
    let mut warm = short_ttl_config();
    warm.compaction_policy = CompactionPolicy::KeepWarm;
    let store = Store::memory_with_key([108; 32]);
    let (proxy, upstream, _) = pipeline_with(
        warm,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":100,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![("content-type", "text/event-stream")],
                chunks: vec![
                    br#"event: response.completed
data: {"response":{}}

"#
                    .to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":100,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![("content-type", "text/event-stream")],
                chunks: vec![
                    br#"event: error
data: {"type":"response.failed","response":{"status":"failed","usage":{"input_tokens":11,"output_tokens":1}}}

"#
                    .to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":100,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::TOO_MANY_REQUESTS,
                headers: vec![],
                chunks: vec![br#"{"error":"busy"}"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let _ = post(
        &proxy,
        "/v1/responses",
        "truncated",
        long_responses_request(),
    )
    .await
    .bytes()
    .await
    .unwrap();
    eventually_seen(&upstream, 2).await;
    eventually_events(&store, 2).await;
    let _ = post(&proxy, "/v1/responses", "status", long_responses_request())
        .await
        .bytes()
        .await
        .unwrap();
    eventually_seen(&upstream, 4).await;
    eventually_events(&store, 4).await;
    let _ = post(&proxy, "/v1/responses", "status", long_responses_request())
        .await
        .bytes()
        .await
        .unwrap();
    eventually_seen(&upstream, 6).await;
    eventually_events(&store, 6).await;
    let outcomes = store
        .stats(StatsFilter::default())
        .unwrap()
        .background_outcomes;
    assert!(outcomes.iter().any(|o| o.event_kind == "keep_warm"
        && o.outcome == "schema_error_sse"
        && o.event_count == 1));
    assert!(outcomes.iter().any(|o| o.event_kind == "keep_warm"
        && o.outcome == "provider_error"
        && o.event_count == 1));
    assert!(
        outcomes.iter().any(|o| o.event_kind == "keep_warm"
            && o.outcome == "status_4xx"
            && o.event_count == 1)
    );
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(
        (
            report.provider_reported_input_tokens,
            report.provider_reported_output_tokens
        ),
        (311, 4),
        "provider-error terminal usage must remain billable"
    );
    assert!(report.estimated_checkpoint_cost_micro_usd > 0);
}

#[tokio::test]
async fn checkpoint_sse_terminal_without_structured_output_is_schema_error() {
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::Always;
    let store = Store::memory_with_key([109; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![("content-type", "text/event-stream")],
                chunks: vec![
                    br#"event: response.completed
data: {"response":{"usage":{"input_tokens":7,"output_tokens":1}}}

"#
                    .to_vec(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let _ = post(
        &proxy,
        "/v1/responses",
        "checkpoint-missing-output",
        long_responses_request(),
    )
    .await
    .bytes()
    .await
    .unwrap();
    eventually_seen(&upstream, 2).await;
    eventually_events(&store, 2).await;
    assert!(
        sessions
            .checkpoint("checkpoint-missing-output")
            .await
            .is_none()
    );
    let report = store.stats(StatsFilter::default()).unwrap();
    assert!(
        report
            .background_outcomes
            .iter()
            .any(|o| o.event_kind == "checkpoint" && o.outcome == "schema_error_sse")
    );
    assert_eq!(
        (
            report.provider_reported_input_tokens,
            report.provider_reported_output_tokens
        ),
        (2007, 2),
        "billable terminal usage must survive checkpoint schema rejection"
    );
    assert!(
        report.estimated_checkpoint_cost_micro_usd > 0,
        "failed checkpoint provider traffic must still be charged"
    );
}

#[tokio::test]
async fn shutdown_drain_is_bounded_while_upstream_work_is_active() {
    let mut config = short_ttl_config();
    config.upstream_request_timeout_secs = 1;
    let store = Store::memory_with_key([104; 32]);
    let pipeline = restartable_pipeline(
        config,
        store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"{"output":[],"usage":{"input_tokens":1}}"#.to_vec()],
            delay: Duration::from_secs(5),
        }],
    )
    .await;
    let request = tokio::spawn({
        let proxy = pipeline.proxy.clone();
        async move {
            post(
                &proxy,
                "/v1/responses",
                "shutdown",
                json("responses", false),
            )
            .await
        }
    });
    eventually_seen(&pipeline.upstream, 1).await;
    pipeline.shutdown.cancel();
    pipeline.scheduler.cancel_all().await;
    timeout(Duration::from_secs(2), pipeline.server)
        .await
        .unwrap()
        .unwrap();
    let _ = timeout(Duration::from_secs(2), request).await;
    store.close_writer().unwrap();
}

#[tokio::test]
async fn shutdown_of_accepted_checkpoint_drains_provider_response() {
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::Always;
    // The old scheduler imposed an arbitrary five-second drain bound.  Keep
    // the provider response just beyond that boundary while remaining below
    // the configured body timeout; graceful shutdown must consume it and
    // account the provider result instead of dropping the HTTP future.
    config.upstream_request_timeout_secs = 10;
    let store = Store::memory_with_key([94; 32]);
    let pipeline = restartable_pipeline(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[{"type":"compaction","encrypted_content":"shutdown"}]}"#
                        .to_vec(),
                ],
                delay: Duration::from_secs(6),
            },
        ],
    )
    .await;
    assert_eq!(
        post(
            &pipeline.proxy,
            "/v1/responses",
            "shutdown-checkpoint",
            long_responses_request(),
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_seen(&pipeline.upstream, 2).await;
    pipeline.shutdown.cancel();
    pipeline.scheduler.cancel_all().await;
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.event_count, 2);
    assert_eq!(report.event_count, 2);
    assert_eq!(
        report
            .checkpoint_outcomes
            .iter()
            .filter(|outcome| outcome.outcome == "success")
            .map(|outcome| outcome.event_count)
            .sum::<usize>(),
        1,
        "shutdown must consume the provider response and record its actual success"
    );
    assert_eq!(
        report
            .checkpoint_outcomes
            .iter()
            .filter(|outcome| outcome.outcome == "transport_error")
            .map(|outcome| outcome.event_count)
            .sum::<usize>(),
        0,
        "a locally synthesized shutdown error would mask the consumed provider result"
    );
    assert!(
        pipeline
            .sessions
            .checkpoint("shutdown-checkpoint")
            .await
            .is_some(),
        "accepted provider compaction must activate after its response is drained"
    );
    pipeline.close(&store).await;
}

#[tokio::test]
async fn request_at_checkpoint_deadline_cancels_stale_activation() {
    let checkpoint = r#"{"facts":[],"decisions":[],"constraints":[],"open_tasks":[],"artifacts":[],"recent_context":"late"}"#;
    let store = Store::memory_with_key([92; 32]);
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::Always;
    let (proxy, upstream, _sessions) = pipeline_with(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    format!(
                        r#"{{"output_text":{}}}"#,
                        serde_json::to_string(checkpoint).unwrap()
                    )
                    .into_bytes(),
                ],
                delay: Duration::from_millis(500),
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let body = long_responses_request();
    let _ = post(&proxy, "/v1/responses", "race", body.clone())
        .await
        .bytes()
        .await
        .unwrap();
    eventually_seen(&upstream, 2).await;
    let _ = post(&proxy, "/v1/responses", "race", body)
        .await
        .bytes()
        .await
        .unwrap();
    tokio::time::sleep(Duration::from_millis(700)).await;
    assert!(
        store
            .recover_checkpoint(cash_burst::store::CheckpointRecoveryRequest {
                session_id: "race".into(),
                provider: "OpenAiResponses".into(),
                model: "gpt-5.6-terra".into(),
                now: 0
            })
            .unwrap()
            .is_none()
    );
    assert_eq!(
        store
            .stats(StatsFilter::default())
            .unwrap()
            .checkpoint_outcomes
            .len(),
        1,
        "an accepted provider attempt must have one terminal checkpoint outcome"
    );
}

#[tokio::test]
async fn file_backed_restart_recovers_only_valid_current_checkpoint() {
    use cash_burst::store::CheckpointRecoveryRequest;

    let state = tempfile::tempdir().unwrap();
    let database = state.path().join("cash-burst.sqlite3");
    let key = [93; 32];
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::Always;
    let first_store = Store::open_with_key(&database, key).unwrap();
    let first = restartable_pipeline(
        config.clone(),
        first_store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[{"type":"compaction","encrypted_content":"durable"}]}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    assert_eq!(
        post(
            &first.proxy,
            "/v1/responses",
            "restart",
            long_responses_request()
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_seen(&first.upstream, 2).await;
    eventually_events(&first_store, 2).await;
    eventually_checkpoint(&first.sessions, "restart").await;
    assert_eq!(
        first
            .sessions
            .checkpoint("restart")
            .await
            .unwrap()
            .generation,
        1
    );
    assert_eq!(
        first_store
            .stats(StatsFilter::default())
            .unwrap()
            .checkpoint_outcomes[0]
            .event_count,
        1
    );
    first.close(&first_store).await;

    let stale_store = Store::open_with_key(&database, key).unwrap();
    let after_provider_ttl = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64
        + 3;
    assert!(
        stale_store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "restart".into(),
                provider: "OpenAiResponses".into(),
                model: "gpt-5.6-terra".into(),
                now: after_provider_ttl
            })
            .unwrap()
            .is_some(),
        "local checkpoint retention must outlive the two-second provider cache TTL"
    );
    let stale = restartable_pipeline(
        config.clone(),
        stale_store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![
                br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
            ],
            delay: Duration::ZERO,
        }],
    )
    .await;
    let mut branch: serde_json::Value =
        serde_json::from_slice(&extended_long_responses_request("branch")).unwrap();
    branch["input"][0]["content"] = serde_json::json!("different branch root");
    assert_eq!(
        post(
            &stale.proxy,
            "/v1/responses",
            "restart",
            serde_json::to_vec(&branch).unwrap()
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_seen(&stale.upstream, 1).await;
    assert!(
        !String::from_utf8(stale.upstream.seen.lock().await[0].clone())
            .unwrap()
            .contains("Cash Burst validated checkpoint"),
        "durable rewind or branch must bypass the saved checkpoint"
    );
    stale.close(&stale_store).await;

    let resumed_store = Store::open_with_key(&database, key).unwrap();
    let resumed = restartable_pipeline(
        config.clone(),
        resumed_store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"{"output":[],"usage":{"input_tokens":3,"output_tokens":1}}"#.to_vec()],
            delay: Duration::ZERO,
        }],
    )
    .await;
    assert_eq!(
        post(
            &resumed.proxy,
            "/v1/responses",
            "restart",
            extended_long_responses_request("resume")
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_seen(&resumed.upstream, 1).await;
    let rewritten: serde_json::Value =
        serde_json::from_slice(&resumed.upstream.seen.lock().await[0]).unwrap();
    assert_eq!(rewritten["input"][0]["type"], "compaction");
    assert_eq!(rewritten["input"][0]["encrypted_content"], "durable");
    assert_eq!(resumed.sessions.current("restart").await, Some(2));
    assert_eq!(
        resumed_store
            .stats(StatsFilter::default())
            .unwrap()
            .event_count,
        4
    );
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    assert_eq!(
        resumed_store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "restart".into(),
                provider: "OpenAiResponses".into(),
                model: "other".into(),
                now
            })
            .unwrap_err(),
        "stored checkpoint provider/model mismatch"
    );
    let conn = rusqlite::Connection::open(&database).unwrap();
    conn.execute("UPDATE checkpoints SET checkpoint_hash=zeroblob(32)", [])
        .unwrap();
    assert_eq!(
        resumed_store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "restart".into(),
                provider: "OpenAiResponses".into(),
                model: "gpt-5.6-terra".into(),
                now
            })
            .unwrap_err(),
        "stored checkpoint integrity invalid"
    );
    resumed.close(&resumed_store).await;

    let race_store = Store::open_with_key(&database, key).unwrap();
    let race = restartable_pipeline(
        config,
        race_store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[{"type":"compaction","encrypted_content":"race"}]}"#.to_vec(),
                ],
                delay: Duration::from_millis(500),
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    let body = long_responses_request();
    assert_eq!(
        post(&race.proxy, "/v1/responses", "restart-race", body.clone())
            .await
            .status(),
        StatusCode::OK
    );
    eventually_seen(&race.upstream, 2).await;
    assert_eq!(
        post(&race.proxy, "/v1/responses", "restart-race", body)
            .await
            .status(),
        StatusCode::OK
    );
    tokio::time::sleep(Duration::from_millis(700)).await;
    assert!(
        race_store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "restart-race".into(),
                provider: "OpenAiResponses".into(),
                model: "gpt-5.6-terra".into(),
                now: 0
            })
            .unwrap()
            .is_none()
    );
    assert_eq!(race.sessions.current("restart-race").await, Some(2));
    assert_eq!(
        race_store
            .stats(StatsFilter::default())
            .unwrap()
            .checkpoint_outcomes
            .len(),
        1
    );
    race.close(&race_store).await;
    let reopened = Store::open_with_key(&database, key).unwrap();
    let after_race = restartable_pipeline(
        short_ttl_config(),
        reopened.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"{"output":[],"usage":{"input_tokens":2,"output_tokens":1}}"#.to_vec()],
            delay: Duration::ZERO,
        }],
    )
    .await;
    assert_eq!(
        post(
            &after_race.proxy,
            "/v1/responses",
            "restart-race",
            long_responses_request()
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_seen(&after_race.upstream, 1).await;
    assert!(
        !String::from_utf8(after_race.upstream.seen.lock().await[0].clone())
            .unwrap()
            .contains("Cash Burst validated checkpoint")
    );
    after_race.close(&reopened).await;
}

#[tokio::test]
async fn offline_evaluation_preserves_restart_accounting_and_hurdle_rejection() {
    use cash_burst::store::CheckpointRecoveryRequest;

    let state = tempfile::tempdir().unwrap();
    let database = state.path().join("cash-burst.sqlite3");
    let key = [95; 32];
    let original = long_responses_request();
    let initial_store = Store::open_with_key(&database, key).unwrap();
    let mut initial_config = short_ttl_config();
    // This restart/rewrite fixture verifies the explicit `Always` control.
    // Adaptive now requires completed post-idle reuse evidence and therefore
    // must not manufacture its first checkpoint from a configured forecast.
    initial_config.compaction_policy = CompactionPolicy::Always;
    let initial = restartable_pipeline(
        initial_config,
        initial_store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"output":[{"type":"compaction","encrypted_content":"offline-proof"}],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    assert_eq!(
        post(
            &initial.proxy,
            "/v1/responses",
            "offline-proof",
            original.clone()
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_seen(&initial.upstream, 2).await;
    eventually_checkpoint(&initial.sessions, "offline-proof").await;
    let initial_report = initial_store.stats(StatsFilter::default()).unwrap();
    assert_eq!(initial_report.event_count, 2);
    assert_eq!(initial_report.checkpoint_outcomes.len(), 1);
    assert_eq!(
        (
            initial_report.checkpoint_outcomes[0].outcome.as_str(),
            initial_report.checkpoint_outcomes[0].event_count,
        ),
        ("success", 1)
    );
    assert!(
        initial_report.estimated_checkpoint_cost_micro_usd > 0,
        "a checkpoint response without usage must use the labeled local estimate"
    );
    initial.close(&initial_store).await;

    let resumed_store = Store::open_with_key(&database, key).unwrap();
    assert!(
        resumed_store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "offline-proof".into(),
                provider: "OpenAiResponses".into(),
                model: "gpt-5.6-terra".into(),
                now: 0,
            })
            .unwrap()
            .is_some()
    );
    let mut resumed_config = short_ttl_config();
    resumed_config.compaction_policy = CompactionPolicy::Always;
    let resumed = restartable_pipeline(
        resumed_config,
        resumed_store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![br#"{"output":[],"usage":{"input_tokens":41,"output_tokens":2,"input_tokens_details":{"cached_tokens":37},"cache_write_tokens":0}}"#.to_vec()],
            delay: Duration::ZERO,
        }],
    )
    .await;
    assert_eq!(
        post(
            &resumed.proxy,
            "/v1/responses",
            "offline-proof",
            extended_long_responses_request("offline resume")
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_seen(&resumed.upstream, 1).await;
    eventually_events(&resumed_store, 3).await;
    let rewritten = resumed.upstream.seen.lock().await[0].clone();
    let reduction = 1.0 - (rewritten.len() as f64 / original.len() as f64);
    assert!(
        reduction >= 0.75,
        "warm upstream request reduction was {reduction:.3}"
    );
    assert!(
        String::from_utf8(rewritten)
            .unwrap()
            .contains("encrypted_content")
    );
    let report = resumed_store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.event_count, 3);
    assert_eq!(
        (
            report.provider_reported_input_tokens,
            report.provider_reported_output_tokens,
            report.provider_reported_cache_read_tokens,
            report.provider_reported_cache_write_tokens,
        ),
        (4041, 4, 37, 0),
        "provider-shaped usage is accounted independently from local estimates"
    );
    assert!(report.estimated_avoided_tokens > 0);
    assert!(report.estimated_gross_savings_micro_usd > 0);
    assert!(
        report.estimated_net_savings_micro_usd <= 0,
        "the explicit always-control must expose a conservatively priced loss rather than claim savings"
    );
    assert_eq!(report.checkpoint_outcomes.len(), 1);
    resumed.close(&resumed_store).await;

    let rejected_store = Store::memory_with_key([96; 32]);
    let mut rejected_config = rejected_hurdle_config();
    // This branch proves the configured economic hurdle for the explicit
    // Always control. Adaptive is foreground/native and intentionally has no
    // background economic-reject event to assert here.
    rejected_config.compaction_policy = CompactionPolicy::Always;
    let (proxy, upstream, sessions) = pipeline_with(
        rejected_config,
        rejected_store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![
                br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
            ],
            delay: Duration::ZERO,
        }],
    )
    .await;
    assert_eq!(
        post(&proxy, "/v1/responses", "hurdle-rejected", original)
            .await
            .status(),
        StatusCode::OK
    );
    eventually_events(&rejected_store, 2).await;
    checkpoint_never_activates_within(
        &sessions,
        &upstream,
        "hurdle-rejected",
        Duration::from_secs(2),
    )
    .await;
    let rejected_report = rejected_store.stats(StatsFilter::default()).unwrap();
    assert_eq!(rejected_report.event_count, 2);
    assert_eq!(
        rejected_report.checkpoint_outcomes[0].outcome,
        "economic_reject"
    );
    assert!(
        rejected_report
            .background_outcomes
            .iter()
            .any(|o| o.event_kind == "checkpoint" && o.outcome == "economic_reject")
    );
}

fn percentile_micros(samples: &mut [u128], percentile: usize) -> u128 {
    samples.sort_unstable();
    let index = (samples.len() * percentile).div_ceil(100).saturating_sub(1);
    samples[index]
}

#[tokio::test]
#[ignore = "release-only offline loopback benchmark; run with --ignored --nocapture"]
async fn release_benchmark_reports_honest_compacted_replay_baseline() {
    const WARMUPS: usize = 20;
    const SAMPLES: usize = 200;
    const EXPECTED_FIXTURES: usize = 1 + 2 * (WARMUPS + SAMPLES);
    let checkpoint = r#"{"facts":[],"decisions":[],"constraints":[],"open_tasks":[],"artifacts":[],"recent_context":"benchmark"}"#;
    let reply = || Fixture {
        status: StatusCode::OK,
        headers: vec![],
        chunks: vec![br#"{"output":[],"usage":{"input_tokens":10,"output_tokens":1}}"#.to_vec()],
        delay: Duration::ZERO,
    };
    let mut fixtures = Vec::with_capacity(EXPECTED_FIXTURES);
    fixtures.extend((0..EXPECTED_FIXTURES).map(|_| reply()));
    assert_eq!(fixtures.len(), EXPECTED_FIXTURES);
    let store = Store::memory_with_key([97; 32]);
    let base = long_responses_request();
    let base_json: serde_json::Value = serde_json::from_slice(&base).unwrap();
    store
        .activate_checkpoint(
            cash_burst::store::CheckpointActivation {
                session_id: "benchmark".into(),
                provider: "OpenAiResponses".into(),
                model: "gpt-5.6-terra".into(),
                generation: 1,
                created_at: 0,
                expires_at: i64::MAX,
                checkpoint: serde_json::from_str(checkpoint).unwrap(),
                source_lineage: cash_burst::provider::source_lineage(
                    cash_burst::model::ProviderKind::OpenAiResponses,
                    &base_json,
                )
                .unwrap(),
                provenance: "release-benchmark-fixture".into(),
            },
            cash_burst::store::metrics::MetricEvent {
                provider: "OpenAiResponses".into(),
                model: "gpt-5.6-terra".into(),
                counting_method: "test_fixture".into(),
                pricing_profile_version: "test_fixture".into(),
                ..Default::default()
            },
        )
        .unwrap();
    let pipeline = restartable_pipeline(Config::default(), store.clone(), fixtures).await;
    let cold = extended_long_responses_request("benchmark extension");
    assert_eq!(
        post(&pipeline.proxy, "/v1/responses", "benchmark", cold.clone())
            .await
            .status(),
        StatusCode::OK
    );
    eventually_seen(&pipeline.upstream, 1).await;
    let warm_body = pipeline.upstream.seen.lock().await[0].clone();
    let client = reqwest::Client::new();
    let direct_url = format!("{}/v1/responses", pipeline.upstream_url);
    let direct_request = || {
        client
            .post(&direct_url)
            .header("content-type", "application/json")
            .body(warm_body.clone())
    };
    for _ in 0..WARMUPS {
        assert_eq!(
            direct_request().send().await.unwrap().status(),
            StatusCode::OK
        );
    }
    let mut direct_latencies = Vec::with_capacity(SAMPLES);
    let direct_started = Instant::now();
    let mut direct_successes = 0;
    for _ in 0..SAMPLES {
        let started = Instant::now();
        let response = direct_request().send().await.unwrap();
        if response.status() == StatusCode::OK {
            direct_successes += 1;
        }
        response.bytes().await.unwrap();
        direct_latencies.push(started.elapsed().as_micros());
    }
    let direct_elapsed = direct_started.elapsed().as_secs_f64();
    for _ in 0..WARMUPS {
        assert_eq!(
            post(&pipeline.proxy, "/v1/responses", "benchmark", cold.clone())
                .await
                .status(),
            StatusCode::OK
        );
    }
    let mut proxied_latencies = Vec::with_capacity(SAMPLES);
    let proxied_started = Instant::now();
    let mut proxied_successes = 0;
    for _ in 0..SAMPLES {
        let started = Instant::now();
        let response = post(&pipeline.proxy, "/v1/responses", "benchmark", cold.clone()).await;
        if response.status() == StatusCode::OK {
            proxied_successes += 1;
        }
        response.bytes().await.unwrap();
        proxied_latencies.push(started.elapsed().as_micros());
    }
    let proxied_elapsed = proxied_started.elapsed().as_secs_f64();
    assert_eq!(
        direct_successes, SAMPLES,
        "direct replay must be 100% successful"
    );
    assert_eq!(
        proxied_successes, SAMPLES,
        "compacted replay must be 100% successful"
    );
    let direct_p50 = percentile_micros(&mut direct_latencies.clone(), 50);
    let direct_p95 = percentile_micros(&mut direct_latencies.clone(), 95);
    let proxied_p50 = percentile_micros(&mut proxied_latencies.clone(), 50);
    let proxied_p95 = percentile_micros(&mut proxied_latencies.clone(), 95);
    let p95_overhead = proxied_p95.saturating_sub(direct_p95);
    let upstream_byte_reduction_ratio = 1.0 - (warm_body.len() as f64 / cold.len() as f64);
    assert!(
        upstream_byte_reduction_ratio >= 0.75,
        "compacted replay must reduce upstream request bytes by at least 75%; got {upstream_byte_reduction_ratio:.3}"
    );
    println!(
        "{}",
        serde_json::json!({
            "benchmark": "offline_loopback_compacted_replay",
            "samples": SAMPLES,
            "warmups": WARMUPS,
            "direct_baseline": "direct replay of captured compact upstream request",
            "direct_successes": direct_successes,
            "proxied_warm_successes": proxied_successes,
            "direct_p50_us": direct_p50,
            "direct_p95_us": direct_p95,
            "proxied_warm_p50_us": proxied_p50,
            "proxied_warm_p95_us": proxied_p95,
            "direct_throughput_rps": SAMPLES as f64 / direct_elapsed,
            "proxied_warm_throughput_rps": SAMPLES as f64 / proxied_elapsed,
            "throughput_ratio_proxied_over_direct": direct_elapsed / proxied_elapsed,
            "cold_upstream_request_bytes": cold.len(),
            "warm_upstream_request_bytes": warm_body.len(),
            "upstream_byte_reduction_ratio": upstream_byte_reduction_ratio,
            "p95_proxy_overhead_us": p95_overhead,
        })
    );
    pipeline.close(&store).await;
}

#[tokio::test]
#[cfg(feature = "test-hooks")]
async fn writer_failure_requires_a_writer_probe_before_a_later_checkpoint_can_activate() {
    let store = Store::memory_with_key([94; 32]);
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::Always;
    let pipeline = restartable_pipeline(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[{"type":"compaction","encrypted_content":"first"}]}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[],"usage":{"input_tokens":2000,"output_tokens":1}}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![
                    br#"{"output":[{"type":"compaction","encrypted_content":"second"}]}"#.to_vec(),
                ],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;
    assert_eq!(
        post(
            &pipeline.proxy,
            "/v1/responses",
            "writer",
            long_responses_request()
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_events(&store, 1).await;
    store.fail_next_writer_commands_for_test(2);
    eventually_seen(&pipeline.upstream, 2).await;
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert!(
        !pipeline
            .persistence_healthy
            .load(std::sync::atomic::Ordering::Acquire)
    );
    assert!(pipeline.sessions.checkpoint("writer").await.is_none());
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 1);
    assert_eq!(
        post(
            &pipeline.proxy,
            "/v1/responses",
            "writer",
            long_responses_request()
        )
        .await
        .status(),
        StatusCode::SERVICE_UNAVAILABLE
    );
    assert_eq!(pipeline.upstream.seen.lock().await.len(), 2);
    assert!(
        !pipeline
            .persistence_healthy
            .load(std::sync::atomic::Ordering::Acquire)
    );
    store.fail_next_writer_commands_for_test(0);
    assert!(store.writer_probe().is_ok());
    assert_eq!(
        post(
            &pipeline.proxy,
            "/v1/responses",
            "writer",
            long_responses_request()
        )
        .await
        .status(),
        StatusCode::OK
    );
    eventually_seen(&pipeline.upstream, 4).await;
    eventually_events(&store, 3).await;
    eventually_checkpoint(&pipeline.sessions, "writer").await;
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.event_count, 3);
    assert_eq!(report.checkpoint_outcomes.len(), 1);
    assert_eq!(
        (
            report.checkpoint_outcomes[0].outcome.as_str(),
            report.checkpoint_outcomes[0].event_count
        ),
        ("success", 1)
    );
    assert!(!format!("{report:?}").contains("private"));
    pipeline.close(&store).await;
}

#[test]
fn adapter_and_header_contracts_remain_strict() {
    use cash_burst::{
        checkpoint::checkpoint_cost_micro_usd,
        model::{ProviderKind, Usage},
        provider::{adapter, model_profile, validate_session_id},
        proxy::forward_headers,
    };
    use http::{HeaderMap, HeaderValue};
    use serde_json::json;

    let mut headers = HeaderMap::new();
    headers.insert(
        "x-cash-burst-session-id",
        HeaderValue::from_static("session-a"),
    );
    headers.insert("connection", HeaderValue::from_static("close"));
    assert!(validate_session_id("session-a").is_ok());
    assert!(validate_session_id("\n").is_err());
    assert!(!forward_headers(&headers).contains_key("x-cash-burst-session-id"));

    let responses = adapter(ProviderKind::OpenAiResponses, false);
    assert_eq!(
        responses
            .usage_from_json(&json!({"usage":{"input_tokens":2,"output_tokens":1,"input_tokens_details":{"cached_tokens":1}}}))
            .unwrap()
            .cache_read_tokens,
        1
    );
    let wrapped = json!({"response":{"status":"completed","output":[],"usage":{"input_tokens":13,"output_tokens":2,"input_tokens_details":{"cached_tokens":5}}}});
    assert!(responses.successful_response(&wrapped));
    assert!(responses.successful_response(
        &json!({"response":{"status":"completed","error":null,"usage":{"input_tokens":1}}})
    ));
    assert_eq!(
        responses
            .usage_from_json(&wrapped)
            .unwrap()
            .cache_read_tokens,
        5
    );
    assert!(!responses.successful_response(&json!({"response":{"status":"failed","output":[]}})));
    assert!(!responses.successful_response(
        &json!({"response":{"status":"completed","error":{"message":"nope"}}})
    ));
    assert!(responses.successful_response(&json!({"usage":{"input_tokens":0}})));
    assert!(!responses.successful_response(&json!({"usage":{"input_tokens":"0"}})));
    assert!(!responses.successful_response(&json!({"usage":{"output_tokens":1}})));
    assert!(
        !responses
            .successful_response(&json!({"error":{"message":"nope"},"usage":{"input_tokens":1}}))
    );
    assert!(
        !responses.successful_response(
            &json!({"response":{"status":"failed","usage":{"input_tokens":1}}})
        )
    );
    let mut profile = model_profile(
        ProviderKind::AnthropicMessages,
        "claude-sonnet-4-20250514",
        None,
    )
    .unwrap();
    profile.cache_read_micro_usd_per_million_tokens = 300_000;
    assert_eq!(
        checkpoint_cost_micro_usd(
            &Usage {
                cache_read_tokens: 1,
                ..Usage::default()
            },
            &profile,
        ),
        Some(1)
    );
}

#[tokio::test]
async fn usage_only_json_keep_warm_response_records_usage_and_success() {
    let mut config = short_ttl_config();
    config.compaction_policy = CompactionPolicy::KeepWarm;
    let original = long_responses_request();
    let store = Store::memory_with_key([114; 32]);
    let (proxy, upstream, _) = pipeline_with(
        config,
        store.clone(),
        vec![
            Fixture {
                status: StatusCode::OK,
                headers: vec![],
                chunks: vec![br#"{"usage":{"input_tokens":100,"output_tokens":1}}"#.to_vec()],
                delay: Duration::ZERO,
            },
            Fixture {
                status: StatusCode::OK,
                headers: vec![("content-type", "application/json")],
                chunks: vec![br#"{"response":{"status":"completed","output":[],"usage":{"input_tokens":99,"output_tokens":1,"input_tokens_details":{"cached_tokens":88},"cache_write_tokens":3}}}"#.to_vec()],
                delay: Duration::ZERO,
            },
        ],
    )
    .await;

    let _ = post(&proxy, "/v1/responses", "wrapped-json", original.clone())
        .await
        .bytes()
        .await
        .unwrap();
    eventually_seen(&upstream, 2).await;
    eventually_events(&store, 2).await;
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&upstream.seen.lock().await[1]).unwrap(),
        serde_json::from_slice::<serde_json::Value>(&original).unwrap(),
        "keep-warm must replay the exact canonical request"
    );
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.provider_reported_cache_read_tokens, 88);
    assert_eq!(report.provider_reported_cache_write_tokens, 3);
    assert!(report.background_outcomes.iter().any(|outcome| {
        outcome.event_kind == "keep_warm"
            && outcome.outcome == "success"
            && outcome.event_count == 1
    }));
}

#[test]
fn native_tool_items_survive_provider_rewrites() {
    use cash_burst::{
        model::{Checkpoint, ProviderKind},
        provider::adapter,
    };
    use http::{HeaderMap, HeaderValue};
    use serde_json::json;

    let mut headers = HeaderMap::new();
    headers.insert("x-cash-burst-session-id", HeaderValue::from_static("s"));
    let checkpoint = Checkpoint {
        facts: vec![],
        decisions: vec![],
        constraints: vec![],
        open_tasks: vec![],
        artifacts: vec![],
        recent_context: "x".into(),
        provider_native_output: Vec::new(),
    };
    let responses = adapter(ProviderKind::OpenAiResponses, false);
    let facts = responses
        .inspect_request(
            &json!({"model":"gpt-5.6-terra","input":[
                {"role":"developer","content":"stable"}, {"role":"user","content":"old"},
                {"type":"function_call","call_id":"c","name":"lookup","arguments":"{}"},
                {"role":"user","content":"new"}, {"role":"assistant","content":"tail"}
            ]}),
            &headers,
        )
        .unwrap();
    assert!(
        responses.rewrite_request(&facts, &checkpoint, 0).unwrap()["input"]
            .as_array()
            .unwrap()
            .iter()
            .any(|item| item["type"] == "function_call")
    );
    let anthropic = adapter(ProviderKind::AnthropicMessages, false);
    let facts = anthropic.inspect_request(&json!({"model":"claude-sonnet-4-20250514","messages":[
        {"role":"assistant","content":[{"type":"tool_use","id":"c","name":"lookup","input":{}}]},
        {"role":"user","content":[{"type":"tool_result","tool_use_id":"c","content":"ok"}]},
        {"role":"user","content":"new"}
    ]}), &headers).unwrap();
    let rewritten = anthropic.rewrite_request(&facts, &checkpoint, 0).unwrap();
    let items = rewritten["messages"].as_array().unwrap();
    assert!(items.iter().any(|item| {
        item.pointer("/content/0/type")
            .and_then(serde_json::Value::as_str)
            == Some("tool_use")
    }));
    assert!(items.iter().any(|item| {
        item.pointer("/content/0/type")
            .and_then(serde_json::Value::as_str)
            == Some("tool_result")
    }));
}

#[tokio::test]
async fn adaptive_inert_tool_schemas_do_not_skip_compaction_for_openai_and_anthropic() {
    let openai_body = serde_json::to_vec(&serde_json::json!({
        "model": "gpt-5.6-terra",
        "store": false,
        "input": [{"role": "user", "content": "create a ticket"}],
        "tools": [{
            "type": "function",
            "name": "create_ticket",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "password": {"type": "string"}
                }
            }
        }]
    }))
    .unwrap();
    let openai_store = Store::memory_with_key([43; 32]);
    let (proxy, upstream, sessions) = pipeline_with(
        short_ttl_config(),
        openai_store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![
                br#"{"output":[],"usage":{"input_tokens":100,"output_tokens":1,"input_tokens_details":{"cached_tokens":0}}}"#
                    .to_vec(),
            ],
            delay: Duration::ZERO,
        }],
    )
    .await;
    let response = post(
        &proxy,
        "/v1/responses",
        "sensitive-openai",
        openai_body.clone(),
    )
    .await;
    assert_eq!(response.status(), StatusCode::OK);
    let _ = response.bytes().await.unwrap();
    eventually_seen(&upstream, 1).await;
    eventually_events(&openai_store, 1).await;
    checkpoint_never_activates_within(
        &sessions,
        &upstream,
        "sensitive-openai",
        Duration::from_millis(1_100),
    )
    .await;
    assert_eq!(upstream.seen.lock().await[0], openai_body);
    assert!(
        !openai_store
            .stats(StatsFilter::default())
            .unwrap()
            .background_outcomes
            .iter()
            .any(|outcome| outcome.outcome == "sensitive_state_skip")
    );

    let anthropic_body = serde_json::to_vec(&serde_json::json!({
        "model": "claude-sonnet-4-20250514",
        "max_tokens": 8,
        "messages": [{"role": "user", "content": "create a ticket"}],
        "tools": [{
            "name": "create_ticket",
            "input_schema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "password": {"type": "string"}
                }
            }
        }]
    }))
    .unwrap();
    let anthropic_store = Store::memory_with_key([44; 32]);
    let mut anthropic_config = Config::default();
    anthropic_config.compaction_policy = CompactionPolicy::Adaptive;
    let (proxy, upstream, _sessions) = pipeline_with(
        anthropic_config,
        anthropic_store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![
                br#"{"type":"message","content":[],"usage":{"input_tokens":100,"output_tokens":1}}"#
                    .to_vec(),
            ],
            delay: Duration::ZERO,
        }],
    )
    .await;
    let response = post(
        &proxy,
        "/v1/messages",
        "sensitive-anthropic",
        anthropic_body.clone(),
    )
    .await;
    assert_eq!(response.status(), StatusCode::OK);
    let _ = response.bytes().await.unwrap();
    eventually_seen(&upstream, 1).await;
    eventually_events(&anthropic_store, 1).await;
    assert_eq!(upstream.seen.lock().await[0], anthropic_body);
    assert!(
        !anthropic_store
            .stats(StatsFilter::default())
            .unwrap()
            .background_outcomes
            .iter()
            .any(|outcome| outcome.outcome == "sensitive_state_skip")
    );
}

#[tokio::test]
async fn adaptive_sensitive_suffix_cannot_recover_or_rewrite_checkpoint() {
    let base = serde_json::json!({
        "model": "gpt-5.6-terra",
        "store": false,
        "input": [{"role": "user", "content": "safe prefix"}]
    });
    let sensitive = serde_json::json!({
        "model": "gpt-5.6-terra",
        "store": false,
        "input": [
            {"role": "user", "content": "safe prefix"},
            {"role": "user", "content": "password=do-not-summarize"}
        ]
    });
    let source = source_lineage(ProviderKind::OpenAiResponses, &base).unwrap();
    let durable_store = Store::memory_with_key([45; 32]);
    durable_store
        .activate_checkpoint_without_event_sync(CheckpointActivation {
            session_id: "sensitive-suffix".into(),
            provider: format!("{:?}", ProviderKind::OpenAiResponses),
            model: "gpt-5.6-terra".into(),
            generation: 1,
            created_at: 0,
            expires_at: i64::MAX,
            checkpoint: Checkpoint {
                facts: vec!["safe summary".into()],
                decisions: Vec::new(),
                constraints: Vec::new(),
                open_tasks: Vec::new(),
                artifacts: Vec::new(),
                recent_context: "safe".into(),
                provider_native_output: Vec::new(),
            },
            source_lineage: source,
            provenance: "test:sensitive".into(),
        })
        .unwrap();
    let sensitive_body = serde_json::to_vec(&sensitive).unwrap();
    let (proxy, upstream, sessions) = pipeline_with(
        short_ttl_config(),
        durable_store.clone(),
        vec![Fixture {
            status: StatusCode::OK,
            headers: vec![],
            chunks: vec![
                br#"{"output":[],"usage":{"input_tokens":100,"output_tokens":1,"input_tokens_details":{"cached_tokens":0}}}"#
                    .to_vec(),
            ],
            delay: Duration::ZERO,
        }],
    )
    .await;
    let response = post(
        &proxy,
        "/v1/responses",
        "sensitive-suffix",
        sensitive_body.clone(),
    )
    .await;
    assert_eq!(response.status(), StatusCode::OK);
    let _ = response.bytes().await.unwrap();
    eventually_seen(&upstream, 1).await;
    eventually_events(&durable_store, 2).await;
    assert_eq!(upstream.seen.lock().await[0], sensitive_body);
    assert!(sessions.checkpoint("sensitive-suffix").await.is_none());
    assert!(
        durable_store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "sensitive-suffix".into(),
                provider: format!("{:?}", ProviderKind::OpenAiResponses),
                model: "gpt-5.6-terra".into(),
                now: i64::MAX - 1,
            })
            .unwrap()
            .is_none()
    );
    assert!(
        durable_store
            .stats(StatsFilter::default())
            .unwrap()
            .background_outcomes
            .iter()
            .any(|outcome| outcome.outcome == "sensitive_state_skip")
    );
}
