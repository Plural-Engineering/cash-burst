use cash_burst::{
    model::ProviderKind,
    provider::{adapter, validate_session_id},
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
        o.inspect_request(&json!({"model":"gpt","input":[]}), &h)
            .unwrap()
            .model,
        "gpt"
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

proptest! {
    #[test]
    fn control_characters_never_form_valid_session_ids(prefix in ".{0,255}") {
        let candidate = format!("{prefix}\u{0000}");
        prop_assert!(validate_session_id(&candidate).is_err());
    }
}
