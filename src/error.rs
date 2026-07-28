#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExitCode {
    Usage = 2,
    Config = 3,
    DaemonUnavailable = 4,
    Persistence = 5,
    Upstream = 6,
    Integration = 7,
}
impl ExitCode {
    pub const fn code(self) -> i32 {
        self as i32
    }
}
pub fn redact(message: &str) -> String {
    let lower = message.to_ascii_lowercase();
    if lower.contains("authorization")
        || lower.contains("bearer ")
        || lower.contains("api_key")
        || lower.contains("cookie")
    {
        "sensitive diagnostic redacted".into()
    } else {
        message.into()
    }
}
