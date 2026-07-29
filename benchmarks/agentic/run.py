#!/usr/bin/env python3
"""Fail-closed paired runner for official agentic evaluators.

The suite adapters are deliberately command based: a trajectory is successful
only when the official scorer emits a successful result.  Unsupported host
authentication or a missing official adapter is an observed failed/incomplete
trajectory, never a synthetic substitute score.
"""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, sqlite3, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
BIN = REPO / "target/debug/cash-burst"
POLICIES = ("none", "keep_warm", "always", "adaptive")

def dump(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")

def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def cmd(args, *, env=None, cwd=None, timeout=180):
    started = time.time()
    try:
        p = subprocess.run(args, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout, check=False)
        return {"argv": args, "returncode": p.returncode, "stdout": p.stdout[-4000:],
                "stderr": p.stderr[-4000:], "elapsed_seconds": round(time.time()-started, 3)}
    except subprocess.TimeoutExpired as e:
        return {"argv": args, "returncode": 124, "stdout": (e.stdout or "")[-4000:],
                "stderr": (e.stderr or "")[-4000:], "elapsed_seconds": round(time.time()-started, 3), "timeout": True}

def process_snapshot() -> list[str]:
    r = cmd(["pgrep", "-af", "cash-burst|codex|harbor|swebench|tau2"], timeout=10)
    return r["stdout"].splitlines()

def db_report(db: Path) -> dict:
    if not db.exists(): return {"available": False}
    try:
        con = sqlite3.connect(db)
        rows = con.execute("SELECT event_kind,outcome,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens FROM metric_events").fetchall()
        con.close()
        total = sum(sum(int(x) for x in row[2:]) for row in rows)
        return {"available": True, "event_count": len(rows), "weighted_provider_reported_tokens": total,
                "events": [{"event_kind": r[0], "outcome": r[1], "input_tokens": r[2], "output_tokens": r[3], "cache_read_tokens": r[4], "cache_write_tokens": r[5]} for r in rows]}
    except Exception as e: return {"available": False, "error": str(e)}

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--execute", action="store_true", help="execute provider preflight; official adapters remain fail-closed")
    args = ap.parse_args()
    prereg = json.loads((ROOT / "preregistration.json").read_text())
    out = ROOT / "results" / args.run_id
    if out.exists(): raise SystemExit(f"refusing to overwrite {out}")
    dump(out / "provenance.json", {"preregistration_sha256": sha256(ROOT / "preregistration.json"),
        "source_lock_sha256": sha256(ROOT / "official_sources.lock.json"), "repository_head": cmd(["git","rev-parse","HEAD"], cwd=REPO)["stdout"].strip(),
        "started_at_unix": time.time(), "processes_before": process_snapshot(), "execute": args.execute})
    records = []
    # This set has one official pinned task selection per established suite and
    # a Latin-square policy order across the three task positions.
    suites = prereg["suites"]
    for position, suite in enumerate(suites):
        order = prereg["policy_order_latin_square"][position]
        for policy in order:
            trajectory = f"{suite['name']}-{position}-{policy}"
            state = out / "state" / trajectory
            state.mkdir(parents=True)
            record = {"trajectory_id": trajectory, "suite": suite["name"], "task_selector": suite["task_selector"],
                "policy": policy, "official_scorer": suite["official_scorer"], "fresh_state_dir": str(state),
                "status": "not_executed", "official_success": None, "elapsed_seconds": None,
                "cache_ttl_simulation": prereg["cache_ttl_simulation"]}
            if args.execute:
                # A small authenticated Codex preflight proves route reachability without inventing a suite score.
                # Cash Burst requires an installation-generated key; do not synthesize one here.
                env = os.environ.copy()
                env.update({"CODEX_HOME": prereg["agent"]["code_home"], "CASH_BURST_STATE_DIR": str(state),
                    "CASH_BURST_LISTEN": "127.0.0.1:18787", "CASH_BURST_COMPACTION_POLICY": policy,
                    "CASH_BURST_OPENAI_TTL_SECS": "15", "CASH_BURST_SAFETY_MARGIN_OPENAI_SECS": "1"})
                daemon = cmd([str(BIN), "daemon"], env=env, cwd=REPO, timeout=15)
                record["cash_burst_daemon"] = daemon
                record["status"] = "blocked_before_official_execution" if daemon["returncode"] else "adapter_not_implemented"
                record["blocker"] = "Cash Burst daemon must be provisioned through its authenticated installation lifecycle; this harness does not synthesize installation keys or substitute an unofficial scorer."
            record["cash_burst_sqlite"] = db_report(state / "metrics.sqlite")
            records.append(record)
    with (out / "trajectories.jsonl").open("w") as f:
        for r in records: f.write(json.dumps(r, sort_keys=True) + "\n")
    aggregate = {"schema_version": 1, "run_id": args.run_id, "trajectory_count": len(records),
        "completed_official_trajectories": sum(r["official_success"] is not None for r in records),
        "decision": "INCONCLUSIVE: no official scorer result; preregistered rule cannot be evaluated.",
        "policy_totals": {p: {"official_successes": 0, "weighted_provider_reported_tokens": 0} for p in POLICIES}}
    dump(out / "aggregate.json", aggregate)
    dump(out / "provenance.json", json.loads((out / "provenance.json").read_text()) | {"finished_at_unix": time.time(), "processes_after": process_snapshot()})
    return 0
if __name__ == "__main__": raise SystemExit(main())
