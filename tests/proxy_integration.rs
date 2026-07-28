//! Real loopback pipeline proof: client -> Cash Burst -> ephemeral upstream.
use axum::{
    Router,
    body::{Body, to_bytes},
    extract::State,
    http::{HeaderName, HeaderValue, Request, StatusCode},
    response::Response,
    routing::any,
};
use cash_burst::{
    config::Config,
    proxy::{ProxyState, router},
    scheduler::Scheduler,
    sessions::SessionRegistry,
    store::{Store, metrics::StatsFilter},
};
use futures_util::{StreamExt, stream};
use std::{collections::VecDeque, sync::Arc, time::Duration};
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
}

async fn upstream_handler(
    State(upstream): State<Upstream>,
    request: Request<Body>,
) -> Response<Body> {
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
    config.anthropic_url = upstream_url;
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

async fn post(proxy: &str, path: &str, session: &str, bytes: Vec<u8>) -> reqwest::Response {
    timeout(
        Duration::from_secs(3),
        reqwest::Client::new()
            .post(format!("{proxy}{path}"))
            .header("x-cash-burst-session-id", session)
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
            let actual = store.stats(StatsFilter::default()).unwrap().event_count;
            if actual == count {
                break;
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

fn json(kind: &str, stream: bool) -> Vec<u8> {
    match kind {
        "chat" => format!(r#"{{ "model" : "gpt-5.6-terra", "stream":{stream}, "messages":[{{"role":"user","content":"hello"}}] }}"#).into_bytes(),
        "responses" => format!(r#"{{ "model" : "gpt-5.6-terra", "stream":{stream}, "input":[{{"role":"user","content":"hello"}}] }}"#).into_bytes(),
        _ => format!(r#"{{ "model" : "claude-sonnet-4-20250514", "stream":{stream}, "max_tokens":4, "messages":[{{"role":"user","content":"hello"}}] }}"#).into_bytes(),
    }
}

#[tokio::test]
async fn loopback_unrewritten_bytes_and_buffered_metrics_cover_all_protocols() {
    let fixtures = vec![
        Fixture { status: StatusCode::OK, headers: vec![("x-upstream", "chat")], chunks: vec![br#"{"usage":{"prompt_tokens":11,"completion_tokens":3,"prompt_tokens_details":{"cached_tokens":2},"cache_write_tokens":1}}"#.to_vec()], delay: Duration::ZERO },
        Fixture { status: StatusCode::OK, headers: vec![("x-upstream", "responses")], chunks: vec![br#"{"usage":{"input_tokens":12,"output_tokens":4,"input_tokens_details":{"cached_tokens":3},"cache_write_tokens":2}}"#.to_vec()], delay: Duration::ZERO },
        Fixture { status: StatusCode::OK, headers: vec![("x-upstream", "anthropic")], chunks: vec![br#"{"usage":{"input_tokens":13,"output_tokens":5,"cache_read_input_tokens":4,"cache_creation_input_tokens":3}}"#.to_vec()], delay: Duration::ZERO },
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
            .header("content-type", "application/json")
            .body(json("responses", true))
            .send(),
    )
    .await
    .unwrap();
    if let Ok(response) = oversized {
        assert!(response.bytes().await.is_err());
    }
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 0);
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
        responses.rewrite_request(&facts, &checkpoint).unwrap()["input"]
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
    let rewritten = anthropic.rewrite_request(&facts, &checkpoint).unwrap();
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
