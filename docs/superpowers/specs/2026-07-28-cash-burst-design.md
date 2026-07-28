# Cash Burst Design

## Purpose

Cash Burst is a provider-agnostic local HTTP proxy that reduces the cost and
latency of resuming long AI conversations after their prompt-cache value has
expired. It supports OpenAI and Anthropic without changing the user's visible
conversation. Instead of sending throwaway keepalive prompts, it uses the final
likely cache hit to create a useful, validated checkpoint and sends that compact
checkpoint to the provider on later turns.

The implementation is a Rust binary distributed through npm as prebuilt native
packages. A user can run it with:

```sh
npx -y cash-burst proxy
```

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

Every tracked request must include:

```http
X-Cash-Burst-Session-Id: session-7f3a9c
```

The header is removed before forwarding upstream. Missing or invalid session
identity returns a clear client error. Cash Burst does not infer identity from
prompt text, API keys, or network addresses because accidental session
collisions could leak context.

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

## State and privacy

The running proxy holds the latest uncheckpointed conversation payload only in
memory. Persistent state uses SQLite and contains:

- opaque session id
- provider and model profile
- timing and generation metadata
- aggregate token/cache counters
- validated checkpoint JSON
- checkpoint provenance and content hash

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
- `store`: SQLite persistence for validated state and telemetry.
- `cli`: configuration, `proxy`, `status`, and `compact-now` commands.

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
installation, where lifecycle scripts are intentionally not run.

## Configuration

Configuration precedence is command-line flags, environment variables, then a
TOML file in the platform application-data directory. The initial configuration
surface includes:

- loopback listen address
- OpenAI and Anthropic upstream base URLs
- SQLite path
- provider/model TTL profiles
- provider/model cacheable-token minimums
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
- npm `pack` inspection proving required files and no lifecycle scripts
- launcher tests for every supported platform selector
- local-tarball `npx` smoke tests against the built Rust binary
- Codex plugin manifest validation

Live provider tests are optional and require explicit credentials. They verify
real cache-read telemetry but are not required for deterministic CI.

## Non-goals

The first release does not:

- send throwaway cache-warming requests
- mutate transcripts owned by Codex, Claude Code, or another client
- infer sessions without the required header
- persist raw prompts or credentials
- publish packages or create registry credentials
- support providers other than OpenAI and Anthropic
- expose the proxy beyond loopback by default

## Source references

- [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)
- [Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
- [Codex plugin packaging](https://developers.openai.com/plugins/build/plugins)
- [npm package executables](https://docs.npmjs.com/cli/configuring-npm/package-json/)
- [napi-rs native package distribution](https://napi.rs/docs/deep-dive/release)
