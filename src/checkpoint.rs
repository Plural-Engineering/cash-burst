use crate::model::Checkpoint;
pub fn economic_gate(
    checkpoint_cost_micro_usd: i64,
    resume_savings_micro_usd: i64,
    resumes: i64,
    prefix_tokens: i64,
    minimum_prefix_tokens: i64,
) -> bool {
    prefix_tokens >= minimum_prefix_tokens
        && checkpoint_cost_micro_usd < resume_savings_micro_usd.saturating_mul(resumes)
}
pub fn secret_free(checkpoint: &Checkpoint) -> bool {
    let text = format!("{:?}", checkpoint).to_ascii_lowercase();
    !["bearer ", "api_key=", "-----begin private key", "sk-"]
        .iter()
        .any(|needle| text.contains(needle))
}
