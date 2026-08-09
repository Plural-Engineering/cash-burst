#!/usr/bin/env python3
"""Subprocess boundary for official adapters with nested runtime processes."""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_harbor():
    path = ROOT / "adapters" / "harbor_adapter.py"
    spec = importlib.util.spec_from_file_location("cash_burst_harbor_campaign", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Harbor adapter module is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--suite",
        required=True,
        choices=(
            "terminal_bench_harbor",
            "browsergym_miniwob",
            "browsergym_miniwob_long_horizon",
            "bfcl_v4_multi_turn_long_context",
            "bfcl_v4_multi_turn_long_horizon",
        ),
    )
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--result", required=True, type=Path)
    args = parser.parse_args()
    request = json.loads(args.request.read_text())
    if args.suite == "terminal_bench_harbor":
        adapter = load_harbor()
        result = adapter.run_harbor(
            endpoint=request["endpoint"],
            session_label=request["trajectory_id"],
            output_dir=request["artifact_dir"],
            codex_home=request["codex_home"],
            idle_seconds=request["idle_seconds"],
            model=request["model"],
            codex_binary=request["codex_bin"],
        )
    elif args.suite == "browsergym_miniwob":
        adapter = importlib.import_module("adapters.browsergym.adapter")
        result = adapter.run_official(
            runtime_dir=request["runtime_dir"],
            artifact_dir=request["artifact_dir"],
            endpoint=request["endpoint"],
            codex_home=request["codex_home"],
            codex_bin=request["codex_bin"],
            model=request["model"],
            seed=request["seed"],
            idle_seconds=request["idle_seconds"],
            checkpoint_settle_seconds=request.get("checkpoint_settle_seconds", 0),
        )
    elif args.suite == "browsergym_miniwob_long_horizon":
        adapter = importlib.import_module("adapters.browsergym.adapter")
        result = adapter.run_long_horizon_official(
            runtime_dir=request["runtime_dir"],
            artifact_dir=request["artifact_dir"],
            endpoint=request["endpoint"],
            codex_home=request["codex_home"],
            codex_bin=request["codex_bin"],
            model=request["model"],
            seed=request["seed"],
            idle_seconds=request["idle_seconds"],
            checkpoint_settle_seconds=request.get("checkpoint_settle_seconds", 0),
            tasks=request.get("tasks", request.get("task_selectors", [])),
        )
    elif args.suite == "bfcl_v4_multi_turn_long_context":
        adapter = importlib.import_module("adapters.bfcl_adapter")
        result = adapter.run_official(
            runtime_dir=request["runtime_dir"],
            artifact_dir=request["artifact_dir"],
            endpoint=request["endpoint"],
            codex_home=request["codex_home"],
            codex_bin=request["codex_bin"],
            model=request["model"],
            seed=request["seed"],
            idle_seconds=request["idle_seconds"],
            max_steps_per_turn=6,
            checkpoint_settle_seconds=request.get("checkpoint_settle_seconds", 0),
            task_selector=request["task_selector"],
        )
    else:
        adapter = importlib.import_module("adapters.bfcl_adapter")
        result = adapter.run_long_horizon_official(
            runtime_dir=request["runtime_dir"],
            artifact_dir=request["artifact_dir"],
            endpoint=request["endpoint"],
            codex_home=request["codex_home"],
            codex_bin=request["codex_bin"],
            model=request["model"],
            seed=request["seed"],
            idle_seconds=request["idle_seconds"],
            max_steps_per_turn=request.get("max_steps_per_turn", 6),
            checkpoint_settle_seconds=request.get("checkpoint_settle_seconds", 0),
            boundary_wait_seconds=request.get("boundary_wait_seconds"),
            task_selectors=request["task_selectors"],
            timeout_seconds=request.get("adapter_timeout_seconds", 3600),
        )
    args.result.parent.mkdir(parents=True, exist_ok=True)
    args.result.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, sort_keys=True))
    return 0 if isinstance(result.get("official_success"), bool) else 2


if __name__ == "__main__":
    raise SystemExit(main())
