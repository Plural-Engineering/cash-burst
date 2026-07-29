#!/usr/bin/env python3
"""Validate structural integrity; it never upgrades incomplete outcomes."""
from __future__ import annotations
import json, sys
from pathlib import Path
def main(root: Path) -> int:
    prereg = json.loads((Path(__file__).parent / "preregistration.json").read_text())
    records = [json.loads(line) for line in (root / "trajectories.jsonl").read_text().splitlines()]
    assert len(records) == 12, f"expected 12 trajectories, got {len(records)}"
    assert {r["policy"] for r in records} == set(prereg["policies"])
    assert len({r["trajectory_id"] for r in records}) == len(records)
    for r in records:
        assert r["cache_ttl_simulation"]["label"].startswith("accelerated simulation")
        if r["official_success"] is None: assert r["status"] != "success"
    aggregate = json.loads((root / "aggregate.json").read_text())
    if aggregate["completed_official_trajectories"] == 0:
        assert aggregate["decision"].startswith("INCONCLUSIVE")
    print("valid: paired registration, 12 trajectories, no fabricated official scores")
    return 0
if __name__ == "__main__": raise SystemExit(main(Path(sys.argv[1])))
