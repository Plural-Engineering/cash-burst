# Store remediation proof

Implemented production persistence in `src/store`: v1 idempotent SQLite
migration (including conversion of the original unversioned ledger), WAL,
foreign-key enforcement, busy timeout, keyed BLAKE3 session identifiers,
validated checkpoint/provenance/content-hash persistence, compact event ledger,
and transactional session/day rollups. `Store::activate_checkpoint` commits the
checkpoint plus its metric event and rollups before returning an
`ActiveCheckpoint`; `checkpoint_for_session` restores only unexpired state.

`Store::open_with_key` requires the installation's supplied 32-byte key.
Compatibility `open` requires the adjacent installer-provisioned key file; it
never synthesizes a weak replacement. Detailed-event pruning is configurable,
defaults to 90 days, and removes at most 256 rows per call.

Verification passed:

```sh
cargo fmt
cargo clippy --all-targets --all-features -- -D warnings
cargo test --test store_integration   # 9 passed
cargo test                            # 15 passed
cargo test --doc                      # 0 passed
cargo doc --no-deps
```

The integration coverage proves migration/reopen, legacy migration, keyed hash
privacy, filters and exact checkpoint-cost accounting, atomic activation and
restart recovery, invalid-checkpoint rollback, bounded retention, concurrent
writers/WAL reader, and busy-database failure behavior.
