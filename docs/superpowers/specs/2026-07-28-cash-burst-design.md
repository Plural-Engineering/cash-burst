# Cash Burst Design

## Purpose

Cash Burst is a provider-agnostic local HTTP proxy and per-user background
service that reduces the cost and latency of resuming long AI conversations
after their prompt-cache value has expired. It supports OpenAI and Anthropic
without changing the user's visible conversation. Instead of sending throwaway
keepalive prompts, it uses the final likely cache hit to create a useful,
validated checkpoint and sends that compact checkpoint to the provider on later
turns.

The implementation is a Rust binary distributed through npm as prebuilt native
packages. Installation is a one-time, explicit operation:

```sh
npx -y cash-burst install --client codex
```

`install` copies the ephemeral npx binary into the platform application-data
directory, registers and starts a login service, and configures each explicitly
selected supported client integration. `--client` may be repeated. After that
setup, every session routed through Cash Burst is enrolled on its first request
and checkpointed by the idle scheduler. There is no per-session start or compact
command.

Package installation cannot safely or portably change login services or client
configuration without an explicit one-time opt-in. Cash Burst therefore has no
`postinstall` script and performs no setup merely because npm or a Codex
marketplace downloaded it.

The same npm package contains a Codex plugin manifest and a setup skill, so it
can also be listed in an npm-backed Codex plugin marketplace. Publishing to a
public npm scope is outside this implementation unless registry credentials and
the desired package name are provided.

## Provider facts and policy inputs

Cash Burst treats provider retention as a policy input, not a universal
constant:

- OpenAI GPT-5.6 and later expose a 30-minute minimum cache lifetime. Earlier
  in-memory caching generally remains active for 5 to 10 minutes of inactivity,
  with a maximum of one hour. Supported older models can request extended
  retention up to 24 hours. OpenAI does not document cache-hit TTL refresh as a
  guarantee.
- Anthropic's default TTL is 5 minutes and its optional extended TTL is 1 hour.
  Anthropic explicitly refreshes the TTL when cached content is used.
- Exact-prefix matching is required by both providers. The proxy must preserve
  stable instructions, tools, and other prefix content byte-for-byte when it
  creates a checkpoint request.

Built-in model profiles provide conservative defaults. Configuration can
override the active TTL and safety margin when an organization or upstream
gateway has different behavior. Unknown models require an explicit TTL; Cash
Burst does not guess.

TTL selection follows this order:

1. An explicit Cash Burst model profile.
2. A TTL declared in the provider request, including Anthropic
   `cache_control.ttl`, OpenAI `prompt_cache_options.ttl`, or the legacy OpenAI
   `prompt_cache_retention`.
3. An exact built-in profile for a documented model.

When a request contains multiple Anthropic breakpoints, the checkpoint deadline
uses the shortest TTL that covers any content being compacted.

## Supported traffic

The first release supports these HTTP endpoints:

- OpenAI Responses: `POST /v1/responses`
- OpenAI Chat Completions: `POST /v1/chat/completions`
- Anthropic Messages: `POST /v1/messages`

Both buffered JSON and server-sent event streaming are supported. Cash Burst
parses a copy of response usage events for cache telemetry while forwarding the
provider's status, headers, event ordering, payloads, and stream termination
semantics unchanged.

Every tracked request must carry an explicit session identity. The portable
form is:

```http
X-Cash-Burst-Session-Id: session-7f3a9c
```

The header is removed before forwarding upstream. A named integration may
instead map a provider-native explicit conversation field to the same internal
identity contract. The Codex adapter uses the OpenAI `prompt_cache_key`, which
Codex derives from its thread id. The explicit header takes precedence when
both are present. Missing, ambiguous, or invalid session identity returns a
clear client error. Cash Burst does not infer identity from prompt text, API
keys, or network addresses because accidental session collisions could leak
context.

Supported integrations inject the header or expose a documented native
conversation identifier automatically. Generic HTTP clients must set the header
as part of their one-time proxy integration. No person invokes Cash Burst when
an individual session begins or becomes idle.

OpenAI and Anthropic authentication headers pass through in memory and are
never persisted. The proxy binds to loopback by default. A non-loopback bind
requires an explicit configuration opt-in.

## Request lifecycle

For each session, Cash Burst keeps a generation number, provider/model profile,
last successful activity time, latest canonical conversation payload, observed
token usage, recent-turn boundary, and optional validated checkpoint.

1. A client request acquires the session's single-writer guard and increments
   its generation.
2. Any pending checkpoint for an older generation is cancelled.
3. If no validated checkpoint is active, the request is forwarded with its
   original conversation.
4. If a validated checkpoint is active, Cash Burst rewrites only the upstream
   conversation: stable prefix content is retained, older turns are replaced by
   the checkpoint, and the configured recent tail plus the new user turn are
   appended.
5. The provider response is forwarded to the client. Usage fields update cache
   telemetry only after a successful, complete response.
6. A new idle deadline is scheduled for the current generation.

The original client transcript is never edited or truncated.

## Automatic service lifecycle

`cash-burst install` is idempotent and registers a per-user service without
requiring administrator access:

- macOS uses a LaunchAgent.
- Linux uses a systemd user service.
- Windows uses a per-user Task Scheduler task triggered at logon.

The service starts `cash-burst daemon`, binds only to loopback by default,
starts the idle scheduler, and opens the local metrics database. The native
binary and service definition are copied to stable application-data paths so
the service does not depend on npm's temporary npx cache. Installation starts
the service immediately; login registration handles later restarts. An
unexpected daemon exit is restarted with bounded backoff by the platform
service manager.

An atomic install lock prevents concurrent setup. Re-running `install` upgrades
the staged binary and service definition only after validating both, then
restarts the service. `cash-burst uninstall` stops and removes the service and
installed binary but retains the database unless `--purge-data` is explicitly
passed. `cash-burst daemon` remains available for foreground diagnostics, but
normal operation does not require a terminal or a user command.

Installation also generates a random local key used to hash session
identifiers. The key is stored separately from SQLite with user-only filesystem
permissions and is reused by the daemon and CLI.

Client configuration is changed only by a named adapter selected during
installation. An adapter must be able to configure the local base URL and
inject or expose a stable explicit session identifier; otherwise installation
fails with an exact unsupported-integration error. Existing client
configuration is preserved with an atomic, reversible edit. Cash Burst never
claims to cover sessions that bypass its loopback proxy.

## Idle checkpointing

The idle deadline is:

```text
last_successful_activity + provider_ttl - safety_margin
```

Defaults are provider-specific. The safety margin is 30 seconds for Anthropic
and 2 minutes for OpenAI. Both values are configurable.

When the deadline fires:

1. Cash Burst verifies that the session generation is unchanged and that no
   request is active.
2. It estimates whether checkpointing is economic. The eligible prefix must
   meet the provider's cacheable-token minimum, and estimated resume savings
   must exceed the checkpoint's estimated cached-input and output cost.
3. It sends one checkpoint request using the exact prior prefix and a final
   compaction instruction. This is useful work, not a keepalive.
4. It records whether the checkpoint request received a cache hit using
   OpenAI's `cached_tokens` and `cache_write_tokens`, or Anthropic's
   `cache_read_input_tokens` and `cache_creation_input_tokens`.
5. It validates the checkpoint against the required schema before activating
   it.
6. It releases the full latest request payload from memory after a validated
   checkpoint is safely stored.

There are no periodic keepalive requests. A session receives at most one
checkpoint attempt per unchanged generation.

The economic gate uses:

```text
checkpoint_cost < resume_savings * minimum_expected_resumes
```

`checkpoint_cost` includes cached and uncached checkpoint input, any cache
write, and bounded checkpoint output at the configured provider/model prices.
`resume_savings` is the original expired-cache input cost minus the estimated
compacted input cost for one resume. `minimum_expected_resumes` defaults to one
and is configurable. Missing price data makes the model profile invalid rather
than bypassing the gate.

## Checkpoint format

The provider must return structured JSON containing:

```json
{
  "facts": ["durable factual state"],
  "decisions": ["decisions already made"],
  "constraints": ["requirements and safety boundaries"],
  "open_tasks": ["unfinished work and blockers"],
  "artifacts": [
    {
      "name": "stable artifact label",
      "reference": "non-secret identifier or path",
      "state": "relevant current state"
    }
  ],
  "recent_context": "brief continuity note"
}
```

Every field is required. Arrays may be empty. Unknown fields are rejected.
Checkpoint text has configurable per-field and total size limits. The
checkpoint request instructs the provider not to include secrets, credentials,
hidden reasoning, or unsupported claims.

Before persistence, a deterministic sensitive-value scan rejects common API
keys, bearer tokens, private-key material, and credential assignments. Rejected
checkpoints remain inactive and their content is discarded.

If generation, schema, size, or provider validation fails, Cash Burst does not
activate the checkpoint. When policy says compaction is required, the next
request returns an actionable error rather than silently substituting an
unverified summary or sending a stale rewritten conversation.

## State, metrics, and privacy

The running proxy holds the latest uncheckpointed conversation payload only in
memory. Persistent state uses SQLite in WAL mode and contains:

- keyed hashes of opaque session ids
- provider and model profile
- timing and generation metadata
- validated checkpoint JSON
- checkpoint provenance and content hash
- a compact usage-event ledger
- per-session and per-day metric rollups

Each successful provider response or checkpoint writes one usage event with
integer token counts, timestamps, provider, model, event kind, outcome, and
integer microcurrency amounts. Provider-returned fields such as input tokens,
output tokens, cache-read tokens, and cache-write tokens are marked
`provider_reported`. Values requiring a counterfactual, including tokens that
would have been sent without compaction and monetary savings, are marked
`estimated`. The CLI never presents an estimate as provider-confirmed.

Immediately before each rewrite, the provider adapter counts the original and
rewritten canonical payloads using the exact tokenizer when one is available
and a named conservative estimator otherwise. After the response, Cash Burst
reconciles the rewritten count with provider-reported usage. It computes:

```text
estimated_avoided_input_tokens =
  max(0, estimated_uncompacted_input_tokens - provider_reported_input_tokens)

estimated_gross_request_savings =
  estimated_uncompacted_request_cost
  - priced_compacted_request_cost

estimated_net_savings =
  sum(estimated_gross_request_savings)
  - sum(checkpoint_cost)
```

The event records the counting method and pricing-profile version. Checkpoint
cost is recorded once as its own event and subtracted once in any rollup,
without double-counting it across resumed requests.

The event ledger and affected rollups are updated in one transaction through a
single bounded database-writer task. Integers are used for tokens and monetary
microunits; floating-point currency is not stored. Prepared statements and
indexes cover time, session hash, provider, and model. Detailed events have a
configurable retention period, defaulting to 90 days; daily rollups are retained
until explicitly pruned. Small incremental prune batches prevent maintenance
from blocking proxied requests.

The metrics CLI reads the SQLite database directly and does not require a live
daemon:

```sh
cash-burst stats
cash-burst stats --since 7d --provider openai
cash-burst stats sessions --model gpt-5.6
cash-burst stats --session session-7f3a9c --json
cash-burst status
```

`stats` reports provider-reported input, output, cache-read, and cache-write
tokens separately from estimated avoided input tokens, estimated checkpoint
cost, and estimated net savings. Default output is a compact human-readable
summary; `--json` exposes a versioned schema for automation. A supplied session
id is keyed-hashed before lookup and is never stored verbatim.

Raw prompts, full transcripts, authorization headers, API keys, and provider
responses are not persisted. Logs contain identifiers only after keyed hashing
and never contain prompt bodies or credentials.

After a process restart, sessions with validated checkpoints can resume from
those checkpoints. A session that had only volatile, uncheckpointed context
must establish a new generation from a full client request before it can be
compacted.

## Rust components

The Rust workspace is divided by responsibility:

- `proxy`: HTTP routing, streaming, header policy, and upstream transport.
- `providers`: OpenAI and Anthropic request/usage adapters.
- `sessions`: per-session serialization, generation tracking, and cancellation.
- `policy`: TTL profiles, economic decision, and idle scheduling.
- `checkpoint`: checkpoint prompt construction, schema validation, and rewrite.
- `store`: SQLite persistence, usage ledger, rollups, retention, and migrations.
- `service`: idempotent platform service installation, upgrade, and removal.
- `cli`: `install`, `uninstall`, `daemon`, `status`, and `stats` commands.

Provider adapters expose a shared internal interface. Provider-specific JSON
shapes do not leak into the policy or session modules.

## npm and plugin packaging

The root npm package is named `cash-burst` and contains:

- a Node launcher declared through `package.json#bin`
- `.codex-plugin/plugin.json`
- a setup skill for configuring a client to use the proxy
- platform packages listed as optional dependencies

Each platform package contains exactly one prebuilt Rust binary and declares
its npm `os`, `cpu`, and, where applicable, `libc` constraints. Initial release
targets are:

- macOS arm64 and x64
- Linux x64 and arm64 using glibc
- Linux x64 using musl
- Windows x64 using MSVC

The launcher selects the installed matching package and executes its binary. It
does not download executables, compile Rust, or run a postinstall script. A
missing or unsupported platform fails with an exact supported-target list.

This layout supports both `npx` execution and Codex npm marketplace
installation, where lifecycle scripts are intentionally not run. The explicit
`install` command performs the one-time native binary staging and login-service
registration; subsequent session checkpointing is automatic.

## Configuration

Configuration precedence is command-line flags, environment variables, then a
TOML file in the platform application-data directory. The initial configuration
surface includes:

- loopback listen address
- OpenAI and Anthropic upstream base URLs
- SQLite path
- metrics event-retention period
- provider/model TTL profiles
- provider/model cacheable-token minimums
- provider/model input, output, cache-read, and cache-write prices
- safety margins
- recent turns retained after checkpointing
- checkpoint token and byte limits
- economic checkpoint threshold
- request body and upstream timeout limits

Secrets are accepted only through forwarded request headers or environment
variables and are excluded from the TOML schema.

## Failure behavior

- Invalid configuration prevents startup.
- Unknown models without an explicit profile are rejected before forwarding.
- Upstream authentication, rate-limit, and provider errors retain their status
  and safe response fields.
- An interrupted stream does not update activity or checkpoint state.
- Concurrent requests for one session are serialized; separate sessions remain
  concurrent.
- A new user request cancels a pending checkpoint before its result can become
  active.
- SQLite write failure prevents checkpoint activation.
- A metrics write failure marks the daemon unhealthy and blocks later rewrites
  and checkpoint attempts until persistence recovers; it cannot retract an
  upstream response already delivered.
- Malformed provider output never replaces conversation history.

Cash Burst does not silently switch providers, disable compaction, infer session
identity, or send full stale context when a required checkpoint cannot be
verified.

## Verification

Automated verification includes:

- policy tests with a fake clock for every TTL and cancellation boundary
- economic-decision tests for cached and uncached checkpoint costs
- OpenAI and Anthropic request rewrite and usage parsing fixtures
- schema, size-limit, and stale-generation checkpoint rejection tests
- sensitive-value rejection tests using synthetic credentials
- per-session serialization and cross-session concurrency tests
- buffered and streaming mock-upstream integration tests
- credential/header stripping and no-prompt-logging tests
- SQLite restart and corruption tests
- transactional usage-ledger and rollup consistency tests
- provider-reported versus estimated metric-label tests
- metrics retention, session hashing, filtering, and JSON-schema tests
- idempotent install, upgrade, restart, and uninstall tests for each service
  adapter
- daemon auto-enrollment and restart-recovery integration tests
- npm `pack` inspection proving required files and no lifecycle scripts
- launcher tests for every supported platform selector
- local-tarball `npx` smoke tests against the built Rust binary
- Codex plugin manifest validation

Live provider tests are optional and require explicit credentials. They verify
real cache-read telemetry but are not required for deterministic CI.

## Non-goals

The first release does not:

- send throwaway cache-warming requests
- require a manual command when a session starts or becomes idle
- mutate transcripts owned by Codex, Claude Code, or another client
- infer sessions from prompt content or connection metadata
- persist raw prompts or credentials
- publish packages or create registry credentials
- support providers other than OpenAI and Anthropic
- expose the proxy beyond loopback by default

## Source references

- [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)
- [Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
- [Codex plugin packaging](https://developers.openai.com/plugins/build/plugins)
- [Codex Responses request construction](https://github.com/openai/codex/blob/main/codex-rs/core/src/client.rs)
- [npm package executables](https://docs.npmjs.com/cli/configuring-npm/package-json/)
- [npm npx command](https://docs.npmjs.com/cli/v12/commands/npx/)
- [napi-rs native package distribution](https://napi.rs/docs/deep-dive/release)
- [SQLite write-ahead logging](https://sqlite.org/wal.html)
