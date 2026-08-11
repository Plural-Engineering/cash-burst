# Cash Burst technical details

This document describes the current implementation. Provider references were
checked on 2026-08-10.

## Architecture

Cash Burst is a local loopback reverse proxy plus a background daemon. A client
request enters the proxy, is inspected in memory, and is forwarded to the
selected provider. A successful request records the session's transcript
lineage and arms an idle checkpoint. The daemon makes at most one useful,
validated checkpoint for that idle generation; the checkpoint is then used to
rewrite a later request without editing the client's transcript. Cash Burst does
not send throwaway keepalives.

The proxy exposes `GET /health`, `GET /v1/models`, and these provider routes:

- `POST /v1/responses` (OpenAI Responses, including the ChatGPT OAuth Codex
  Responses route)
- `POST /v1/chat/completions` (OpenAI Chat Completions API route)
- `POST /v1/messages` (Anthropic Messages)

OpenAI Responses checkpoints use the provider's compact endpoint when the
authenticated route supports it. Other providers use their checkpoint request
shape through the corresponding provider route. Unsupported conversation shapes,
ambiguous authentication, failed persistence, and sensitive state fail closed.

## Supported packages and service

The package targets are macOS arm64 and x64, Linux arm64 glibc and x64
glibc or musl, and Windows x64 MSVC. Installation registers a per-user local
service using the platform's native service mechanism; the daemon listens on
loopback by default (`127.0.0.1:8787`).

## Identity, routing, and headers

Every session must have an explicit identity. Codex supplies its native
`prompt_cache_key`; generic clients send `X-Cash-Burst-Session-Id`. Missing,
blank, malformed, or conflicting identities are rejected. Cash Burst strips the
private session header before forwarding. On the official OpenAI Responses API
route, GPT-5.6 requests can receive a stable keyed `prompt_cache_key` and cache
breakpoint metadata. The ChatGPT OAuth Responses-lite route is separate and
keeps its caller-supplied native key; API-only cache controls are not injected.

OpenAI route selection uses explicit protocol metadata: a request with
`chatgpt-account-id` and bearer authorization uses the ChatGPT Codex upstream;
API-key requests use the configured OpenAI upstream. Missing or contradictory
metadata is rejected rather than inferred. `chatgpt-account-id` is routing
metadata, not a credential value.

## Local storage and privacy

The state directory is configurable with `CASH_BURST_STATE_DIR`. By default it
is `~/Library/Application Support/cash-burst` on macOS,
`%LOCALAPPDATA%\\CashBurst` on Windows, and `$XDG_STATE_HOME/cash-burst` (or
`~/.local/state/cash-burst`) on Linux. It contains the SQLite metrics database,
an installation key, validated checkpoints, and install receipts.

Session IDs are converted to keyed BLAKE3 hashes before persistence and before
stats output. Cash Burst does not persist raw prompts, full provider responses,
API keys, authorization headers, or raw session IDs. A checkpoint is a bounded,
validated summary (or validated provider-native compaction state), not a raw
transcript. Requests and provider responses remain in memory only as needed to
forward or validate them.

## Metrics boundary

`stats` is a local ledger. Provider-returned input/output/cache counters are
labelled `provider_reported`; avoided tokens, checkpoint cost, gross savings,
net savings, and currency values are labelled `estimated`. A derived cache-read
ratio is still local derivation, not provider billing. Session listings expose
only keyed hashes. Provider usage counters are accounting evidence and do not
control adaptive scheduling or prove that a future resume will be a cache hit.

## Cache semantics and provider references

Cache eligibility is provider-controlled and exact-prefix based. It can be
invalidated by changed content, model settings, breakpoints, or inactivity. A
provider may retain an eligible prefix longer than its minimum lifetime, so no
Cash Burst schedule is a guarantee about the provider's actual eviction time.

- [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching): GPT-5.6+ `prompt_cache_options.ttl` defaults to and currently only supports `30m` as a minimum eligibility lifetime; OpenAI may retain the prefix longer. Earlier in-memory caches generally remain active for 5–10 minutes of inactivity, up to one hour.
- [Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching): the default ephemeral lifetime is 5 minutes and is refreshed on use; an optional 1-hour TTL is available at additional cost.

These provider statements describe eligibility windows, not a guarantee that a
particular Cash Burst checkpoint or later request will read the cache.

## Checkpoint timing and economic gate

The default `adaptive` policy schedules after one hour of session inactivity.
`src/proxy.rs` defines `ADAPTIVE_IDLE_COMPACTION_SECS = 3600`, and
`checkpoint_delay` returns that fixed duration for adaptive mode. This is a
local idle boundary; it must not be read as proof that adaptive compaction
always runs before actual provider expiry.

Non-adaptive policies derive the delay from the request's provider TTL minus a
provider-specific safety margin (`120` seconds for OpenAI and `30` seconds for
Anthropic by default). `none` disables background provider work. `keep_warm`
only runs for an adapter-approved safe request. `always` still uses the
configured economic hurdle when one is present.

For checkpoint mode, the economic decision is conservative: it requires a
configured pricing profile, enough cacheable prefix, positive projected savings,
and positive raw-token savings after checkpoint cost. Unknown pricing, mixed
unsupported cache counters, sensitive state, unsupported request shapes, or an
unhealthy durable store reject the background operation. Adaptive mode admits
one attempt at its temporal boundary; provider cache counters are recorded after
the operation and are not a live veto.

## Install, uninstall, and doctor

`npx -y cash-burst install --client codex` installs the local service and edits
only the owned Codex provider fields, recording a receipt so unrelated user
configuration is preserved. Installation is transactional and can recover an
interrupted workflow. `status` reports installation, loopback health, and the
active compaction policy.

`npx -y cash-burst uninstall` removes the service and restores the receipt-owned
Codex fields while retaining local metrics. Add `--purge-data` to remove the
metrics database, its SQLite sidecars, and the installation key as part of the
uninstall. User edits that conflict with receipt-owned fields are not overwritten.

`npx -y cash-burst doctor --json` checks the installation receipt, key, database
migrations, Codex config, and loopback health without making a provider request.
Passing doctor is a local readiness result, not evidence of provider cache hits
or savings.

## Proof boundary

Repository tests and package checks prove local proxy behavior, privacy guards,
checkpoint validation, installation recovery, and package assembly. They do not
prove that a live provider retained a prefix, that a specific request read it,
or that a user saved money. A live savings claim requires a successful
checkpoint, a real post-idle continuation with provider-reported cache usage,
and an economic comparison that includes checkpoint cost; those results remain
unproven/inconclusive here.
