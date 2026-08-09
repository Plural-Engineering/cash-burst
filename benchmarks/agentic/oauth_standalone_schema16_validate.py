#!/usr/bin/env python3
"""Fail-closed validator for the schema-16 OAuth no-marker temporal boundary."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import oauth_standalone_schema15_validate as _schema15
import run as campaign

PLAN_PATH = HERE / "preregistration.oauth.schema16.json"
SOURCE_LOCK_PATH = HERE / "official_sources.lock.json"
SCHEMA = 16
SUITE = "bfcl_v4_multi_turn_long_horizon"
CONDITION = "one_hour_idle_boundary"
POLICIES = ("none", "adaptive")
ESTIMATE_SEMANTICS = _schema15.ESTIMATE_SEMANTICS


def _load(path: Path) -> Any:
    return json.loads(path.read_text())


def _error(errors: list[str], trajectory: str, message: str) -> None:
    errors.append(f"{trajectory}: {message}")


def _counter(value: Any) -> int:
    return _schema15._counter(value)


def expected_trajectory_ids(plan: dict[str, Any], mode: str) -> set[str]:
    """Return exact smoke/extension membership without importing schema-15 IDs."""

    repeats = [0] if mode == "smoke" else [0, 1, 2] if mode == "extension" else []
    suite = plan["suites"][0]["name"]
    return {
        f"{suite}.r{repeat}.{CONDITION}.{policy}"
        for repeat in repeats
        for policy in POLICIES
    }


def _no_marker_event(
    event: dict[str, Any], *, trajectory: str, index: int, errors: list[str]
) -> bool:
    """Require exact no-marker, byte-preserving relay evidence for one request."""

    valid = True

    def reject(message: str) -> None:
        nonlocal valid
        valid = False
        _error(errors, trajectory, f"relay event {index} {message}")

    if event.get("control_marker_applied") is not False:
        reject("applied a control marker")
    if event.get("rewritten") is not False:
        reject("rewrote the request in no-marker mode")
    if event.get("request_semantics_preserved") is not True:
        reject("lacks byte-preserving request semantics proof")
    if event.get("prompt_content_preserved") is not True:
        reject("did not preserve prompt content")
    if event.get("prompt_cache_key_rotated") is True or event.get(
        "prompt_cache_key_rewritten"
    ) is not False:
        reject("changed the caller prompt cache key")
    if event.get("control_marker_phase") != "none" or event.get(
        "control_marker_changed"
    ) is not False:
        reject("has control-marker phase or mutation evidence")
    if any(
        event.get(field) is not None
        for field in (
            "control_marker_digest",
            "control_marker_location",
            "control_marker_byte_length",
            "control_marker_token_length",
            "control_marker_token_length_method",
        )
    ):
        reject("contains a control-marker field")
    if event.get("request_bytes") != event.get("forwarded_request_bytes"):
        reject("did not preserve exact request byte length")
    if not isinstance(event.get("task_payload_digest"), str) or not isinstance(
        event.get("tool_relationship_digest"), str
    ):
        reject("lacks task/tool relationship proof")
    cache = event.get("cache_control_proof")
    if not isinstance(cache, dict) or cache.get("available") is not True:
        reject("cache-control proof is missing")
        return valid
    if cache.get("prompt_cache_key_present") is not True or cache.get(
        "prompt_cache_key_digest"
    ) != event.get("prompt_cache_key_digest"):
        reject("does not prove the caller prompt cache key")
    if (
        cache.get("prompt_cache_options_mode") is not None
        or cache.get("prompt_cache_options_ttl") is not None
        or cache.get("prompt_cache_breakpoint_count") != 0
    ):
        reject("sent OAuth-unsupported cache controls")
    if cache.get("control_marker_present") is not False or cache.get(
        "suffix_marker_present"
    ) is not False:
        reject("contains a control marker")
    if any(
        cache.get(field) is not None
        for field in (
            "control_marker_digest",
            "control_marker_location",
            "control_marker_byte_length",
            "control_marker_token_length",
            "control_marker_token_length_method",
        )
    ):
        reject("contains marker metadata in cache proof")
    return valid


def _validate_record(
    record: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    trajectory = str(record.get("trajectory_id"))
    expected_turns = int(plan.get("expected_turn_count", 20))
    expected_boundaries = int(plan.get("expected_boundary_count", 19))
    for field, expected in {
        "campaign_schema_version": SCHEMA,
        "suite": SUITE,
        "condition": CONDITION,
        "expected_turn_count": expected_turns,
        "expected_boundary_count": expected_boundaries,
        "revision": plan["revision"],
    }.items():
        if record.get(field) != expected:
            _error(errors, trajectory, f"registered {field} drifted")
    if record.get("status") != "completed_official":
        _error(errors, trajectory, "trajectory did not complete fail-closed gates")
    if record.get("official_success") is not True:
        _error(errors, trajectory, "aggregate BFCL success is not true")
    if record.get("source_proof", {}).get("matches") is not True:
        _error(errors, trajectory, "official source proof is missing")
    if (
        record.get("cleanup", {}).get("complete") is not True
        or record.get("process_isolation", {}).get("complete") is not True
    ):
        _error(errors, trajectory, "cleanup/process isolation proof is incomplete")
    if record.get("residual_processes"):
        _error(errors, trajectory, "benchmark process remained after cleanup")
    result = record.get("adapter_result", {})
    if (
        result.get("all_model_traffic_route") != "cash_burst"
        or result.get("persistent_thread") is not True
    ):
        _error(errors, trajectory, "traffic did not use one persistent Cash Burst session")
    if (
        result.get("registered_turn_count") != expected_turns
        or result.get("registered_boundary_count") != expected_boundaries
        or result.get("boundary_signal_count") != expected_boundaries
    ):
        _error(errors, trajectory, "BFCL driver did not complete the registered horizon")
    registered_waits = plan.get("idle_mechanism", {}).get("boundary_wait_seconds")
    if result.get("registered_boundary_wait_seconds") != [
        float(wait) for wait in registered_waits
    ]:
        _error(errors, trajectory, "BFCL driver did not report the registered boundary waits")
    scores = result.get("task_scores")
    if not isinstance(scores, list) or [
        item.get("task_selector") for item in scores
    ] != plan["task_selectors"]:
        _error(errors, trajectory, "task score vector is missing or reordered")
    elif not all(item.get("official_success") is True for item in scores):
        _error(errors, trajectory, "one official BFCL task did not score true")

    provider_events, local_rejects = _schema15._validate_metrics(record, plan, errors)
    if sum(event.get("event_kind") == "request" for event in provider_events) < expected_turns:
        _error(errors, trajectory, f"provider foreground request count is below {expected_turns} turns")
    checkpoints = [
        event for event in provider_events if event.get("event_kind") == "checkpoint"
    ]
    if record.get("policy") == "none" and checkpoints:
        _error(errors, trajectory, "none sent a standalone checkpoint")
    if record.get("policy") == "adaptive" and len(checkpoints) != 1:
        _error(errors, trajectory, "adaptive did not expose exactly one standalone checkpoint")
    if any(
        event.get("outcome") == "native_compaction_observed"
        for event in provider_events
    ):
        _error(errors, trajectory, "native context_management outcome is forbidden")

    proof = record.get("relay_proof")
    if not isinstance(proof, dict) or proof.get("safe_for_outcomes") is not True:
        _error(errors, trajectory, "relay proof is not safe for outcomes")
        return provider_events, local_rejects, None
    if (
        proof.get("stable_prompt_proof") is not True
        or proof.get("control_marker_absent_verified") is not True
        or proof.get("no_marker_passthrough_verified") is not True
        or proof.get("prompt_cache_key_stable") is not True
    ):
        _error(errors, trajectory, "no-marker prompt/key lineage proof is incomplete")
    ledger = proof.get("ledger")
    if not isinstance(ledger, dict):
        _error(errors, trajectory, "relay ledger is missing")
        return provider_events, local_rejects, None
    if (
        ledger.get("marker_phase_mode") != "none"
        or ledger.get("no_marker_passthrough") is not True
        or ledger.get("rewrite_field") is not None
        or ledger.get("control_marker_semantics")
        != "no_marker_byte_preserving_passthrough"
        or ledger.get("control_marker_location") is not None
        or ledger.get("control_marker_phase") != "none"
        or ledger.get("control_marker_token_length_method") is not None
        or ledger.get("boundary_signals")
        != [{"sequence": i} for i in range(1, expected_boundaries + 1)]
    ):
        _error(errors, trajectory, "no-marker authenticated boundary control drifted")
    if any(
        ledger.get(field) is not False
        for field in ("retained_request_bodies", "retained_response_bodies", "retained_headers")
    ):
        _error(errors, trajectory, "relay privacy invariant is missing")
    relay_events = ledger.get("events")
    if not isinstance(relay_events, list):
        _error(errors, trajectory, "relay event ledger is missing")
        return provider_events, local_rejects, ledger
    accounted = [
        event
        for event in record.get("provider_metrics", {}).get("events", [])
        if not _schema15._is_local_reject(event)
    ]
    if len(relay_events) != len(accounted):
        _error(errors, trajectory, "relay/provider event alignment is incomplete")
    keys: set[str] = set()
    resumes: dict[int, tuple[int, dict[str, Any], dict[str, Any]]] = {}
    checkpoint_indexes: list[int] = []
    for index, (relay_event, provider_event) in enumerate(zip(relay_events, accounted)):
        if not isinstance(relay_event, dict):
            _error(errors, trajectory, f"relay event {index} is not an object")
            continue
        expected_path = (
            "/responses/compact"
            if provider_event.get("event_kind") == "checkpoint"
            else "/responses"
        )
        if (
            relay_event.get("upstream_path") != expected_path
            or relay_event.get("complete") is not True
            or int(relay_event.get("upstream_status", 0)) not in range(200, 300)
        ):
            _error(errors, trajectory, f"relay event {index} path/status drifted")
        if expected_path == "/responses/compact":
            checkpoint_indexes.append(index)
        _no_marker_event(relay_event, trajectory=trajectory, index=index, errors=errors)
        key = relay_event.get("prompt_cache_key_digest")
        if not isinstance(key, str):
            _error(errors, trajectory, f"relay event {index} lacks caller key proof")
        else:
            keys.add(key)
        if relay_event.get("classification") == "foreground_resume_after_idle":
            sequence = relay_event.get("boundary_sequence")
            if not isinstance(sequence, int) or sequence not in range(
                1, expected_boundaries + 1
            ):
                _error(errors, trajectory, f"relay event {index} has invalid boundary sequence")
            else:
                resumes[sequence] = (index, relay_event, provider_event)
    if len(keys) != 1:
        _error(errors, trajectory, "caller prompt cache key was not stable")
    if len(checkpoint_indexes) > 1:
        _error(errors, trajectory, "more than one standalone checkpoint was observed")

    waits = plan.get("idle_mechanism", {}).get("boundary_wait_seconds", [])
    observed_waits = record.get("adapter_result", {}).get("observed_idle_seconds", [])
    if not isinstance(observed_waits, list) or len(observed_waits) != expected_turns:
        _error(errors, trajectory, "driver idle observations are incomplete")
    else:
        for sequence, expected_wait in enumerate(waits, start=1):
            try:
                observed = float(observed_waits[sequence])
            except (IndexError, TypeError, ValueError):
                _error(errors, trajectory, f"boundary {sequence} idle observation is invalid")
                continue
            if observed + 0.25 < float(expected_wait):
                _error(errors, trajectory, f"boundary {sequence} did not meet registered wait")
    protocol = plan.get("temporal_idle_protocol", {})
    idle_sequence = int(protocol.get("idle_boundary_sequence", 1))
    minimum_idle = float(protocol.get("minimum_idle_seconds", 3600))
    boundary_resume = resumes.get(idle_sequence)
    if boundary_resume is None:
        _error(errors, trajectory, "one-hour boundary foreground resume is missing")
    elif isinstance(observed_waits, list):
        try:
            if float(observed_waits[idle_sequence]) + 0.25 < minimum_idle:
                _error(errors, trajectory, "one-hour boundary did not reach 3600 seconds")
        except (IndexError, TypeError, ValueError):
            _error(errors, trajectory, "one-hour boundary idle observation is invalid")

    first_foreground_index = next(
        (
            index
            for index, event in enumerate(accounted)
            if event.get("event_kind") == "request"
        ),
        None,
    )
    if record.get("policy") == "adaptive":
        if local_rejects:
            _error(errors, trajectory, "temporal policy emitted a local economic rejection")
        if len(checkpoint_indexes) != 1:
            _error(errors, trajectory, "adaptive did not expose exactly one standalone compaction")
        else:
            checkpoint_index = checkpoint_indexes[0]
            if first_foreground_index is None or checkpoint_index <= first_foreground_index:
                _error(errors, trajectory, "checkpoint preceded terminal foreground success")
            if boundary_resume is None or checkpoint_index >= boundary_resume[0]:
                _error(errors, trajectory, "checkpoint was not issued at the one-hour boundary")
            if not any(
                int(event.get("native_compaction_items_in_request", 0)) > 0
                for event in relay_events[checkpoint_index + 1 :]
            ):
                _error(errors, trajectory, "standalone compaction item was not round-tripped")
    elif checkpoint_indexes:
        _error(errors, trajectory, "none sent a standalone checkpoint")
    suffix_floor = int(protocol.get("minimum_suffix_turns", 5))
    if checkpoint_indexes:
        suffix_foregrounds = sum(
            event.get("classification", "").startswith("foreground_")
            for event in relay_events[checkpoint_indexes[0] + 1 :]
        )
        if suffix_foregrounds < suffix_floor:
            _error(errors, trajectory, "checkpoint suffix is shorter than the registered floor")
    return provider_events, local_rejects, ledger


def _pair(
    none: dict[str, Any], adaptive: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> dict[str, Any]:
    return _schema15._pair(none, adaptive, plan, errors)


def validate_run(root: Path) -> dict[str, Any]:
    errors: list[str] = []
    plan = _load(PLAN_PATH)
    campaign.verify_registration(plan, _load(SOURCE_LOCK_PATH))
    manifest_path = root / "oauth_manifest.json"
    if not manifest_path.is_file():
        return {"valid": False, "schema_version": SCHEMA, "errors": ["OAuth manifest is missing"]}
    manifest = _load(manifest_path)
    if (
        manifest.get("schema_version") != SCHEMA
        or manifest.get("plan_sha256") != campaign.sha256(PLAN_PATH)
    ):
        errors.append("OAuth manifest schema or plan hash drifted")
    records_path = root / "trajectories.jsonl"
    if not records_path.is_file():
        return {
            "valid": False,
            "schema_version": SCHEMA,
            "errors": errors + ["trajectory ledger is missing"],
        }
    records = [
        json.loads(line) for line in records_path.read_text().splitlines() if line
    ]
    plan_for_record = {
        **plan["suites"][0],
        "prices_nano_usd_per_token": plan["prices_nano_usd_per_token"],
        "idle_mechanism": plan["idle_mechanism"],
        "temporal_idle_protocol": plan["temporal_idle_protocol"],
    }
    mode = manifest.get("mode")
    repeats = [0] if mode == "smoke" else [0, 1, 2] if mode == "extension" else []
    expected = expected_trajectory_ids(plan, mode)
    if (
        {record.get("trajectory_id") for record in records} != expected
        or len(records) != len(expected)
    ):
        errors.append("trajectory membership does not match the registered smoke/extension")
    by_pair: dict[tuple[int, str], dict[str, Any]] = {}
    for record in records:
        _validate_record(record, plan_for_record, errors)
        by_pair[(int(record.get("repeat", -1)), str(record.get("policy")))] = record
    comparisons = []
    for repeat in repeats:
        none = by_pair.get((repeat, "none"))
        adaptive = by_pair.get((repeat, "adaptive"))
        if none is None or adaptive is None:
            errors.append(f"repeat {repeat}: none/adaptive pair is incomplete")
            continue
        comparisons.append(_pair(none, adaptive, plan_for_record, errors))
    for comparison in comparisons:
        repeat = comparison["repeat"]
        if not comparison["raw_provider_tokens_strictly_lower"]:
            _error(
                errors,
                f"r{repeat}",
                "matched Adaptive raw provider total is not strictly lower; raw input includes cache reads and every successful standalone checkpoint bin exactly once",
            )
        if not comparison["normalized_total_strictly_lower"]:
            _error(
                errors,
                f"r{repeat}",
                "matched Adaptive canonical normalized API-price-equivalent total is not strictly lower after all successful provider bins reconcile exactly once",
            )
    required_raw_savings_pairs = 1 if mode == "smoke" else int(
        plan["analysis"]["minimum_lower_raw_token_pairs"]
    )
    required_total_savings_pairs = 1 if mode == "smoke" else int(
        plan["analysis"]["minimum_lower_cost_pairs"]
    )
    raw_savings_pairs = sum(
        item["raw_provider_tokens_strictly_lower"] for item in comparisons
    )
    total_savings_pairs = sum(
        item["normalized_total_strictly_lower"] for item in comparisons
    )
    if raw_savings_pairs < required_raw_savings_pairs:
        errors.append(
            f"only {raw_savings_pairs}/{required_raw_savings_pairs} matched pairs have strictly lower raw provider totals"
        )
    if total_savings_pairs < required_total_savings_pairs:
        errors.append(
            f"only {total_savings_pairs}/{required_total_savings_pairs} matched pairs have strictly lower canonical normalized totals"
        )
    aggregate = {
        "raw_tokens_none": sum(item["raw_tokens_none"] for item in comparisons),
        "raw_tokens_adaptive": sum(item["raw_tokens_adaptive"] for item in comparisons),
        "normalized_total_estimate_none": sum(
            item["normalized_total_estimate_none"] for item in comparisons
        ),
        "normalized_total_estimate_adaptive": sum(
            item["normalized_total_estimate_adaptive"] for item in comparisons
        ),
    }
    valid = not errors
    if mode == "smoke" and valid and len(comparisons) == 1:
        decision = "SMOKE_PASS_OAUTH_STANDALONE"
    elif mode == "extension" and valid and len(comparisons) == 3:
        decision = "SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT"
    elif mode == "extension" and valid:
        decision = "NOT_SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT"
    else:
        decision = "INCONCLUSIVE"
    return {
        "valid": valid,
        "schema_version": SCHEMA,
        "mode": mode,
        "decision": decision,
        "trajectory_count": len(records),
        "comparisons": comparisons,
        "aggregate": aggregate,
        "economic_meaning": "Raw provider tokens include cache reads and every successful standalone checkpoint bin exactly once. Normalized API-price-equivalent totals are subscription-route estimates, not provider-charged dollars, and include every successful provider bin exactly once. These are evaluation gates only; the one-hour compaction admission remains temporal.",
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    global PLAN_PATH, SCHEMA, SUITE
    parser = argparse.ArgumentParser()
    parser.add_argument("run_root", type=Path)
    parser.add_argument("--plan", type=Path, default=PLAN_PATH)
    args = parser.parse_args(argv)
    try:
        PLAN_PATH = args.plan.resolve()
        registered = _load(PLAN_PATH)
        SCHEMA = int(registered["schema_version"])
        SUITE = str(registered["suites"][0]["name"])
        result = validate_run(args.run_root.resolve())
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        result = {"valid": False, "schema_version": SCHEMA, "errors": [str(error)]}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("valid") is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
