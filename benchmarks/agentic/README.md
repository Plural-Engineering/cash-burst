# Agentic policy evaluation

This directory is an intentionally small, pinned, paired evaluation lane.  It
does not substitute synthetic tasks for an official suite.  `run.py` only runs
tasks with their upstream official evaluator; it writes a failed trajectory
rather than fabricating a score when an evaluator or isolated task environment
cannot be started.

Run from the repository root:

```sh
python3 benchmarks/agentic/run.py --run-id local-$(date -u +%Y%m%dT%H%M%SZ)
python3 benchmarks/agentic/validate.py benchmarks/agentic/results/<run-id>
```

The launcher uses `/opt/homebrew/bin/codex`, `gpt-5.6-terra`, the existing
`CODEX_HOME`, and a per-trajectory Cash Burst SQLite state directory.  It never
reads, copies, or emits authentication values.  An accelerated 15-second cache
TTL is a **simulation parameter**, not a claim about provider retention.
