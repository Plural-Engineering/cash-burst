//! HTTP transport policy. The daemon only accepts the three documented POST paths.
use crate::provider::kind_for_path;
pub fn accepted_request(
    method: &str,
    path: &str,
    bytes: usize,
    limit: usize,
) -> Result<(), String> {
    if method != "POST" || kind_for_path(path).is_none() {
        return Err("unsupported endpoint".into());
    }
    if bytes > limit {
        return Err("request body exceeds configured limit".into());
    }
    Ok(())
}
pub fn forward_headers(headers: &[(String, String)]) -> Vec<(String, String)> {
    headers
        .iter()
        .filter(|(k, _)| {
            let k = k.to_ascii_lowercase();
            !matches!(
                k.as_str(),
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
        })
        .cloned()
        .collect()
}
