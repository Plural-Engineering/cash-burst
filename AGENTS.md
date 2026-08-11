# Cash Burst contributor guide

Cash Burst is a Rust loopback proxy and background service that compacts idle
OpenAI and Anthropic sessions while their prompt cache may still be useful. It
is distributed through npm as prebuilt native packages.

## Start here

- `README.md` explains the product, installation, and measured economics.
- `docs/technical-details.md` describes architecture, routing, storage, cache
  semantics, and proof boundaries.
- `src/proxy.rs` handles forwarding; `src/provider/` contains provider adapters.
- `src/checkpoint.rs`, `src/scheduler.rs`, and `src/sessions.rs` own the idle
  checkpoint lifecycle.
- `src/store/` owns durable local state and metrics.
- `src/service/` and `src/integrations/` install the daemon and configure clients.
- `packages/cash-burst/` is the npm launcher; `packages/platform/` contains the
  platform package metadata.
- `examples/cache_savings.py` recalculates the README table from
  `examples/long-context-measurements.json` using only the Python standard
  library.

## Development rules

- Use Rust 1.85+ and Node.js 20+.
- Keep the proxy content-blind: never persist or log prompts, provider response
  bodies, credentials, authorization headers, or raw session identifiers.
- Preserve explicit session identity, loopback defaults, generation-safe
  activation, and fail-closed handling for ambiguous or unsupported traffic.
- Do not add fake keepalive turns. A background request must create a useful,
  validated checkpoint.
- Label provider usage counters as reported facts and calculated savings as
  estimates.
- Keep changes small and update the nearest existing test after implementation.
- Do not make live provider calls, publish packages, or modify a user's live
  client configuration from tests.

## Verification

Run the smallest relevant check while developing. Before a release-oriented
change, run:

```sh
cargo fmt --check
cargo clippy --workspace --all-targets --all-features -- -D warnings
cargo test --workspace --all-features --locked
cargo test --doc --locked
npm --prefix packages/cash-burst test
(cd packages/cash-burst && npm pack --dry-run)
```

Package assembly and release commands are documented in `CONTRIBUTING.md`.

## Documentation and repository shape

- Keep public documentation as ordinary Markdown in the repository root or
  `docs/`; do not commit agent workflow plans, generated implementation reports,
  or tool-specific documentation directories.
- Explain the user journey with and without Cash Burst before aggregate metrics.
  The baseline compacts after cache expiry; both paths produce a smaller context,
  and only compaction timing and cache pricing differ.
- Keep README economics in simple dollar figures. Define every growth checkpoint
  where it first appears and show the result at every checkpoint.
- Separate measured provider facts from calculated scenarios. Anthropic
  extrapolations must name the source token geometry and state that no Anthropic
  provider run occurred.
- Keep one reusable standard-library benchmark example and its compact source
  fixture; do not retain campaign runners or generated result archives.
- Cash Burst is MIT-licensed. Keep Cargo, npm, platform-package, and packaged
  license metadata consistent.
