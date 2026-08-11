# Contributing

Use Rust 1.85 and Node 20+. Keep changes privacy-safe: never add prompt,
provider-response, credential, or raw-session persistence; never add npm
lifecycle scripts. Implement before changing tests.

```sh
cargo fmt --check
cargo clippy --workspace --all-targets --all-features -- -D warnings
cargo test --workspace --all-features --locked
cargo test --doc --locked
npm --prefix packages/cash-burst test
(cd packages/cash-burst && npm pack --dry-run)
cargo build --release --locked
node scripts/build-npm-packages.mjs --target x86_64-unknown-linux-gnu --binary target/release/cash-burst --out dist
node scripts/build-npm-packages.mjs --verify dist
```

The integration tests under `tests/` use fake provider responses and cover
buffered and streaming requests. Never put production credentials in fixtures
or test commands.

Platform binaries are built separately, then assembled only from explicit
target/binary pairs. The assembler validates matching Cargo/npm metadata and
writes the root launcher plus platform tarballs, manifest, and SHA-256 sums.
Releases publish platform packages first, then the launcher, from a protected
npm environment with provenance and GitHub build attestation. Generated
binaries and tarballs stay untracked.

Please report security issues privately as described in [SECURITY.md](SECURITY.md).
