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
```

Platform binaries are built separately, then assembled only from explicit
target/binary pairs with `node scripts/build-npm-packages.mjs --help`. Review
the generated manifest and SHA-256 sums; generated binaries and tarballs stay
untracked. Releases require a version tag, checksums, an explicit protected npm
environment, and provenance. This repository does not publish packages.

Please report security issues privately as described in [SECURITY.md](SECURITY.md).
