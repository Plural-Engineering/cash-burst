use cash_burst::{
    checkpoint::{economic_decision, economic_gate, validate},
    model::{Artifact, Checkpoint},
};
#[test]
fn gate_and_schema_are_strict() {
    assert!(economic_gate(2, 3, 1, 10, 10));
    assert!(!economic_gate(3, 3, 1, 10, 10));
    let c = Checkpoint {
        facts: vec!["ok".into()],
        decisions: vec![],
        constraints: vec![],
        open_tasks: vec![],
        artifacts: vec![Artifact {
            name: "a".into(),
            reference: "r".into(),
            state: "s".into(),
        }],
        recent_context: "x".into(),
        provider_native_output: Vec::new(),
    };
    let b = serde_json::to_vec(&c).unwrap();
    assert!(validate(&b, 1024, 32).is_ok());
    let bad=b"{\"facts\":[],\"decisions\":[],\"constraints\":[],\"open_tasks\":[],\"artifacts\":[],\"recent_context\":\"Bearer fake\"}";
    assert!(validate(bad, 1024, 32).is_err());
}
#[test]
fn economics_breakdown_is_deterministic_and_fails_closed_on_overflow() {
    let mut profile = cash_burst::provider::model_profile(
        cash_burst::model::ProviderKind::OpenAiResponses,
        "gpt-5.6-terra",
        None,
    )
    .unwrap();
    profile.expected_output_tokens = 1;
    profile.expected_resume_cache_reads = 2;
    profile.required_savings_micro_usd = 1;
    profile.safety_margin_micro_usd = 1;
    let decision = economic_decision(10_000, &profile).unwrap();
    assert!(decision.estimated);
    assert_eq!(
        decision.total_savings_micro_usd,
        decision.per_resume_savings_micro_usd * 2
    );
    assert!(decision.accepted);
    profile.expected_resume_cache_reads = i64::MAX;
    assert!(economic_decision(i64::MAX, &profile).is_none());
}
