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
