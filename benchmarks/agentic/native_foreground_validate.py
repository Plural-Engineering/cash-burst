#!/usr/bin/env python3
"""Fail-closed validator for the schema-9 native-foreground pilot.

The validator intentionally consumes only provider counters, the unchanged
official BFCL scorer result, and privacy-safe relay structure.  It never turns
the local byte/token estimates in Cash Burst metrics into an outcome.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run as campaign

PLAN_PATH = HERE / "preregistration.native.json"
SOURCE_LOCK_PATH = HERE / "official_sources.lock.json"
NATIVE_SCHEMA_VERSION = 9
SUITE = "bfcl_v4_multi_turn_long_context"
CONDITION = "forced_cache_burst"
POLICIES = ("none", "adaptive")


def _load(path: Path) -> Any:
    return json.loads(path.read_text())


def _error(errors: list[str], trajectory: str, message: str) -> None:
    errors.append(f"{trajectory}: {message}")


def _expected_ids(repeats: list[int]) -> list[str]:
    return [
        f"{SUITE}.r{repeat}.{CONDITION}.{policy}"
        for repeat in repeats
        for policy in POLICIES
    ]


def verify_plan(plan: dict[str, Any], source_lock: dict[str, Any]) -> None:
    if plan.get("schema_version") != NATIVE_SCHEMA_VERSION:
        raise ValueError("native foreground plan must use schema 9")
    if plan.get("registered_before_outcomes") is not True:
        raise ValueError("native foreground plan was not preregistered")
    if plan.get("policies") != list(POLICIES):
        raise ValueError("native foreground policy pair drifted")
    if plan.get("condition") != CONDITION:
        raise ValueError("native foreground condition drifted")
    route = plan.get("route", {})
    expected_route = {
        "label": "codex_app_server -> cash_burst -> chatgpt_oauth_responses",
        "upstream_origin": "https://chatgpt.com/backend-api/codex",
        "wire_api": "responses",
        "request_path": "/responses",
        "platform_api_generalization": False,
    }
    for key, value in expected_route.items():
        if route.get(key) != value:
            raise ValueError(f"route {key} is not the exact registered ChatGPT OAuth route")
    native = plan.get("native_foreground_gates", {})
    for key in (
        "observed_outcome_required",
        "requested_only_rejected",
        "background_requests_forbidden",
    ):
        if native.get(key) is not True:
            raise ValueError(f"native gate {key} is not fail-closed")
    if native.get("max_successful_native_compactions_per_trajectory") != 1:
        raise ValueError("native compaction cap must be one per trajectory")
    if native.get("forbidden_paths") != ["/responses/compact"]:
        raise ValueError("native background path gate drifted")
    suite = plan.get("suite", {})
    source = next(
        (
            item
            for item in source_lock.get("sources", [])
            if item.get("suite") == suite.get("source_suite")
        ),
        None,
    )
    if source is None:
        raise ValueError("BFCL source lock entry is missing")
    if (source.get("url"), source.get("commit"), source.get("release")) != (
        suite.get("official_repository"),
        suite.get("revision"),
        suite.get("release"),
    ):
        raise ValueError("BFCL source revision/release drifted")
    task = source.get("registered_tasks", {}).get(suite.get("task_selector"))
    if not isinstance(task, dict):
        raise ValueError("exact BFCL task is absent from source lock")
    checks = {
        "category": suite.get("task_category"),
        "dataset": suite.get("dataset"),
        "ground_truth": suite.get("ground_truth"),
        "task_canonical_sha256": suite.get("task_canonical_sha256"),
        "ground_truth_canonical_sha256": suite.get("ground_truth_canonical_sha256"),
        "function_docs": suite.get("function_docs"),
        "long_context": suite.get("long_context"),
        "turn_count": suite.get("expected_turn_count"),
        "ground_truth_call_count": suite.get("ground_truth_call_count"),
        "expected_boundary_count": suite.get("expected_boundary_count"),
        "official_scorer": suite.get("official_scorer"),
        "executor_semantics": suite.get("executor_semantics"),
    }
    for key, expected in checks.items():
        if task.get(key) != expected:
            raise ValueError(f"BFCL source lock {key} drifted")
    if source.get("wheel", {}).get("sha256") != suite.get("wheel_sha256"):
        raise ValueError("BFCL wheel pin drifted")
    if plan.get("smoke", {}).get("trajectory_count") != 2:
        raise ValueError("smoke must contain exactly one none/adaptive pair")
    if plan.get("extension", {}).get("trajectory_count") != 6:
        raise ValueError("extension must contain exactly three paired repeats")


def _event_cost(event: dict[str, Any], plan: dict[str, Any]) -> int:
    return campaign.event_cost_nano_usd(
        event, plan["prices_nano_usd_per_token"]
    )


def _validate_metrics(
    record: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> list[dict[str, Any]]:
    trajectory = str(record.get("trajectory_id"))
    metrics = record.get("provider_metrics", {})
    if metrics.get("available") is not True:
        _error(errors, trajectory, "provider metrics unavailable")
        return []
    if metrics.get("complete_for_accounting") is not True:
        _error(errors, trajectory, "provider accounting is incomplete")
    events = metrics.get("events")
    if not isinstance(events, list) or not events:
        _error(errors, trajectory, "provider event ledger is empty")
        return []
    required = {
        "provider",
        "model",
        "event_kind",
        "outcome",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "charged_cost_nano_usd",
    }
    raw_total = 0
    charged_total = 0
    for index, event in enumerate(events):
        if not isinstance(event, dict) or not required <= event.keys():
            _error(errors, trajectory, f"provider event {index} lacks registered counters")
            continue
        if event.get("event_kind") != "request":
            _error(errors, trajectory, "background/checkpoint provider event is forbidden")
        if event.get("outcome") == "native_compaction_requested":
            _error(errors, trajectory, "native requested-only outcome is not admissible")
        try:
            values = [
                int(event[name])
                for name in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                )
            ]
            if any(value < 0 for value in values):
                raise ValueError("negative provider counter")
            raw_total += values[0] + values[1]
            expected_cost = _event_cost(event, plan)
            if int(event["charged_cost_nano_usd"]) != expected_cost:
                raise ValueError("provider charged-cost counter drift")
            charged_total += expected_cost
        except (TypeError, ValueError, KeyError) as exc:
            _error(errors, trajectory, f"provider event {index} accounting invalid: {exc}")
    if raw_total != metrics.get("raw_total_input_plus_output_tokens"):
        _error(errors, trajectory, "raw provider token total drift")
    if charged_total != metrics.get("charged_cost_nano_usd"):
        _error(errors, trajectory, "provider charged-cost total drift")
    if metrics.get("foreground_event_count") != len(events):
        _error(errors, trajectory, "foreground event count drift")
    if metrics.get("background_event_count") != 0:
        _error(errors, trajectory, "background event count is nonzero")
    for event in events:
        if "provider_reported_usage" not in str(event.get("counting_method", "")):
            _error(errors, trajectory, "event is not explicitly provider-usage accounted")
    return events


def _validate_relay(
    record: dict[str, Any], events: list[dict[str, Any]], plan: dict[str, Any], errors: list[str]
) -> dict[str, Any] | None:
    trajectory = str(record.get("trajectory_id"))
    proof = record.get("relay_proof", {})
    if proof.get("safe_for_outcomes") is not True:
        _error(errors, trajectory, "relay proof is not safe for outcomes")
    if proof.get("provider_cache_burst_verified") is not True:
        _error(errors, trajectory, "provider-reported cache burst was not verified")
    if proof.get("boundary_sequences") != [1, 2, 3, 4, 5, 6]:
        _error(errors, trajectory, "authenticated idle boundary sequence drifted")
    ledger = proof.get("ledger")
    if not isinstance(ledger, dict):
        _error(errors, trajectory, "relay ledger is missing")
        return None
    if ledger.get("upstream_origin") != plan["route"]["upstream_origin"]:
        _error(errors, trajectory, "relay upstream is not ChatGPT OAuth")
    if any(
        ledger.get(field) is not False
        for field in ("retained_request_bodies", "retained_response_bodies", "retained_headers")
    ):
        _error(errors, trajectory, "relay privacy invariant is missing")
    relay_events = ledger.get("events")
    if not isinstance(relay_events, list) or len(relay_events) != len(events):
        _error(errors, trajectory, "relay/provider event alignment is incomplete")
        return ledger
    for index, event in enumerate(relay_events):
        if event.get("upstream_path") != "/responses":
            _error(errors, trajectory, f"relay event {index} used /responses/compact or another path")
        if not str(event.get("classification", "")).startswith("foreground_"):
            _error(errors, trajectory, f"relay event {index} is background traffic")
        if event.get("complete") is not True or event.get("upstream_status", 0) not in range(200, 300):
            _error(errors, trajectory, f"relay event {index} is incomplete or unsuccessful")
        count = event.get("native_compaction_items_in_request", 0)
        if not isinstance(count, int) or count < 0:
            _error(errors, trajectory, f"relay event {index} native item count is invalid")
    return ledger


def _validate_record(
    record: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    trajectory = str(record.get("trajectory_id"))
    suite = plan["suite"]
    expected = {
        "suite": SUITE,
        "condition": CONDITION,
        "task_category": suite["task_category"],
        "long_context": True,
        "task_selector": suite["task_selector"],
        "official_scorer": suite["official_scorer"],
        "expected_boundary_count": 6,
        "revision": suite["revision"],
    }
    for key, value in expected.items():
        if record.get(key) != value:
            _error(errors, trajectory, f"registered {key} drifted")
    if record.get("status") != "completed_official":
        _error(errors, trajectory, "official trajectory did not complete all existing gates")
    if record.get("official_success") is not True:
        _error(errors, trajectory, "official BFCL success is not true")
    if record.get("source_proof", {}).get("matches") is not True:
        _error(errors, trajectory, "pinned official source proof is missing")
    if record.get("cleanup", {}).get("complete") is not True:
        _error(errors, trajectory, "owned process cleanup is incomplete")
    if record.get("process_isolation", {}).get("complete") is not True:
        _error(errors, trajectory, "process isolation proof is incomplete")
    if record.get("residual_processes"):
        _error(errors, trajectory, "benchmark process remained after cleanup")
    result = record.get("adapter_result", {})
    if result.get("all_model_traffic_route") != "cash_burst":
        _error(errors, trajectory, "traffic did not route through Cash Burst")
    if result.get("boundary_signal_count") != 6:
        _error(errors, trajectory, "BFCL driver did not emit six authenticated boundaries")
    events = _validate_metrics(record, plan, errors)
    expected_turns = int(plan["suite"]["expected_turn_count"])
    if not isinstance(result.get("provider_turn_count"), int) or result["provider_turn_count"] < expected_turns:
        _error(errors, trajectory, "BFCL provider turn count is below the registered task turns")
    if len(events) < expected_turns:
        _error(errors, trajectory, "provider ledger has fewer requests than the registered task turns")
    ledger = _validate_relay(record, events, plan, errors)
    policy = record.get("policy")
    if policy not in POLICIES:
        _error(errors, trajectory, "unknown policy")
    native_indexes = [
        index
        for index, event in enumerate(events)
        if event.get("outcome") == "native_compaction_observed"
    ]
    burst_indexes = [
        index
        for index, event in enumerate(events)
        if event.get("outcome") == "verified_cache_burst"
        or "verified_cache_burst" in str(event.get("counting_method", ""))
    ]
    if policy == "none":
        if native_indexes:
            _error(errors, trajectory, "none policy observed native compaction")
        if len(burst_indexes) != 1:
            _error(errors, trajectory, "none policy did not expose the registered cache burst")
    if policy == "adaptive":
        if len(native_indexes) != 1:
            _error(errors, trajectory, "adaptive requires exactly one observed native compaction")
        if len(burst_indexes) != 1 or (native_indexes and burst_indexes[0] >= native_indexes[0]):
            _error(errors, trajectory, "native compaction was not armed after a verified burst")
        if ledger is not None and native_indexes:
            relay_events = ledger.get("events", [])
            round_trips = [
                index
                for index, event in enumerate(relay_events)
                if index > native_indexes[0]
                and isinstance(event.get("native_compaction_items_in_request"), int)
                and event["native_compaction_items_in_request"] > 0
            ]
            if not round_trips:
                _error(errors, trajectory, "opaque native compaction item was not round-tripped")
    return events, ledger


def _pair(
    baseline: dict[str, Any], adaptive: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> dict[str, Any]:
    key = f"{baseline.get('suite')}.r{baseline.get('repeat')}.{baseline.get('condition')}"
    if baseline.get("official_success") != adaptive.get("official_success"):
        _error(errors, key, "official success differs between none and adaptive")
    if baseline.get("official_score") != adaptive.get("official_score"):
        _error(errors, key, "exact official score differs between none and adaptive")
    base_events = baseline.get("provider_metrics", {}).get("events", [])
    adaptive_events = adaptive.get("provider_metrics", {}).get("events", [])
    if len(base_events) != len(adaptive_events):
        _error(errors, key, "provider request counts differ")
    native_index = next(
        (index for index, event in enumerate(adaptive_events) if event.get("outcome") == "native_compaction_observed"),
        None,
    )
    subsequent_adaptive = (
        sum(int(event["input_tokens"]) for event in adaptive_events[native_index + 1 :])
        if native_index is not None
        else 0
    )
    subsequent_none = (
        sum(int(event["input_tokens"]) for event in base_events[native_index + 1 :])
        if native_index is not None
        else 0
    )
    if native_index is None or subsequent_adaptive >= subsequent_none:
        _error(errors, key, "adaptive subsequent provider input is not lower than matched none")
    base_raw = int(baseline["provider_metrics"]["raw_total_input_plus_output_tokens"])
    adaptive_raw = int(adaptive["provider_metrics"]["raw_total_input_plus_output_tokens"])
    base_cost = int(baseline["provider_metrics"]["charged_cost_nano_usd"])
    adaptive_cost = int(adaptive["provider_metrics"]["charged_cost_nano_usd"])
    if adaptive_raw >= base_raw:
        _error(errors, key, "adaptive total raw provider tokens are not lower")
    if adaptive_cost >= base_cost:
        _error(errors, key, "adaptive total provider cost is not lower")
    return {
        "key": key,
        "official_score_parity": baseline.get("official_score") == adaptive.get("official_score"),
        "native_event_index": native_index,
        "subsequent_input_tokens_none": subsequent_none,
        "subsequent_input_tokens_adaptive": subsequent_adaptive,
        "raw_tokens_none": base_raw,
        "raw_tokens_adaptive": adaptive_raw,
        "charged_cost_nano_usd_none": base_cost,
        "charged_cost_nano_usd_adaptive": adaptive_cost,
        "raw_token_saving": base_raw - adaptive_raw,
        "charged_cost_saving_nano_usd": base_cost - adaptive_cost,
    }


def validate_run(run_root: Path, plan: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    manifest_path = run_root / "native_manifest.json"
    if not manifest_path.is_file():
        errors.append("native manifest is missing")
        return {"valid": False, "errors": errors}
    manifest = _load(manifest_path)
    if manifest.get("schema_version") != NATIVE_SCHEMA_VERSION:
        errors.append("native manifest schema drifted")
    if manifest.get("plan_sha256") != campaign.sha256(PLAN_PATH):
        errors.append("native plan hash does not match manifest")
    records_path = run_root / "trajectories.jsonl"
    if not records_path.is_file():
        errors.append("trajectory ledger is missing")
        return {"valid": False, "errors": errors}
    records = [json.loads(line) for line in records_path.read_text().splitlines() if line]
    mode = manifest.get("mode")
    expected_repeats = [0] if mode == "smoke" else [0, 1, 2] if mode == "extension" else []
    if len(records) != len(expected_repeats) * 2:
        errors.append("trajectory count does not match smoke/extension preregistration")
    expected_ids = _expected_ids(expected_repeats)
    if [record.get("trajectory_id") for record in records] != expected_ids:
        errors.append("trajectory order or membership differs from preregistered plan")
    by_pair: dict[tuple[int, str], dict[str, Any]] = {}
    for record in records:
        events, _ledger = _validate_record(record, plan, errors)
        by_pair[(int(record.get("repeat", -1)), str(record.get("policy")))] = record
        if record.get("official_score") != record.get("adapter_result", {}).get("official_score"):
            _error(errors, str(record.get("trajectory_id")), "official score is not the adapter score")
        if events and any(int(event.get("charged_cost_nano_usd", 0)) <= 0 for event in events):
            _error(errors, str(record.get("trajectory_id")), "provider event has no positive charged cost")
    comparisons = []
    for repeat in expected_repeats:
        baseline = by_pair.get((repeat, "none"))
        adaptive = by_pair.get((repeat, "adaptive"))
        if baseline is None or adaptive is None:
            errors.append(f"repeat {repeat}: none/adaptive pair is incomplete")
            continue
        comparisons.append(_pair(baseline, adaptive, plan, errors))
    decision = "INCONCLUSIVE"
    if mode == "smoke" and len(comparisons) == 1 and not errors:
        decision = "SMOKE_PASS_NATIVE_FOREGROUND"
    elif mode == "extension" and len(comparisons) == 3 and not errors:
        lower_pairs = sum(
            item["charged_cost_saving_nano_usd"] > 0 and item["raw_token_saving"] > 0
            for item in comparisons
        )
        if lower_pairs >= 2:
            decision = "SUPPORTED_FOR_REGISTERED_NATIVE_FOREGROUND_PILOT"
        else:
            decision = "NOT_SUPPORTED_FOR_REGISTERED_NATIVE_FOREGROUND_PILOT"
    return {
        "valid": not errors,
        "schema_version": NATIVE_SCHEMA_VERSION,
        "mode": mode,
        "route": plan["route"]["label"],
        "trajectory_count": len(records),
        "comparisons": comparisons,
        "decision": decision,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_root", type=Path)
    args = parser.parse_args(argv)
    try:
        plan = _load(PLAN_PATH)
        verify_plan(plan, _load(SOURCE_LOCK_PATH))
        result = validate_run(args.run_root.resolve(), plan)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        result = {"valid": False, "errors": [str(error)]}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("valid") is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
