# Agentic policy evaluation

This directory is an intentionally small, pinned, paired evaluation lane. It
does not substitute synthetic tasks for an official suite. An agent probe is
not a score: only an unchanged upstream scorer can populate `official_success`.

Run from the repository root:

```sh
python3 benchmarks/agentic/run.py --run-id local-$(date -u +%Y%m%dT%H%M%SZ) --execute
python3 benchmarks/agentic/validate.py benchmarks/agentic/results/<run-id>
```

Each trajectory installs through the real installer into a temporary `HOME`,
temporary installation `CODEX_HOME`, and temporary `CASH_BURST_STATE_DIR`,
then boots out only `com.cash-burst.daemon` and launches the exact built daemon
by hand. Host Codex authentication stays in its existing `CODEX_HOME`; routing
is supplied solely as one-off config overrides. The runner collects metrics
before stopping the daemon and runs `uninstall --purge-data` under the same
temporary environment. It never reads, copies, or emits authentication values.

The accelerated 60-second TTL is a **scheduler/mechanism pilot only**, not a
claim about provider cache retention. In the controlled cache-burst condition,
the no-log relay uses a same-length inert instruction marker and provider
counters must verify either a burst or keep-warm retention. This is a fault
injection, not natural TTL expiry. Raw primary cost is `input + output`; cached
input is already included in provider input and is never added a second time.
