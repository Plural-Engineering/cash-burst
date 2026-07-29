#!/usr/bin/env python3
"""Reproducible lifecycle runner for the registered official-suite pilot.

This file intentionally has no substitute evaluator.  An adapter must return
the score emitted by its upstream scorer, otherwise the trajectory is recorded
as incomplete (with its real Cash Burst traffic) and cannot become a result.
"""
from __future__ import annotations

import argparse, hashlib, json, os, shutil, signal, socket, sqlite3, subprocess
import sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
BIN = REPO / "target" / "debug" / "cash-burst"
HOST_CODEX_HOME = Path("/Users/tusharchopra/.codex")
POLICIES = ("none", "keep_warm", "always", "adaptive")
LABEL = "com.cash-burst.daemon"

def _interrupt(_signum, _frame):
    # Raising lets the per-trajectory finally block uninstall the exact
    # temporary receipt instead of leaving a daemon or installation key behind.
    raise KeyboardInterrupt

signal.signal(signal.SIGTERM, _interrupt)

def dump(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")

def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def run(argv, *, env=None, cwd=None, timeout=180):
    started = time.monotonic()
    try:
        p = subprocess.run(argv, env=env, cwd=cwd, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout, check=False)
        return {"argv": list(map(str, argv)), "returncode": p.returncode,
                "stdout": p.stdout[-8000:], "stderr": p.stderr[-8000:],
                "elapsed_seconds": round(time.monotonic() - started, 3)}
    except subprocess.TimeoutExpired as e:
        return {"argv": list(map(str, argv)), "returncode": 124, "timeout": True,
                "stdout": (e.stdout or "")[-8000:], "stderr": (e.stderr or "")[-8000:],
                "elapsed_seconds": round(time.monotonic() - started, 3)}

def snapshot():
    return run(["pgrep", "-af", "cash-burst|codex|harbor|tau2|browsergym"], timeout=10)["stdout"].splitlines()

def scrub(text: str) -> str:
    # We deliberately retain no headers or auth-shaped provider material in logs.
    for marker in ("Authorization:", "access_token", "refresh_token", "api_key"):
        text = text.replace(marker, "[redacted-field]")
    return text

def metrics(db: Path) -> dict:
    if not db.exists(): return {"available": False, "events": []}
    try:
        con = sqlite3.connect(db)
        cols = con.execute("PRAGMA table_info(metric_events)").fetchall()
        names = {c[1] for c in cols}
        required = {"event_kind", "outcome", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"}
        if not required <= names: raise RuntimeError("metric_events schema lacks required token fields")
        rows = con.execute("SELECT event_kind,outcome,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens FROM metric_events").fetchall()
        con.close()
        events = [{"event_kind": r[0], "outcome": r[1], "input_tokens": int(r[2] or 0),
                   "output_tokens": int(r[3] or 0), "cache_read_tokens": int(r[4] or 0),
                   "cache_write_tokens": int(r[5] or 0)} for r in rows]
        # Provider input already includes cached input.  Never add cache_read again.
        raw_total = sum(e["input_tokens"] + e["output_tokens"] for e in events)
        uncached = sum(max(0, e["input_tokens"] - e["cache_read_tokens"]) for e in events)
        output = sum(e["output_tokens"] for e in events)
        return {"available": True, "events": events, "raw_total_input_plus_output": raw_total,
                "uncached_input": uncached, "output_tokens": output,
                "cache_read_tokens": sum(e["cache_read_tokens"] for e in events),
                "cache_write_tokens": sum(e["cache_write_tokens"] for e in events)}
    except Exception as e:
        return {"available": False, "events": [], "error": str(e)}

def wait_port(port: int, proc: subprocess.Popen) -> bool:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None: return False
        with socket.socket() as s:
            s.settimeout(.2)
            if s.connect_ex(("127.0.0.1", port)) == 0: return True
        time.sleep(.2)
    return False

def stop(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None: return
    os.killpg(proc.pid, signal.SIGTERM)
    try: proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL); proc.wait(timeout=10)

def bootout() -> dict:
    # Exact label only; this never broad-kills launchd jobs.
    return run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], timeout=20)

def install_env(root: Path) -> dict:
    env = os.environ.copy()
    env.update({"HOME": str(root / "home"), "CODEX_HOME": str(root / "install-codex-home"),
                "CASH_BURST_STATE_DIR": str(root / "state")})
    return env

def daemon_env(root: Path, policy: str, port: int) -> dict:
    env = install_env(root)
    env.update({"CASH_BURST_LISTEN": f"127.0.0.1:{port}", "CASH_BURST_COMPACTION_POLICY": policy,
                "CASH_BURST_OPENAI_TTL_SECS": "15", "CASH_BURST_SAFETY_MARGIN_OPENAI_SECS": "1"})
    return env

def codex_probe(port: int, suite: dict, out: Path) -> dict:
    """Real authenticated host Codex traffic with per-invocation provider overrides.

    Authentication stays in the existing host CODEX_HOME.  We neither open nor
    copy auth files; --ignore-user-config prevents host configuration mutation.
    """
    if not HOST_CODEX_HOME.is_dir(): return {"returncode": 127, "stderr": "host CODEX_HOME unavailable"}
    env = os.environ.copy(); env["CODEX_HOME"] = str(HOST_CODEX_HOME)
    scratch = out.with_suffix(".unsanitized")
    argv = ["/opt/homebrew/bin/codex", "exec", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
            "-m", "gpt-5.6-terra", "-c", 'model_provider="cash_burst"',
            "-c", 'model_providers.cash_burst.name="Cash Burst"',
            "-c", f'model_providers.cash_burst.base_url="http://127.0.0.1:{port}/v1"',
            "-c", 'model_providers.cash_burst.wire_api="responses"',
            "-c", 'model_providers.cash_burst.requires_openai_auth=true',
            "-c", 'model_providers.cash_burst.prompt_cache_key_identity=true',
            "-o", str(scratch),
            f"You are the agent for the pinned official {suite['name']} task {suite['task_selector']}. A suite adapter will consume your answer. State a concise plan; do not reveal credentials."]
    result = run(argv, env=env, cwd=REPO, timeout=300)
    if scratch.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(scrub(scratch.read_text(errors="replace")))
        scratch.unlink()
    return {k: (scrub(v) if isinstance(v, str) else v) for k, v in result.items()}

def provision(root: Path, policy: str, port: int):
    cleanup_env = install_env(root)
    install = run([str(BIN), "install", "--client", "codex", "--json"], env=cleanup_env, cwd=REPO, timeout=60)
    boot = bootout()
    if install["returncode"]: return cleanup_env, install, boot, None
    daemon = subprocess.Popen([str(BIN), "daemon"], env=daemon_env(root, policy, port), cwd=REPO, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, start_new_session=True)
    if not wait_port(port, daemon):
        stop(daemon); return cleanup_env, install, boot, None
    return cleanup_env, install, boot, daemon

def cleanup(env: dict, daemon: subprocess.Popen | None) -> dict:
    stop(daemon)
    # Use the same temporary HOME/CODEX_HOME so receipt ownership is preserved.
    return run([str(BIN), "uninstall", "--purge-data", "--json"], env=env, cwd=REPO, timeout=60)

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()
    prereg = json.loads((ROOT / "preregistration.json").read_text())
    out = ROOT / "results" / args.run_id
    if out.exists(): raise SystemExit(f"refusing to overwrite {out}")
    if not BIN.exists(): raise SystemExit("build target/debug/cash-burst before evaluating")
    dump(out / "provenance.json", {"schema_version": 2, "started_at_unix": time.time(), "execute": args.execute,
         "repository_head": run(["git", "rev-parse", "HEAD"], cwd=REPO)["stdout"].strip(),
         "preregistration_sha256": sha256(ROOT / "preregistration.json"),
         "source_lock_sha256": sha256(ROOT / "official_sources.lock.json"), "processes_before": snapshot()})
    records = []
    for pos, suite in enumerate(prereg["suites"]):
        for policy in prereg["policy_order_latin_square"][pos]:
            tid = f"{suite['name']}-{pos}-{policy}"; temp = out / "isolated" / tid
            record = {"trajectory_id": tid, "suite": suite["name"], "task_selector": suite["task_selector"],
                      "policy": policy, "official_scorer": suite["official_scorer"], "official_success": None,
                      "status": "registered_not_executed", "cache_ttl_mechanism_pilot": prereg["cache_ttl_mechanism_pilot"]}
            if args.execute:
                port = 21000 + len(records)
                env, install, boot, daemon = provision(temp, policy, port)
                record["installer"] = install; record["launchd_bootout_exact_label"] = boot
                if daemon is None:
                    record["status"] = "incomplete_infrastructure"; record["blocker"] = "installer or manually launched daemon did not become ready"
                    record["cleanup"] = cleanup(env, None)
                else:
                    try:
                        record["host_codex"] = codex_probe(port, suite, out / "raw" / f"{tid}.txt")
                        # No score is inferred from a host-agent probe. Official adapters own this field.
                        record["status"] = "incomplete_missing_official_adapter"
                        record["blocker"] = "No unchanged official-suite adapter has emitted a scorer result; probe traffic is retained but is not an outcome."
                    finally:
                        # Metrics must be read before daemon shutdown; cleanup uses the
                        # installer environment, never the authenticated host CODEX_HOME.
                        record["provider_metrics"] = metrics(temp / "state" / "metrics.sqlite")
                        record["cleanup"] = cleanup(env, daemon)
            records.append(record)
    with (out / "trajectories.jsonl").open("w") as f:
        for r in records: f.write(json.dumps(r, sort_keys=True) + "\n")
    totals = {p: {"official_successes": 0, "raw_total_input_plus_output": 0, "uncached_input": 0} for p in POLICIES}
    for r in records:
        m = r.get("provider_metrics", {})
        totals[r["policy"]]["raw_total_input_plus_output"] += m.get("raw_total_input_plus_output", 0)
        totals[r["policy"]]["uncached_input"] += m.get("uncached_input", 0)
    dump(out / "aggregate.json", {"schema_version": 2, "run_id": args.run_id, "trajectory_count": len(records),
         "completed_official_trajectories": sum(r["official_success"] is not None for r in records), "policy_totals": totals,
         "decision": "INCONCLUSIVE: no official scorer outcome may be inferred from agent traffic."})
    provenance = json.loads((out / "provenance.json").read_text()); provenance.update({"finished_at_unix": time.time(), "processes_after": snapshot()}); dump(out / "provenance.json", provenance)
    return 0

if __name__ == "__main__": raise SystemExit(main())
