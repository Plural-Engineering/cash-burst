use cash_burst::{
    checkpoint::checkpoint_cost_micro_usd,
    model::{ProviderKind, Usage},
    provider::{adapter, model_profile, validate_session_id},
    proxy::forward_headers,
};
use http::{HeaderMap, HeaderValue};
use proptest::prelude::*;
use serde_json::json;
#[test]
fn identities_and_headers_are_safe() {
    assert!(validate_session_id("session-a").is_ok());
    assert!(validate_session_id("\n").is_err());
    let mut h = HeaderMap::new();
    h.insert("x-cash-burst-session-id", HeaderValue::from_static("s"));
    h.insert("connection", HeaderValue::from_static("close"));
    assert!(!forward_headers(&h).contains_key("x-cash-burst-session-id"));
    assert!(!forward_headers(&h).contains_key("connection"));
}
#[test]
fn all_provider_usage_is_normalized() {
    let mut h = HeaderMap::new();
    h.insert("x-cash-burst-session-id", HeaderValue::from_static("s"));
    let o = adapter(ProviderKind::OpenAiResponses, false);
    assert_eq!(
        o.inspect_request(&json!({"model":"gpt-5.6","input":[]}), &h)
            .unwrap()
            .model,
        "gpt-5.6"
    );
    assert_eq!(o.usage_from_json(&json!({"usage":{"input_tokens":2,"output_tokens":1,"input_tokens_details":{"cached_tokens":1}}})).unwrap().cache_read_tokens,1);
    let a = adapter(ProviderKind::AnthropicMessages, false);
    assert_eq!(
        a.usage_from_json(
            &json!({"usage":{"input_tokens":2,"output_tokens":1,"cache_read_input_tokens":1}})
        )
        .unwrap()
        .cache_read_tokens,
        1
    );
}

#[test]
fn provider_profiles_checkpoint_shapes_and_rewrites_are_strict() {
    let mut h = HeaderMap::new();
    h.insert("x-cash-burst-session-id", HeaderValue::from_static("s"));
    let openai = adapter(ProviderKind::OpenAiChat, false);
    assert!(
        openai
            .inspect_request(&json!({"model":"unknown","messages":[]}), &h)
            .is_err()
    );
    let facts = openai.inspect_request(&json!({"model":"gpt-5.6","messages":[{"role":"system","content":"stable"},{"role":"user","content":"old"},{"role":"assistant","content":"old"},{"role":"user","content":"new"}]}), &h).unwrap();
    let checkpoint = openai.checkpoint_from_json(&json!({"choices":[{"message":{"content":"{\"facts\":[],\"decisions\":[],\"constraints\":[],\"open_tasks\":[],\"artifacts\":[],\"recent_context\":\"x\"}"}}]})).unwrap();
    let rewritten = openai.rewrite_request(&facts, &checkpoint).unwrap();
    let messages = rewritten["messages"].as_array().unwrap();
    assert_eq!(messages[0]["content"], "stable");
    assert_eq!(messages.last().unwrap()["content"], "new");
    let anthropic = adapter(ProviderKind::AnthropicMessages, false);
    assert!(
        anthropic
            .inspect_request(&json!({"model":"unknown","messages":[]}), &h)
            .is_err()
    );
    assert!(
        anthropic
            .checkpoint_from_json(&json!({"content":[{"text":"{}"}]}))
            .is_err()
    );
}

#[test]
fn responses_rewrite_keeps_native_function_items() {
    let mut h = HeaderMap::new();
    h.insert("x-cash-burst-session-id", HeaderValue::from_static("s"));
    let openai = adapter(ProviderKind::OpenAiResponses, false);
    let facts = openai
        .inspect_request(
            &json!({"model":"gpt-5.6","input":[
                {"role":"developer","content":"stable"},
                {"role":"user","content":"old"},
                {"type":"function_call","call_id":"call_1","name":"lookup","arguments":"{}"},
                {"role":"assistant","content":"old"},
                {"role":"user","content":"new"},
                {"role":"assistant","content":"tail"}
            ]}),
            &h,
        )
        .unwrap();
    let checkpoint = openai
        .checkpoint_from_json(&json!({"output_text":"{\"facts\":[],\"decisions\":[],\"constraints\":[],\"open_tasks\":[],\"artifacts\":[],\"recent_context\":\"x\"}"}))
        .unwrap();
    let input = openai.rewrite_request(&facts, &checkpoint).unwrap()["input"]
        .as_array()
        .unwrap()
        .clone();
    assert!(input.iter().any(|item| item["type"] == "function_call"));
}

#[test]
fn prices_keep_fractional_per_million_rates_exact_until_ledger_rounding() {
    // $0.30/M is 300,000 micro-USD/M; one token must not be rounded to zero.
    let mut profile = model_profile(
        ProviderKind::AnthropicMessages,
        "claude-sonnet-4-20250514",
        None,
    )
    .unwrap();
    profile.cache_read_micro_usd_per_token = 300_000;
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
    assert_eq!(
        checkpoint_cost_micro_usd(
            &Usage {
                cache_read_tokens: 10,
                ..Usage::default()
            },
            &profile,
        ),
        Some(3)
    );
    profile.input_micro_usd_per_token = i64::MAX;
    assert_eq!(
        checkpoint_cost_micro_usd(
            &Usage {
                input_tokens: i64::MAX,
                ..Usage::default()
            },
            &profile,
        ),
        None
    );
}

proptest! {
    #[test]
    fn control_characters_never_form_valid_session_ids(prefix in ".{0,255}") {
        let candidate = format!("{prefix}\u{0000}");
        prop_assert!(validate_session_id(&candidate).is_err());
    }
}
