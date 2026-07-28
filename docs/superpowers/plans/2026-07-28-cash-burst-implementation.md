# Cash Burst Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development to implement this plan task-by-task.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship a production-quality Rust daemon and npx-installable Codex
plugin that automatically checkpoints every explicitly identified proxied
OpenAI or Anthropic conversation before its useful prompt-cache window closes,
then exposes privacy-preserving savings metrics through a local CLI.

**Architecture:** One Rust binary owns the loopback reverse proxy, provider
adapters, generation-safe idle scheduler, validated checkpoint rewriting,
SQLite state, service installation, client integration, and CLI. A zero-script
npm launcher selects a prebuilt platform package and invokes the binary. The
first supported host adapter is Codex, whose explicit `prompt_cache_key` is used
as the session identity; generic clients use
`X-Cash-Burst-Session-Id`.

**Tech Stack:** Rust 2024 with MSRV 1.85, Tokio, Axum, Reqwest with rustls,
Serde, Clap, Rusqlite with bundled SQLite, Blake3 keyed hashing, Node.js 20+,
npm optional platform packages, Codex plugin manifest and skill, GitHub
Actions.

## Global Constraints

- Implement first, then add or update tests; do not use test-first/TDD.
- The proxy binds to loopback unless a user explicitly configures otherwise.
- Never persist raw prompts, full provider responses, authorization headers,
  API keys, or un-hashed session identifiers.
- Never log request or response bodies. Redact authorization, cookie, and API
  key headers before any diagnostic representation.
- Use the explicit session header when present. The Codex adapter may otherwise
  use OpenAI `prompt_cache_key`; never infer identity from prompt text, an API
  key, a source address, or a connection.
- Preserve status, safe headers, byte order, SSE event order, and stream
  termination semantics while proxying.
- Never activate a checkpoint unless its generation is current, its request
  completed successfully, its JSON schema and size limits pass, and its
  persistence transaction commits.
- Never send periodic throwaway keepalive messages. At most one useful
  checkpoint attempt is made per unchanged generation.
- Provider-returned token fields are labeled `provider_reported`.
  Counterfactual avoided tokens and all cost savings are labeled `estimated`.
- Store token counts and monetary micro-USD as integers, never floating point.
- npm installation has no `preinstall`, `install`, `postinstall`, download, or
  native-compilation lifecycle script. `npx cash-burst install` is the explicit
  one-time setup operation.
- Initial release targets macOS arm64/x64, Linux arm64/x64 glibc, Linux x64
  musl, and Windows x64 MSVC.
- No package publication, remote push, registry credential creation, or
  modification of the user's live Codex configuration during automated tests.
- All public behavior must be documented with copy-pasteable commands and
  actionable errors. No placeholder copy or undocumented fallback behavior.

---

## File Map

### Rust runtime

- `Cargo.toml`: package metadata, Rust/MSRV policy, features, and dependencies.
- `src/main.rs`: process entry point and exit-code mapping.
- `src/lib.rs`: public modules and test-support exports.
- `src/cli.rs`: Clap command model and human/JSON rendering.
- `src/config.rs`: default paths, TOML/env/flag precedence, profiles, and
  validation.
- `src/error.rs`: typed public errors and safe diagnostic formatting.
- `src/model.rs`: provider/session/checkpoint/usage/metric domain types.
- `src/provider/mod.rs`: provider trait and request classification.
- `src/provider/openai.rs`: Responses and Chat Completions adapters.
- `src/provider/anthropic.rs`: Messages adapter.
- `src/proxy.rs`: loopback server, upstream forwarding, streaming tee, limits,
  and graceful shutdown.
- `src/sessions.rs`: per-session single-writer state and generation lifecycle.
- `src/scheduler.rs`: cancellable idle deadlines with injectable clock.
- `src/checkpoint.rs`: economic gate, checkpoint request creation, validation,
  secret scan, and conversation rewrite.
- `src/store/mod.rs`: SQLite connection, migrations, and transaction boundary.
- `src/store/metrics.rs`: event ledger, rollups, filters, retention, and stats.
- `src/service/mod.rs`: platform-neutral install plan and command executor.
- `src/service/macos.rs`: LaunchAgent rendering and launchctl commands.
- `src/service/linux.rs`: systemd user unit rendering and systemctl commands.
- `src/service/windows.rs`: Task Scheduler XML/commands.
- `src/integrations/mod.rs`: named integration interface and reversible edits.
- `src/integrations/codex.rs`: Codex config discovery, backup, atomic edit,
  explicit identity contract, and uninstall restore.

### Verification

- `tests/proxy_integration.rs`: buffered and SSE mock-upstream end-to-end tests.
- `tests/checkpoint_integration.rs`: fake-clock idle checkpoint and resume tests.
- `tests/store_integration.rs`: migrations, concurrency, rollups, and recovery.
- `tests/service_integration.rs`: service plan and reversible install tests.
- `tests/cli_integration.rs`: binary help, JSON contract, errors, and redaction.
- `tests/fixtures/`: synthetic provider payloads and synthetic credentials only.

### npm, plugin, and open-source DX

- `packages/cash-burst/package.json`: public launcher package.
- `packages/cash-burst/bin/cash-burst.js`: platform selection and process
  handoff.
- `packages/cash-burst/test/launcher.test.mjs`: launcher and package-contract
  tests.
- `packages/platform/*/package.json`: `os`/`cpu`/`libc` constrained native
  packages.
- `packages/platform/*/README.md`: generated short platform-package notice.
- `.codex-plugin/plugin.json`: Codex plugin metadata with skills and no
  install-time hook.
- `skills/cash-burst-setup/SKILL.md`: one-time setup/status/stats routing only;
  it must not claim to run compaction itself.
- `scripts/build-npm-packages.mjs`: deterministic binary staging and tarball
  creation from an already-built release matrix.
- `.github/workflows/ci.yml`: Rust, npm, package, security, and cross-platform
  checks.
- `.github/workflows/release.yml`: tagged release matrix, checksums, npm
  provenance, and explicit publish gate.
- `deny.toml`: dependency source, advisory, duplicate, and license policy.
- `README.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`,
  `CODE_OF_CONDUCT.md`, `LICENSE-MIT`, `LICENSE-APACHE`: complete public
  project and contributor experience.

---

### Task 1: Core proxy and provider contract

**Outcome:** A safe loopback proxy forwards all three supported endpoints,
extracts explicit session identity, preserves buffered and streaming behavior,
and normalizes provider usage without storing conversation content.

**Files:**

- Create the Rust runtime files listed above through `src/provider/*` and
  `src/proxy.rs`.
- Create `tests/proxy_integration.rs` and provider fixtures.

**Interfaces:**

- `ProviderKind::{OpenAiResponses, OpenAiChat, AnthropicMessages}` identifies
  the adapter from the exact request path.
- `ProviderAdapter::inspect_request(&Value, &HeaderMap) ->
  Result<RequestFacts>` returns provider, model, explicit session id, stream
  mode, canonical conversation, TTL hint, and cacheable prefix information.
- `ProviderAdapter::usage_from_json(&Value) -> Option<Usage>` normalizes
  input, output, cache-read, and cache-write tokens.
- `ProviderAdapter::checkpoint_request(&RequestFacts, &CheckpointPolicy) ->
  Result<Value>` and `rewrite_request(&RequestFacts, &Checkpoint) ->
  Result<Value>` are implemented in Task 2 without leaking provider JSON into
  the scheduler.
- `ProxyState` owns immutable config, the upstream client, session registry,
  store handle, and shutdown token.

- [ ] **Step 1: Implement the runtime skeleton and safe configuration**

  Create a binary and library package named `cash-burst` at version `0.1.0`,
  edition `2024`, `rust-version = "1.85"`, with `#![forbid(unsafe_code)]`.
  Implement configuration precedence as CLI flags, environment variables
  prefixed `CASH_BURST_`, then TOML, then defaults. Validate loopback binding,
  absolute state paths, positive request limits, TTL greater than safety margin,
  unique model profiles, and HTTPS upstream URLs except explicit test fixtures.

- [ ] **Step 2: Implement request classification and explicit identity**

  Accept only `POST /v1/responses`, `POST /v1/chat/completions`, and
  `POST /v1/messages`. Use a valid `X-Cash-Burst-Session-Id` first; for OpenAI
  accept `prompt_cache_key` only when the selected integration authorizes that
  field. Reject missing, conflicting, blank, oversized, or control-character
  identities with HTTP 400. Strip the private header and all hop-by-hop headers
  before forwarding.

- [ ] **Step 3: Implement provider adapters**

  Parse model, stream mode, cache TTL declarations, stable prefix, recent turn
  boundaries, and normalized usage for:

  - Responses `usage.input_tokens`,
    `usage.input_tokens_details.cached_tokens`, `usage.cache_write_tokens`, and
    `usage.output_tokens`.
  - Chat Completions `usage.prompt_tokens`,
    `usage.prompt_tokens_details.cached_tokens`, optional cache-write fields,
    and `usage.completion_tokens`.
  - Anthropic `usage.input_tokens`, `usage.output_tokens`,
    `usage.cache_read_input_tokens`, and
    `usage.cache_creation_input_tokens`.

  Unknown or type-invalid usage fields must be ignored as unavailable rather
  than coerced.

- [ ] **Step 4: Implement buffered and streaming forwarding**

  Enforce configured body and header limits before allocation. Forward
  authentication in memory, preserve safe response headers and status, and use
  a bounded SSE tee that parses complete `data:` events for usage while yielding
  original bytes immediately. An incomplete stream records no successful
  activity. Support graceful shutdown without accepting new work while existing
  requests drain to the configured deadline.

- [ ] **Step 5: Add post-implementation tests**

  Add synthetic mock-upstream tests covering all paths, large-body rejection,
  header stripping, auth pass-through without diagnostic exposure, conflicting
  identities, buffered usage, fragmented SSE frames, non-UTF8 byte forwarding,
  disconnects, upstream errors, and cross-session concurrency. Add property
  tests for session-id validation and hop-by-hop header filtering.

- [ ] **Step 6: Verify Task 1**

  Run:

  ```sh
  cargo fmt --check
  cargo clippy --all-targets --all-features -- -D warnings
  cargo test --test proxy_integration
  cargo test --lib provider
  ```

  Expected: all commands exit 0, no request/response body appears in captured
  logs, and streaming fixture bytes match exactly.

### Task 2: Idle checkpointing, SQLite metrics, and stats

**Outcome:** Every successful session automatically schedules one
generation-safe economic checkpoint, later requests use only validated state,
and efficient local metrics honestly distinguish provider facts from estimates.

**Files:**

- Create `src/sessions.rs`, `src/scheduler.rs`, `src/checkpoint.rs`,
  `src/store/mod.rs`, `src/store/metrics.rs`.
- Create `tests/checkpoint_integration.rs` and
  `tests/store_integration.rs`.

**Interfaces:**

- `SessionRegistry::begin(SessionId, RequestFacts) -> Result<GenerationGuard>`
  serializes a session while allowing different sessions to run concurrently.
- `Scheduler::schedule(SessionKey, Generation, Instant)` replaces the prior
  deadline and invokes a checkpoint callback only if generation and idle state
  still match.
- `Checkpoint` is a `#[serde(deny_unknown_fields)]` structure with required
  `facts`, `decisions`, `constraints`, `open_tasks`, `artifacts`, and
  `recent_context`.
- `Store::activate_checkpoint(CheckpointActivation, MetricEvent)` commits state
  and metrics atomically.
- `Store::record_usage(MetricEvent)` updates the event ledger plus session and
  daily rollups in one transaction.
- `Store::stats(StatsFilter) -> StatsReport` is used by the CLI without a
  running daemon.

- [ ] **Step 1: Implement generation-safe session and idle scheduling**

  On each complete successful response, increment the generation, cancel the
  older deadline, hold the latest canonical request and required auth only in
  memory, then schedule:

  ```text
  last_successful_activity + effective_ttl - safety_margin
  ```

  Use 30 seconds for Anthropic and 120 seconds for OpenAI unless configured.
  Refuse unknown model profiles. A new request or shutdown cancels an in-flight
  checkpoint before activation.

- [ ] **Step 2: Implement the economic gate and checkpoint lifecycle**

  Require a cacheable prefix of at least the model profile minimum and:

  ```text
  checkpoint_cost < resume_savings * minimum_expected_resumes
  ```

  Use integer micro-USD pricing. Send one provider-native structured checkpoint
  request using the exact cached prefix. Validate the JSON structure, array and
  string length limits, total serialized size, current generation, and a
  deterministic scan for synthetic bearer/API/private-key patterns. Discard
  rejected content. Activate only after the SQLite transaction commits, then
  release the full volatile request.

- [ ] **Step 3: Implement provider-native rewrites**

  Preserve stable instructions, tools, and prefix bytes. Replace only older
  conversational turns with a clearly delimited checkpoint, preserve the
  configured recent tail, and append the new user turn. Keep the original
  client transcript untouched. Cover Responses, Chat Completions, and
  Anthropic Messages separately; reject unsupported shapes rather than
  forwarding an unsafe approximation.

- [ ] **Step 4: Implement SQLite persistence and efficient metrics**

  Open SQLite with WAL, foreign keys, busy timeout, and migrations. Persist only
  keyed Blake3 session hashes, profile/generation/timing metadata, validated
  checkpoints, provenance/content hashes, compact metric events, and rollups.
  Generate a 32-byte key at explicit install time and keep it in a separate
  user-only file. Use a single bounded writer task and one transaction per
  event-plus-rollup update.

  Record provider-reported input/output/cache-read/cache-write counts
  separately from estimated original/forwarded/avoided tokens, checkpoint cost,
  gross savings, and net savings. Record tokenizer/estimator name and pricing
  profile version. Default event retention is 90 days; prune in bounded batches
  while retaining daily rollups.

- [ ] **Step 5: Implement stats and status data contracts**

  Add a versioned JSON report with totals, provider/model breakdowns,
  checkpoint outcomes, cache-hit ratio, provider-reported token categories,
  estimated avoided tokens, checkpoint cost, gross savings, and net savings.
  Filters support `--since`, `--provider`, `--model`, and `--session`.
  `stats sessions` returns hashed display identifiers and never raw ids.

- [ ] **Step 6: Add post-implementation tests**

  Use a paused Tokio clock and synthetic provider fixtures to prove boundary
  timing, one attempt per generation, cancellation races, concurrent sessions,
  schema rejection, stale result rejection, secret rejection, rewrite shape,
  restart behavior, WAL readers during writes, migration idempotency, rollback
  on partial failures, exact integer rollups, no checkpoint-cost double count,
  retention batching, keyed-id lookup, and stable JSON schema.

- [ ] **Step 7: Verify Task 2**

  Run:

  ```sh
  cargo test --test checkpoint_integration
  cargo test --test store_integration
  cargo test --lib sessions
  cargo test --lib scheduler
  cargo test --lib checkpoint
  ```

  Expected: all commands exit 0, fake-clock tests contain no wall sleeps, and a
  database inspection finds no raw synthetic prompt, credential, or session id.

### Task 3: Automatic service lifecycle, Codex adapter, and CLI

**Outcome:** One explicit installation creates a restartable per-user daemon
and reversible Codex integration; thereafter all routed sessions are automatic,
and status/stats/doctor work without hidden setup.

**Files:**

- Create `src/service/*`, `src/integrations/*`, `src/cli.rs`, and
  `tests/service_integration.rs`, `tests/cli_integration.rs`.

**Interfaces:**

- `ServiceManager::plan_install(&InstallContext) -> Result<ServicePlan>` renders
  deterministic files and commands before mutation.
- `CommandExecutor` abstracts launchctl/systemctl/schtasks for tests.
- `Integration::plan(&IntegrationContext) -> Result<IntegrationPlan>` produces
  atomic edits, backup metadata, health probes, and uninstall restoration.
- CLI commands are `install`, `uninstall`, `daemon`, `status`, `stats`, and
  `doctor`; `compact-now` does not exist.

- [ ] **Step 1: Implement safe stable installation**

  `install --client codex` acquires an install lock, validates the packaged
  binary, stages it and config to a temporary sibling, renders the platform
  service, validates the complete plan, commits atomic renames, starts the
  service, and health-checks it. On failure, restore the prior service and
  integration files. Re-running upgrades idempotently.

- [ ] **Step 2: Implement all platform service adapters**

  Render a macOS LaunchAgent with `RunAtLoad`, restart-on-failure, explicit
  stdout/stderr files, and no secrets; a systemd user service with restart
  backoff and hardening compatible with user data; and a per-user Windows Task
  Scheduler definition with logon start and bounded failure restart. Unit-test
  renderers on every host. Execute only the current host adapter.

- [ ] **Step 3: Implement the Codex integration**

  Discover Codex home from `CODEX_HOME` or the platform default. Parse TOML,
  preserve comments/order using a document editor, refuse invalid existing
  config, create a permission-restricted backup, and atomically configure a
  Cash Burst model provider/base URL while preserving the previous provider.
  Authorize `prompt_cache_key` as the explicit session identity for this
  adapter. `uninstall` restores only fields owned by the matching install
  receipt and refuses to overwrite subsequent user edits.

- [ ] **Step 4: Implement CLI and diagnostics**

  Human output is concise and color obeys `NO_COLOR`; machine output uses
  `--json` and writes no prose to stdout. Stable exit codes distinguish usage,
  configuration, daemon unavailable, persistence, upstream, and integration
  failures. `doctor` checks binary/service version agreement, loopback health,
  database migrations, key permissions, client routing, profile completeness,
  and recent persistence errors without making a provider request.

- [ ] **Step 5: Add post-implementation tests**

  Test install/upgrade/uninstall plans in temporary roots with a fake executor,
  hostile paths and XML/TOML characters, concurrent installs, rollback at every
  mutation boundary, user-edited config refusal, purging only with
  `--purge-data`, JSON stdout/stderr separation, exit codes, redaction, help,
  and shell completion generation.

- [ ] **Step 6: Verify Task 3**

  Run:

  ```sh
  cargo test --test service_integration
  cargo test --test cli_integration
  cargo run -- --help
  cargo run -- install --help
  cargo run -- stats --help
  cargo run -- doctor --json
  ```

  Expected: tests exit 0; the final doctor invocation may report a documented
  non-installed state but must emit valid versioned JSON and the matching exit
  code without touching live user configuration.

### Task 4: npx distribution and Codex plugin

**Outcome:** A zero-lifecycle-script npm package selects a prebuilt Rust binary,
works through npx, contains a valid Codex plugin, and produces deterministic
platform tarballs.

**Files:**

- Create every file listed under “npm, plugin, and open-source DX” that belongs
  to `packages/`, `.codex-plugin/`, `skills/`, and
  `scripts/build-npm-packages.mjs`.

**Interfaces:**

- Root package binary name: `cash-burst`.
- Platform packages:
  `cash-burst-darwin-arm64`, `cash-burst-darwin-x64`,
  `cash-burst-linux-arm64-gnu`, `cash-burst-linux-x64-gnu`,
  `cash-burst-linux-x64-musl`, and `cash-burst-win32-x64-msvc`.
- The launcher resolves exactly one optional package, verifies the binary is a
  regular file inside that package, then uses `spawnSync`/signal-safe handoff
  with inherited stdio and the child exit status.

- [ ] **Step 1: Implement package metadata and platform launcher**

  Require Node 20+, declare the six exact optional dependencies at the same
  version, include only the launcher/plugin/skill/license/readme files, and
  declare no lifecycle scripts. Detect glibc versus musl without downloading or
  compiling anything. Unsupported or missing packages print the detected target,
  supported target list, and reinstall command, then exit nonzero.

- [ ] **Step 2: Implement deterministic platform package assembly**

  Accept an explicit mapping from target triple to already-built binary,
  validate executable format/name, copy into the matching package, normalize
  file modes and mtimes, create npm tarballs, and emit SHA-256 checksums plus a
  JSON manifest. Refuse dirty/missing/mismatched inputs.

- [ ] **Step 3: Create the Codex plugin and setup skill**

  Provide a valid `.codex-plugin/plugin.json` with version `0.1.0`, display
  metadata, `skills: "./skills/"`, and `hooks: {}` so Codex does not
  auto-discover an unrelated hook. The setup skill routes explicit requests to
  `npx cash-burst install --client codex`, `status`, `stats`, `doctor`, and
  uninstall. It must state that the daemon—not the skill—performs automatic
  idle checkpointing.

- [ ] **Step 4: Add post-implementation package tests**

  Use Node's built-in test runner to cover every OS/CPU/libc mapping, missing
  optional dependencies, child exit and signal behavior, paths with spaces,
  package file allowlists, identical versions, absent lifecycle scripts, plugin
  JSON fields, skill frontmatter, and deterministic manifest/checksum output.

- [ ] **Step 5: Verify Task 4**

  Run:

  ```sh
  npm --prefix packages/cash-burst test
  npm --prefix packages/cash-burst pack --dry-run
  node scripts/build-npm-packages.mjs --help
  npm audit --omit=dev --prefix packages/cash-burst
  ```

  Build the current host release binary, stage the matching platform package,
  pack the root tarball, and run:

  ```sh
  npx --yes ./cash-burst-0.1.0.tgz -- --version
  npx --yes ./cash-burst-0.1.0.tgz -- doctor --json
  ```

  Expected: all commands exit as documented, npx executes the Rust binary, and
  tarball inspection shows no source tree, credentials, lifecycle scripts, or
  undeclared files.

### Task 5: Open-source hardening, CI, and release-grade verification

**Outcome:** A new contributor can understand, build, verify, package, and
responsibly report issues; automated checks exercise security, compatibility,
coverage, packaging, and the end-to-end idle checkpoint flow.

**Files:**

- Create the remaining `.github/`, policy, license, and public documentation
  files from the file map.
- Modify runtime/package files only to address failures found by the complete
  verification matrix.

- [ ] **Step 1: Write complete public-facing documentation**

  Document the cache-policy rationale, one-time installation, automatic
  per-session behavior, supported providers/endpoints/clients, explicit identity
  requirement, configuration precedence, privacy boundary, confirmed versus
  estimated metrics, stats examples, doctor, upgrade/uninstall/recovery,
  platform support, known limitations, contributor setup, release process, and
  responsible disclosure. Include a concise architecture diagram and
  copy-pasteable local mock-upstream quickstart. Do not claim public package
  availability before publication.

- [ ] **Step 2: Add CI and supply-chain policy**

  CI runs formatting, clippy with warnings denied, tests on macOS/Linux/Windows,
  MSRV verification, docs, Rust package checks, dependency license/advisory
  checks, npm tests/audit/pack inspection, plugin validation, and a current-host
  npx tarball smoke test. Release runs only on signed/version tags or explicit
  dispatch, builds the six target packages, verifies checksums, and requires an
  explicit npm environment before publishing with provenance.

- [ ] **Step 3: Run adversarial and end-to-end verification**

  Exercise:

  - two concurrent sessions with independent generations;
  - a request arriving at the checkpoint deadline;
  - an upstream disconnect during SSE and during checkpoint output;
  - malformed/oversized checkpoint JSON and synthetic secrets;
  - SQLite busy/corrupt/disk-full simulations;
  - daemon restart with and without a validated checkpoint;
  - a full mock OpenAI and Anthropic cycle from original request through idle
    checkpoint, compacted resume, provider-reported usage, stats rollup, and
    uninstall plan;
  - current-host packed npx execution from a path containing spaces.

- [ ] **Step 4: Run the complete local quality gate**

  Run and record exact versions and results:

  ```sh
  cargo fmt --check
  cargo clippy --workspace --all-targets --all-features -- -D warnings
  cargo test --workspace --all-features --locked
  cargo test --doc --locked
  cargo doc --workspace --all-features --no-deps
  cargo package --allow-dirty
  cargo deny check
  cargo audit
  cargo llvm-cov --workspace --all-features --fail-under-lines 80
  npm --prefix packages/cash-burst test
  npm audit --omit=dev --prefix packages/cash-burst
  npm --prefix packages/cash-burst pack --dry-run
  ```

  Also validate workflow syntax with `actionlint` when available. If a required
  quality tool is absent, install its pinned released version or run the same
  pinned tool in an isolated package runner; do not silently skip the check.

- [ ] **Step 5: Perform independent final review and clean-room DX smoke**

  A reviewer must inspect the entire branch for spec compliance, concurrency,
  privacy, failure atomicity, protocol fidelity, dependency/supply-chain risk,
  CLI ergonomics, misleading metrics, and release correctness. Then follow only
  the README in a fresh temporary directory to build, run the mock quickstart,
  query JSON stats, pack, execute through npx, and uninstall. Resolve every
  Critical or Important finding and re-run its covering checks.

- [ ] **Step 6: Commit final proof**

  Ensure the worktree is clean, every user-visible version is `0.1.0`, generated
  artifacts are excluded, the changelog describes the unreleased implementation
  without claiming publication, and the proof report lists exact commands,
  results, coverage, package contents, remaining provider-live-test limitations,
  and any consciously deferred non-load-bearing risks.

