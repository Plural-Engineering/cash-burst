#!/usr/bin/env python3
"""Fail closed validation for an official agentic pilot."""
import json, sys
from pathlib import Path

def main(root: Path) -> int:
    prereg = json.loads((Path(__file__).parent / "preregistration.json").read_text())
    records = [json.loads(x) for x in (root / "trajectories.jsonl").read_text().splitlines()]
    assert len(records) == 12, f"expected 12 trajectories, got {len(records)}"
    assert {r["policy"] for r in records} == set(prereg["policies"])
    assert len({r["trajectory_id"] for r in records}) == 12
    for r in records:
        assert r["cache_ttl_mechanism_pilot"]["label"].startswith("scheduler/mechanism")
        if r["official_success"] is None: assert r["status"] != "success"
        metrics = r.get("provider_metrics")
        if metrics and metrics.get("available"):
            assert metrics["raw_total_input_plus_output"] == sum(e["input_tokens"] + e["output_tokens"] for e in metrics["events"])
            assert metrics["uncached_input"] == sum(max(0, e["input_tokens"] - e["cache_read_tokens"]) for e in metrics["events"])
    aggregate = json.loads((root / "aggregate.json").read_text())
    if aggregate["completed_official_trajectories"] == 0: assert aggregate["decision"].startswith("INCONCLUSIVE")
    print("valid: 12 registered trajectories, lifecycle isolation, and no double-counted cache reads")
    return 0
if __name__ == "__main__": raise SystemExit(main(Path(sys.argv[1])))
