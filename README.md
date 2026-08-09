# Cash Burst

Cash Burst is a local loopback proxy for explicitly identified OpenAI and
Anthropic conversations. After one hour without successful session activity,
its daemon makes one useful, validated checkpoint. It never waits to observe a
cache miss, sends throwaway keepalives, or edits the client transcript.

```text
client -> loopback Cash Burst proxy -> OpenAI or Anthropic
             | successful activity
             v
     per-session idle scheduler -> validated checkpoint -> local SQLite metrics
```

## Install and use

When a release is available to your npm configuration, setup is explicit and
idempotent:

```sh
npx -y cash-burst install --client codex
npx -y cash-burst status
npx -y cash-burst doctor --json
npx -y cash-burst stats --since 7d --provider openai
```

The daemon, not the npm package or Codex skill, performs automatic idle
checkpointing for sessions that actually traverse its loopback proxy. The
Codex adapter uses its explicit OpenAI `prompt_cache_key`; generic clients must
send `X-Cash-Burst-Session-Id`. The header is stripped before upstream
forwarding. Missing, blank, conflicting, or invalid identities are rejected.

Supported traffic is `POST /v1/responses`, `POST /v1/chat/completions`, and
`POST /v1/messages`; the initial packages target macOS arm64/x64, Linux arm64
glibc and x64 glibc/musl, and Windows x64 MSVC. The launcher has no install,
postinstall, download, or native-compilation lifecycle script.

## Metrics, privacy, and recovery

`stats --json` emits a versioned report. Provider-returned input/output and
cache token counts are labelled `provider_reported`. Avoided tokens and all
currency values are labelled `estimated`; monetary values are integer
micro-USD, not provider invoices.

The proxy keeps an uncheckpointed request only in memory. Persistent state
contains keyed session hashes, validated checkpoints, and compact metrics; it
does not store raw prompts, full provider responses, authorization headers,
API keys, or raw session IDs. It binds to loopback by default. Sessions that
bypass the proxy are not protected.

Configuration precedence is command flags, `CASH_BURST_` environment variables,
then the application TOML file, then built-in defaults. Use `doctor --json` to
check daemon, migration, key-permission, and client-routing health without
making a provider request. Re-run `install --client codex` to upgrade. Use
`uninstall` to stop and remove the service while keeping metrics, or
`uninstall --purge-data` only when you explicitly intend to delete metrics.

Known limitations: provider cache retention is not guaranteed. A provider may
retain a cheap cached prefix beyond one hour, so compaction can reduce raw
context tokens while increasing API cost. CI verifies the integrated local
executable and package behavior; it does not claim live provider-cache proof.

## Local development and mock quickstart

Install Rust 1.85 and Node 20+, then run:

```sh
cargo test --workspace --all-features --locked
npm --prefix packages/cash-burst test
(cd packages/cash-burst && npm pack --dry-run)
cargo build --release --locked
node scripts/build-npm-packages.mjs --target x86_64-unknown-linux-gnu --binary target/release/cash-burst --out dist
node scripts/build-npm-packages.mjs --verify dist
```

For a local mock-upstream run, start a test server on loopback and point Cash
Burst's OpenAI upstream configuration at it; send a synthetic request with an
explicit session header. Never put production credentials in fixtures or test
commands. The integration tests under `tests/` are the maintained mock
quickstart and exercise buffered and streaming provider fixtures.

See [CONTRIBUTING.md](CONTRIBUTING.md) for build/release checks and
[SECURITY.md](SECURITY.md) for private disclosure. Cash Burst is dual-licensed
under [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE).
