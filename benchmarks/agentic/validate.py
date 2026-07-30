#!/usr/bin/env python3
"""Fail-closed validation for Cash Burst official agentic campaign artifacts."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import run as campaign

ROOT = Path(__file__).resolve().parent


def load_records(path: Path) -> list[dict[str, Any]]:
    lines = path.read_text().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def validate_metrics(
    metrics: dict[str, Any],
    preregistration: dict[str, Any],
    errors: list[str],
    trajectory_id: str,
) -> None:
    if metrics.get("available") is not True:
        errors.append(f"{trajectory_id}: provider ledger unavailable")
        return
    events = metrics.get("events")
    if not isinstance(events, list) or not events:
        errors.append(f"{trajectory_id}: provider ledger is empty")
        return
    raw = sum(
        int(event["input_tokens"]) + int(event["output_tokens"]) for event in events
    )
    if raw != metrics.get("raw_total_input_plus_output_tokens"):
        errors.append(f"{trajectory_id}: raw token total double-count or drift")
    for field in (
        "post_initial_raw_total_input_plus_output_tokens",
        "post_initial_charged_cost_nano_usd",
        "post_initial_event_count",
    ):
        if not isinstance(metrics.get(field), int) or metrics[field] < 0:
            errors.append(f"{trajectory_id}: {field} is absent or invalid")
    try:
        charged = sum(
            campaign.event_cost_nano_usd(
                event, preregistration["prices_nano_usd_per_token"]
            )
            for event in events
        )
    except (KeyError, TypeError, ValueError) as error:
        errors.append(f"{trajectory_id}: charged cost invalid: {error}")
    else:
        if charged != metrics.get("charged_cost_nano_usd"):
            errors.append(f"{trajectory_id}: charged cost total drift")
    if metrics.get("complete_for_accounting") is not True:
        errors.append(f"{trajectory_id}: accounting proof gate is incomplete")


def validate_artifact_tree(
    record: dict[str, Any], run_root: Path, errors: list[str]
) -> None:
    artifact = run_root / "raw" / record["trajectory_id"]
    if not artifact.is_dir():
        errors.append(f"{record['trajectory_id']}: raw scorer artifacts missing")
        return
    expected = record.get("artifact_manifest", {})
    observed = campaign.artifact_manifest(artifact)
    if (
        expected.get("tree_sha256") != observed["tree_sha256"]
        or expected.get("file_count") != observed["file_count"]
    ):
        errors.append(f"{record['trajectory_id']}: raw artifact hash mismatch")


def successful_checkpoints(record: dict[str, Any]) -> int:
    return sum(
        event.get("event_kind") == "checkpoint" and event.get("outcome") == "success"
        for event in record.get("provider_metrics", {}).get("events", [])
    )


def validate_adaptive_pairs(
    records: list[dict[str, Any]], errors: list[str]
) -> None:
    """Apply schema-6 hard gates only when a complete paired block is present."""
    pairs: dict[tuple[str, int, str], dict[str, dict[str, Any]]] = {}
    for record in records:
        key = (record.get("suite"), record.get("repeat"), record.get("condition"))
        pairs.setdefault(key, {})[record.get("policy")] = record
    total_none = 0
    total_adaptive = 0
    complete_pair_count = 0
    for key, values in pairs.items():
        baseline, adaptive = values.get("none"), values.get("adaptive")
        if baseline is None or adaptive is None:
            continue
        complete_pair_count += 1
        if baseline.get("official_success") != adaptive.get("official_success"):
            errors.append(f"{key}: adaptive official success differs from none")
        if baseline.get("official_score") != adaptive.get("official_score"):
            errors.append(f"{key}: adaptive official score differs from none")
        total_none += int(
            baseline.get("provider_metrics", {}).get("charged_cost_nano_usd", 0)
        )
        total_adaptive += int(
            adaptive.get("provider_metrics", {}).get("charged_cost_nano_usd", 0)
        )
    # A partial pilot is still intentionally non-decisive. Cost becomes a hard
    # gate only once every registered pair has been observed.
    if complete_pair_count == 6 and total_adaptive >= total_none:
        errors.append("adaptive aggregate provider-charged cost is not lower than none")


def validate_explicit_boundary(
    relay: dict[str, Any], result: dict[str, Any], expected_boundaries: int,
    errors: list[str], trajectory_id: str,
) -> None:
    expected_sequences = list(range(1, expected_boundaries + 1))
    if relay.get("boundary_signal_count") != expected_boundaries:
        errors.append(f"{trajectory_id}: boundary signal count drift")
    if relay.get("boundary_sequences") != expected_sequences:
        errors.append(f"{trajectory_id}: boundary signals are malformed or replayed")
    if relay.get("after_idle_boundary_sequences") != expected_sequences:
        errors.append(f"{trajectory_id}: after-idle resume lacks exact boundary")
    if relay.get("unsignaled_after_idle_count") != 0:
        errors.append(f"{trajectory_id}: unsignaled after-idle classification")
    if result.get("boundary_signal_count") != expected_boundaries:
        errors.append(f"{trajectory_id}: BFCL driver boundary count drift")


def main(run_root: Path) -> int:
    errors: list[str] = []
    preregistration = json.loads((ROOT / "preregistration.json").read_text())
    source_lock = json.loads((ROOT / "official_sources.lock.json").read_text())
    campaign.verify_registration(preregistration, source_lock)
    plan = campaign.registered_plan(preregistration)
    registered = {item["trajectory_id"]: item for item in plan}
    provenance = json.loads((run_root / "provenance.json").read_text())
    aggregate = json.loads((run_root / "aggregate.json").read_text())
    records = load_records(run_root / "trajectories.jsonl")

    if provenance.get("preregistration_sha256") != campaign.sha256(
        ROOT / "preregistration.json"
    ):
        errors.append("preregistration changed after campaign start")
    if provenance.get("source_lock_sha256") != campaign.sha256(
        ROOT / "official_sources.lock.json"
    ):
        errors.append("official source lock changed after campaign start")
    selected = provenance.get("selected_trajectory_ids")
    if not isinstance(selected, list) or len(selected) != len(set(selected)):
        errors.append("selected trajectory ids are absent or duplicated")
        selected = []
    if len(records) != len(selected):
        errors.append("trajectory ledger count differs from selected plan")
    ids = [record.get("trajectory_id") for record in records]
    if ids != selected:
        errors.append("trajectory ledger order or membership differs from provenance")
    for trajectory_id in ids:
        if trajectory_id not in registered:
            errors.append(f"unregistered trajectory: {trajectory_id}")
    if provenance.get("registered_trajectory_count") != len(plan):
        errors.append("registered trajectory count drifted")

    execute = provenance.get("execute") is True
    if execute:
        for name in ("cash_burst_binary", "codex_binary"):
            identity = provenance.get(name, {})
            if (
                identity.get("available") is not True
                or identity.get("version_returncode") != 0
                or not isinstance(identity.get("sha256"), str)
                or len(identity["sha256"]) != 64
            ):
                errors.append(f"{name} runtime identity is incomplete")
    for record in records:
        trajectory_id = str(record.get("trajectory_id"))
        expected = registered.get(trajectory_id)
        if expected is None:
            continue
        for field in (
            "suite",
            "repeat",
            "seed",
            "condition",
            "policy",
            "revision",
            "task_selector",
            "official_scorer",
        ):
            if record.get(field) != expected[field]:
                errors.append(f"{trajectory_id}: registered {field} drift")
        if record["idle_mechanism"] != preregistration["idle_mechanism"]:
            errors.append(f"{trajectory_id}: idle mechanism drift")
        if not execute:
            if (
                record.get("status") != "registered_not_executed"
                or record.get("official_success") is not None
            ):
                errors.append(f"{trajectory_id}: plan-only record contains an outcome")
            continue
        if not campaign.record_complete(record):
            errors.append(f"{trajectory_id}: fail-closed proof gates did not complete")
        if not isinstance(record.get("official_success"), bool):
            errors.append(f"{trajectory_id}: official scorer result missing")
        if record.get("source_proof", {}).get("matches") is not True:
            errors.append(f"{trajectory_id}: pinned source proof missing")
        if record.get("cleanup", {}).get("complete") is not True:
            errors.append(f"{trajectory_id}: supported cleanup incomplete")
        if record.get("residual_processes"):
            errors.append(
                f"{trajectory_id}: benchmark processes remained after cleanup"
            )
        if (
            record["suite"] == "terminal_bench_harbor"
            and record.get("harbor_container_cleanup", {}).get("complete") is not True
        ):
            errors.append(f"{trajectory_id}: Harbor containers remained after cleanup")
        if record["suite"].startswith("bfcl_v4_multi_turn_"):
            result = record.get("adapter_result", {})
            if (
                result.get("task_selector") != expected["task_selector"]
                or result.get("provider_turn_count", 0) < expected["expected_turn_count"]
                or len(result.get("observed_idle_seconds", []))
                != expected["expected_turn_count"]
            ):
                errors.append(f"{trajectory_id}: registered BFCL single-thread invariant missing")
        validate_metrics(
            record.get("provider_metrics", {}),
            preregistration,
            errors,
            trajectory_id,
        )
        if record["condition"] == "forced_cache_burst":
            relay = record.get("relay_proof", {})
            keep_warm = record["policy"] == "keep_warm"
            if relay.get("safe_for_outcomes") is not True:
                errors.append(f"{trajectory_id}: forced-burst relay proof incomplete")
            if (
                not keep_warm
                and relay.get("provider_cache_burst_verified") is not True
            ):
                errors.append(
                    f"{trajectory_id}: provider counters did not verify a cache burst"
                )
            if (
                keep_warm
                and relay.get("provider_cache_retention_verified") is not True
            ):
                errors.append(
                    f"{trajectory_id}: provider counters did not verify retained cache"
                )
            ledger = relay.get("ledger", {})
            if record["suite"].startswith("bfcl_v4_multi_turn_"):
                expected_boundaries = preregistration["explicit_boundary_control"][
                    "expected_signals"
                ][record["suite"]]
                validate_explicit_boundary(
                    relay, result, expected_boundaries, errors, trajectory_id
                )
            if (
                ledger.get("retained_request_bodies") is not False
                or ledger.get("retained_response_bodies") is not False
                or ledger.get("retained_headers") is not False
            ):
                errors.append(f"{trajectory_id}: relay privacy invariant missing")
            for event in ledger.get("events", []):
                classification = event.get("classification")
                if event.get("control_marker_applied") is not True:
                    errors.append(
                        f"{trajectory_id}: relay omitted the controlled prompt marker"
                    )
                if (
                    classification
                    in {
                        "background_checkpoint",
                        "background_keep_warm",
                    }
                    and event.get("rewritten") is not False
                ):
                    errors.append(
                        f"{trajectory_id}: relay rotated a background request"
                    )
                if (
                    classification == "foreground_resume_after_idle"
                    and event.get("rewritten") is not (not keep_warm)
                ):
                    errors.append(
                        f"{trajectory_id}: relay failed to force the idle resume"
                    )
            if keep_warm:
                observations = relay.get("retained_cache_observations", [])
                if not observations or any(
                    observation.get("retained_session_cache_growth_tokens", 0) <= 0
                    for observation in observations
                ):
                    errors.append(
                        f"{trajectory_id}: keep-warm resumes did not retain session cache"
                    )
            else:
                observations = relay.get("forced_cache_observations", [])
                if not observations or any(
                    observation.get("retained_session_cache_growth_tokens") != 0
                    for observation in observations
                ):
                    errors.append(
                        f"{trajectory_id}: controlled resumes retained session cache growth"
                    )
        validate_artifact_tree(record, run_root, errors)
        if record["policy"] == "adaptive":
            bounds = preregistration["adaptive_checkpoint_bounds"][record["suite"]]
            observed = successful_checkpoints(record)
            exact = bounds.get("successful_checkpoints")
            maximum = bounds.get("successful_checkpoints_at_most")
            if exact is not None and observed != exact:
                errors.append(f"{trajectory_id}: adaptive checkpoint count is not {exact}")
            if maximum is not None and observed > maximum:
                errors.append(f"{trajectory_id}: adaptive checkpoint count exceeds {maximum}")

    full_campaign = bool(
        execute
        and len(records) == preregistration["registered_trajectory_count"]
        and set(ids) == set(registered)
        and provenance.get("full_campaign") is True
    )
    recomputed = campaign.analyze(records, preregistration, full_campaign=full_campaign)
    for field in (
        "trajectory_count",
        "completed_official_trajectories",
        "incomplete_trajectories",
        "policy_totals",
        "comparisons",
        "decision",
    ):
        if aggregate.get(field) != recomputed[field]:
            errors.append(f"aggregate {field} differs from deterministic recomputation")
    if aggregate.get("full_campaign") is not full_campaign:
        errors.append("aggregate full_campaign flag is incorrect")
    if not full_campaign and not aggregate.get("decision", "").startswith(
        "INCONCLUSIVE"
    ):
        errors.append("partial campaign made a decision")
    decision_words = aggregate.get("decision", "").lower()
    if "optimal" in decision_words or "proven" in decision_words:
        errors.append("decision exceeds the preregistered claim language")
    if full_campaign:
        expected_pairs = preregistration["analysis"][
            "required_complete_pairs_per_condition_policy"
        ]
        for comparison in aggregate.get("comparisons", []):
            if comparison.get("complete_pairs") != expected_pairs:
                errors.append(
                    f"{comparison.get('condition')}:{comparison.get('policy')}: "
                    "paired blocks incomplete"
                )
            if "paired_interval" not in comparison:
                errors.append(
                    f"{comparison.get('condition')}:{comparison.get('policy')}: "
                    "paired interval missing"
                )
        validate_adaptive_pairs(records, errors)
    if errors:
        print(
            json.dumps(
                {
                    "valid": False,
                    "error_count": len(errors),
                    "errors": errors,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    print(
        json.dumps(
            {
                "valid": True,
                "execute": execute,
                "full_campaign": full_campaign,
                "trajectories": len(records),
                "completed": aggregate["completed_official_trajectories"],
                "decision": aggregate["decision"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(f"usage: {Path(sys.argv[0]).name} RUN_DIRECTORY")
    raise SystemExit(main(Path(sys.argv[1]).resolve()))
