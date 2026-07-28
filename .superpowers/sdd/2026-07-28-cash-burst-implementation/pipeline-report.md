# Proxy/session/checkpoint pipeline report

Implemented the production pipeline in the isolated `alpha/cash-burst` worktree.

- The proxy strips hop-by-hop and private identity headers, bounds requests and headers, forwards buffered bodies unchanged, and uses an incremental byte-preserving SSE tee. Usage is recorded only after a successful terminal stream; an error or dropped stream never schedules activity.
- Session state is serialized per opaque session, with independent sessions concurrent. A new request invalidates/cancels older checkpoint work; successful completion schedules a generation-checked TTL-minus-margin task.
- Idle work retains authorization only in volatile session state, applies an economic gate, issues one native provider checkpoint request, validates schema/size/artifact limits/secrets, and activates only if the original generation remains idle. A validated checkpoint is used only for the later upstream rewrite, never to mutate the client transcript.
- Provider usage normalization accepts normal buffered usage and provider SSE completion envelopes for OpenAI Responses, Chat Completions, and Anthropic Messages.

Verification:

```sh
cargo fmt --check
cargo clippy --all-targets --all-features -- -D warnings
cargo test
cargo test --doc
cargo doc --no-deps
```

All commands passed on 2026-07-28. The available focused integration suites contain three proxy and checkpoint cases; broader upstream/mock-clock concurrency coverage remains an ownership gap in this scaffold and should be expanded before release.
