# Store fix replacement proof

Implemented generation compare-and-set checkpoint activation. A lower generation now fails closed; an equal replay with the identical checkpoint succeeds without adding a second metric event. Legacy migration is now one transaction: schema creation, conversion, rollup construction, schema version, and retirement of the legacy table commit together, so a crash rolls back to a retryable state.

Stats remain query-only and now include provider/model breakdowns and an explicitly provider-reported cache hit ratio (`cache_read / (cache_read + cache_write)`, absent when no cache activity). Existing field names keep provider-reported token data separate from estimated avoided-token and monetary values. Session filters continue to hash plaintext inputs before SQLite access.

Verification:

```sh
cargo fmt
cargo test --test store_integration # 11 passed
cargo clippy --all-targets --all-features -- -D warnings
cargo test # 17 passed
cargo test --doc # 0 passed
cargo doc --no-deps
```

The store still uses the existing mutex-based single writer rather than a new bounded async queue; that requested architecture remains an explicit follow-up risk.

## Final remediation proof

Replaced the shared SQLite mutex with one bounded, dedicated writer thread. Both synchronous and Tokio-callable write APIs now fail explicitly on queue saturation or writer closure; stats and checkpoint reads open independent read-only connections. Checkpoint generations are fixed-width unsigned big-endian BLOBs with a transactional v1 migration. Daily rollups retain event kind and outcome, and reporting combines only fully pruned rollup days with retained ledger rows, avoiding double count while keeping provider/model filters exact.

Reports now expose locally derived `derived_cache_read_ratio` (never provider-reported), checkpoint outcomes, and opaque keyed session statistics. The integration suite covers queue saturation/closure, WAL reads during writes, corrupt checkpoints, migration rollback/reopen, `u64::MAX` CAS ordering, equal-generation conflicts, stable JSON, absent ratios, exact retained rollups, and opaque outcomes/sessions.

Verification executed in this worktree:

```sh
cargo fmt
cargo test --test store_integration # 17 passed
cargo clippy --all-targets --all-features -- -D warnings # passed
cargo test # 23 passed
cargo test --doc # 0 passed
cargo doc --no-deps # passed
```
