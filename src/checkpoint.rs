use crate::model::Checkpoint;
pub fn economic_gate(cost: i64, savings: i64, resumes: i64, prefix: i64, minimum: i64) -> bool {
    prefix >= minimum && cost >= 0 && savings >= 0 && cost < savings.saturating_mul(resumes.max(1))
}
pub fn validate(bytes: &[u8], max_bytes: usize, max_item: usize) -> Result<Checkpoint, String> {
    if bytes.len() > max_bytes {
        return Err("checkpoint exceeds size limit".into());
    }
    let c: Checkpoint = serde_json::from_slice(bytes).map_err(|_| "checkpoint schema invalid")?;
    for s in c
        .facts
        .iter()
        .chain(&c.decisions)
        .chain(&c.constraints)
        .chain(&c.open_tasks)
        .chain(std::iter::once(&c.recent_context))
    {
        if s.len() > max_item {
            return Err("checkpoint field exceeds size limit".into());
        }
    }
    for artifact in &c.artifacts {
        if [
            artifact.name.as_str(),
            artifact.reference.as_str(),
            artifact.state.as_str(),
        ]
        .iter()
        .any(|field| field.len() > max_item)
        {
            return Err("checkpoint artifact field exceeds size limit".into());
        }
    }
    if !secret_free(&c) {
        return Err("checkpoint contains sensitive value".into());
    }
    Ok(c)
}
pub fn secret_free(c: &Checkpoint) -> bool {
    let text = serde_json::to_string(c)
        .unwrap_or_default()
        .to_ascii_lowercase();
    let patterns = [
        "bearer ",
        "api_key=",
        "api-key=",
        "-----begin private key",
        "sk-",
        "xoxb-",
    ];
    !patterns.iter().any(|p| text.contains(p))
}
