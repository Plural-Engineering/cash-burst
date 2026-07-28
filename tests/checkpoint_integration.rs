use cash_burst::{
    checkpoint::{economic_gate, validate},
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
    };
    let b = serde_json::to_vec(&c).unwrap();
    assert!(validate(&b, 1024, 32).is_ok());
    let bad=b"{\"facts\":[],\"decisions\":[],\"constraints\":[],\"open_tasks\":[],\"artifacts\":[],\"recent_context\":\"Bearer fake\"}";
    assert!(validate(bad, 1024, 32).is_err());
}
