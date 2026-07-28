# Recovery integrity report

Recovery now requires the caller's session, provider, and model, rejects mismatches, and returns the validated provenance with the checkpoint. Stored checkpoint bytes are re-hashed and passed through the full schema, size, and secret checks before activation.

`SessionRegistry::begin` continues recovered generations with checked `generation + 1`; `u64::MAX` fails closed. Concurrent first recoveries serialize through the existing per-session mutex.

Verification is currently blocked until the proxy migration consumes `Store::recover_checkpoint` and handles `SessionRegistry::begin` errors. The old recovery API deliberately fails closed, so this is a compile-time integration requirement rather than a runtime fallback.
