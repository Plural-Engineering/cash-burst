#!/usr/bin/env python3
"""Preregistered repeated paired BFCL long-horizon campaign.

The V2 ``long_horizon.py`` runner remains the single-arm execution and
artifact implementation.  This module supplies only the fixed six-block
schedule, fail-closed block accounting, and exact paired inference layered on
top of it.  Its default command is a read-only registration/schedule preview;
provider calls require ``--execute``.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import long_horizon  # noqa: E402


PREREG = HERE / "preregistration.long_horizon_repeated.json"
SOURCE_LOCK = HERE / "official_sources.lock.json"
POLICIES = ("none", "adaptive")
TASKS = tuple(long_horizon.TASKS)
MAX_BLOCKS = 6
MIN_COMPLETE_BLOCKS = 4
ALPHA = 0.10
SAFE_ID = long_horizon.campaign.SAFE_ID
REQUIRED_PROOF_GATES = frozenset(
    {
        "official_tasks",
        "source",
        "metrics",
        "traffic_counted",
        "cleanup",
        "process_isolation",
        "relay",
        "heartbeat",
        "no_early_exit",
        "compaction",
    }
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"unable to read JSON artifact {path}: {error}") from error


def _require_equal(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise ValueError(f"repeated registration {label} drifted")


def load_registration() -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and verify the immutable repeated registration and source lock."""

    prereg = _load_json(PREREG)
    if not isinstance(prereg, dict):
        raise ValueError("repeated registration must contain an object")
    base, source_lock = long_horizon.load_registration()
    _require_equal(prereg.get("schema_version"), 3, "schema_version")
    _require_equal(prereg.get("supersedes"), long_horizon.PREREG.name, "supersedes")
    _require_equal(
        prereg.get("supersedes_sha256"), _sha256(long_horizon.PREREG), "supersedes_sha256"
    )
    _require_equal(prereg.get("registered_before_outcomes"), True, "registered_before_outcomes")
    _require_equal(prereg.get("policies"), list(POLICIES), "policies")
    _require_equal(prereg.get("conditions"), ["forced_cache_burst"], "conditions")
    _require_equal(prereg.get("model"), base.get("model"), "model")
    _require_equal(prereg.get("task_selectors"), list(TASKS), "task_selectors")
    _require_equal(prereg.get("expected_turn_count"), base.get("expected_turn_count"), "expected_turn_count")
    _require_equal(
        prereg.get("expected_boundary_count"), base.get("expected_boundary_count"), "expected_boundary_count"
    )
    _require_equal(prereg.get("idle_mechanism"), base.get("idle_mechanism"), "idle_mechanism")
    _require_equal(prereg.get("official"), base.get("official"), "official")
    _require_equal(
        prereg.get("prices_nano_usd_per_token"), base.get("prices_nano_usd_per_token"), "prices_nano_usd_per_token"
    )

    labels = prereg.get("block_labels")
    expected_labels = [f"block-{index:02d}" for index in range(1, MAX_BLOCKS + 1)]
    _require_equal(labels, expected_labels, "block_labels")
    _require_equal(prereg.get("max_blocks"), MAX_BLOCKS, "max_blocks")
    _require_equal(prereg.get("minimum_complete_blocks"), MIN_COMPLETE_BLOCKS, "minimum_complete_blocks")
    _require_equal(prereg.get("repetitions"), MAX_BLOCKS, "repetitions")
    _require_equal(prereg.get("registered_block_count"), MAX_BLOCKS, "registered_block_count")
    _require_equal(
        prereg.get("registered_trajectory_count"), MAX_BLOCKS * len(POLICIES), "registered_trajectory_count"
    )

    arm_orders = prereg.get("arm_order_by_block")
    expected_arm_orders = [
        list(POLICIES) if index % 2 == 0 else list(reversed(POLICIES))
        for index in range(MAX_BLOCKS)
    ]
    _require_equal(arm_orders, expected_arm_orders, "arm_order_by_block")

    task_orders = prereg.get("task_order_by_block")
    if not isinstance(task_orders, list) or len(task_orders) != MAX_BLOCKS:
        raise ValueError("task_order_by_block must contain six orders")
    expected_task_orders = [
        list(TASKS[index % len(TASKS) :]) + list(TASKS[: index % len(TASKS)])
        for index in range(MAX_BLOCKS)
    ]
    _require_equal(task_orders, expected_task_orders, "task_order_by_block")
    _require_equal(
        prereg.get("seed_labels_by_block"), labels, "seed_labels_by_block"
    )
    _require_equal(prereg.get("seeds"), labels, "seeds")
    analysis = prereg.get("analysis")
    if not isinstance(analysis, dict):
        raise ValueError("repeated analysis registration is missing")
    _require_equal(analysis.get("minimum_complete_blocks"), MIN_COMPLETE_BLOCKS, "analysis.minimum_complete_blocks")
    _require_equal(analysis.get("maximum_blocks"), MAX_BLOCKS, "analysis.maximum_blocks")
    _require_equal(analysis.get("confidence_level"), 0.9, "analysis.confidence_level")
    _require_equal(analysis.get("alpha"), ALPHA, "analysis.alpha")

    source = next(
        (item for item in source_lock.get("sources", []) if item.get("suite") == "bfcl_v4_multi_turn"),
        None,
    )
    if source is None:
        raise ValueError("BFCL source lock is missing")
    if (source.get("url"), source.get("commit"), source.get("release")) != (
        prereg["official"]["repository"],
        prereg["official"]["revision"],
        prereg["official"]["release"],
    ):
        raise ValueError("BFCL source lock does not match repeated registration")
    registered_tasks = source.get("registered_tasks", {})
    if any(task not in registered_tasks for task in TASKS):
        raise ValueError("source lock is missing one or more repeated BFCL tasks")
    return prereg, source_lock


def build_schedule(
    prereg: dict[str, Any], source_lock: dict[str, Any]
) -> list[dict[str, Any]]:
    """Return the deterministic six-block schedule and both arm plans."""

    labels = prereg["block_labels"]
    task_orders = prereg["task_order_by_block"]
    arm_orders = prereg["arm_order_by_block"]
    seeds = prereg["seed_labels_by_block"]
    schedule: list[dict[str, Any]] = []
    for index, block_id in enumerate(labels):
        task_order = list(task_orders[index])
        arm_order = list(arm_orders[index])
        seed_label = seeds[index]
        plans: dict[str, dict[str, Any]] = {}
        for policy in POLICIES:
            trajectory_id = (
                "bfcl_v4_multi_turn_long_horizon.repeated."
                f"{block_id}.forced_cache_burst.{policy}"
            )
            plan = long_horizon.build_plan(
                prereg,
                policy,
                source_lock,
                task_selectors=task_order,
                seed=seed_label,
                trajectory_id=trajectory_id,
            )
            plan.update(
                {
                    "block_id": block_id,
                    "block_index": index,
                    "seed_label": seed_label,
                    "seed_wired": False,
                    "arm_order": arm_order,
                }
            )
            plans[policy] = plan
        schedule.append(
            {
                "block_id": block_id,
                "block_index": index,
                "arm_order": arm_order,
                "task_selectors": task_order,
                "seed_label": seed_label,
                "seed_wired": False,
                "plans": plans,
            }
        )
    return schedule


def dry_run() -> dict[str, Any]:
    prereg, source_lock = load_registration()
    schedule = build_schedule(prereg, source_lock)
    freshness = long_horizon.campaign.binary_freshness(long_horizon.REPO, long_horizon.BIN)
    processes = long_horizon.campaign.process_snapshot()
    return {
        "status": "registered_repeated_dry_run",
        "schema_version": prereg["schema_version"],
        "preregistration_sha256": _sha256(PREREG),
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "max_blocks": prereg["max_blocks"],
        "minimum_complete_blocks": prereg["minimum_complete_blocks"],
        "schedule": [
            {
                key: block[key]
                for key in ("block_id", "block_index", "arm_order", "task_selectors", "seed_label", "seed_wired")
            }
            for block in schedule
        ],
        "binary_freshness": freshness,
        "matching_processes": long_horizon.campaign.exact_campaign_processes(processes),
        "runnable": bool(
            freshness.get("fresh")
            and long_horizon.campaign.process_snapshot_available(processes)
            and not long_horizon.campaign.exact_campaign_processes(processes)
        ),
    }


def _failure_arm(plan: dict[str, Any], error: BaseException) -> dict[str, Any]:
    return {
        **plan,
        "status": "incomplete_exception",
        "official_success": None,
        "task_scores": None,
        "blocker": f"{type(error).__name__}: {long_horizon.campaign.scrub(str(error))}",
        "proof_gates": {"exception": False},
    }


def _decorate_arm(
    record: dict[str, Any], block: dict[str, Any], policy: str
) -> dict[str, Any]:
    decorated = dict(record)
    decorated.setdefault("block_id", block["block_id"])
    decorated.setdefault("block_index", block["block_index"])
    decorated.setdefault("seed_label", block["seed_label"])
    decorated.setdefault("seed_wired", False)
    decorated.setdefault("arm_order", list(block["arm_order"]))
    decorated.setdefault("policy", policy)
    decorated.setdefault("task_selectors", list(block["task_selectors"]))
    return decorated


def _arm_complete(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    gates = record.get("proof_gates")
    return bool(
        record.get("status") == "completed_official"
        and isinstance(record.get("official_success"), bool)
        and isinstance(record.get("task_scores"), list)
        and isinstance(gates, dict)
        and REQUIRED_PROOF_GATES <= set(gates)
        and all(value is True for value in gates.values())
    )


def _official_score_vector(
    record: dict[str, Any], expected_selectors: list[str]
) -> list[tuple[str, Any, bool]] | None:
    scores = record.get("task_scores")
    if not isinstance(scores, list) or len(scores) != len(expected_selectors):
        return None
    vector: list[tuple[str, Any, bool]] = []
    for index, item in enumerate(scores):
        if not isinstance(item, dict) or not isinstance(item.get("official_success"), bool):
            return None
        selector = item.get("task_selector", expected_selectors[index])
        if selector != expected_selectors[index]:
            return None
        score = item.get("official_score")
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not math.isfinite(float(score))
        ):
            return None
        vector.append((selector, score, item["official_success"]))
    return vector


def _positive_metric(record: dict[str, Any], key: str) -> int | None:
    metrics = record.get("provider_metrics")
    if not isinstance(metrics, dict):
        return None
    value = metrics.get(key)
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _normalize_blocks(value: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Normalize block records or flat arm records while retaining failures."""

    errors: list[str] = []
    if isinstance(value, dict):
        value = value.get("blocks", value.get("records", []))
    if not isinstance(value, list):
        return [], ["campaign records must be a list"]
    if not value:
        return [], []
    if all(isinstance(item, dict) and isinstance(item.get("arms"), dict) for item in value):
        blocks = [dict(item) for item in value]
    else:
        grouped: dict[str, dict[str, Any]] = {}
        for index, record in enumerate(value):
            if not isinstance(record, dict):
                errors.append(f"record {index} is not an object")
                continue
            block_id = record.get("block_id")
            policy = record.get("policy")
            if not isinstance(block_id, str) or not isinstance(policy, str):
                errors.append(f"record {index} lacks block_id or policy")
                continue
            block = grouped.setdefault(
                block_id,
                {
                    "block_id": block_id,
                    "block_index": record.get("block_index"),
                    "arm_order": record.get("arm_order"),
                    "task_selectors": record.get("task_selectors"),
                    "seed_label": record.get("seed_label"),
                    "arms": {},
                },
            )
            if policy in block["arms"]:
                errors.append(f"{block_id}: duplicate {policy} arm")
            else:
                block["arms"][policy] = record
        blocks = list(grouped.values())
    return blocks, errors


def _schedule_lookup(
    prereg: dict[str, Any], source_lock: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    return {block["block_id"]: block for block in build_schedule(prereg, source_lock)}


def exact_one_sided_sign_test(
    values: list[float], *, alpha: float = ALPHA
) -> dict[str, Any]:
    """Exact lower-tail paired sign inference for log ratios."""

    finite: list[float] = []
    for value in values:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(parsed):
            finite.append(parsed)
    nonzero = [value for value in finite if value != 0.0]
    n = len(nonzero)
    negative = sum(value < 0 for value in nonzero)
    if n:
        tail = sum(math.comb(n, k) for k in range(negative, n + 1))
        p_value = tail / (2**n)
    else:
        p_value = 1.0
    return {
        "method": "exact one-sided paired sign test",
        "alternative": "log ratio < 0",
        "n": n,
        "n_zero": len(finite) - n,
        "negative_count": negative,
        "positive_count": n - negative,
        "p_value": p_value,
        "alpha": alpha,
        "reject_at_alpha": bool(n and p_value <= alpha),
        "valid_for_90_percent": bool(n >= MIN_COMPLETE_BLOCKS),
    }


def exact_one_sided_paired_randomization(
    values: list[float], *, alpha: float = ALPHA
) -> dict[str, Any]:
    """Enumerate all paired sign flips for a lower-tail randomization test."""

    finite: list[float] = []
    for value in values:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(parsed):
            finite.append(parsed)
    absolute = [abs(value) for value in finite]
    observed = sum(finite)
    statistics = [
        sum(sign * magnitude for sign, magnitude in zip(signs, absolute, strict=True))
        for signs in itertools.product((-1.0, 1.0), repeat=len(absolute))
    ]
    count = sum(statistic <= observed + 1e-12 for statistic in statistics)
    denominator = len(statistics)
    p_value = count / denominator if denominator else 1.0
    return {
        "method": "exact one-sided paired randomization over block log ratios",
        "alternative": "log ratio < 0",
        "n": len(finite),
        "observed_sum": observed,
        "observed_mean": observed / len(finite) if finite else None,
        "enumerated_assignments": denominator,
        "p_value": p_value,
        "alpha": alpha,
        "reject_at_alpha": bool(finite and p_value <= alpha),
        "valid_for_90_percent": bool(len(finite) >= MIN_COMPLETE_BLOCKS),
    }


# Short aliases make the statistic easy to discover for artifact reviewers.
paired_sign_test = exact_one_sided_sign_test
paired_randomization_test = exact_one_sided_paired_randomization


def _inference(values: list[float], *, alpha: float, minimum: int) -> dict[str, Any]:
    sign = exact_one_sided_sign_test(values, alpha=alpha)
    randomization = exact_one_sided_paired_randomization(values, alpha=alpha)
    mean_log = (
        sum(values) / len(values)
        if values
        else None
    )
    return {
        "block_log_ratios": list(values),
        "n": len(values),
        "mean_log_ratio": mean_log,
        "geometric_mean_ratio": math.exp(mean_log) if mean_log is not None else None,
        "sign_test": sign,
        "paired_randomization": randomization,
        "statistical_support": bool(
            len(values) >= minimum
            and mean_log is not None
            and mean_log < 0
            and sign["p_value"] <= alpha
            and randomization["p_value"] <= alpha
        ),
    }


def _pair_details(
    block: dict[str, Any], expected: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    block_id = block.get("block_id")
    if block_id != expected["block_id"]:
        errors.append(f"{block_id}: block_id is not preregistered")
    arms = block.get("arms")
    if not isinstance(arms, dict):
        return None, [*errors, f"{block_id}: arms are missing"]
    expected_order = expected["arm_order"]
    if block.get("arm_order") != expected_order:
        errors.append(f"{block_id}: arm order drifted")
    block_tasks = block.get("task_selectors")
    if block_tasks != expected["task_selectors"]:
        errors.append(f"{block_id}: task order drifted")
    if block.get("seed_label") != expected["seed_label"]:
        errors.append(f"{block_id}: seed label drifted")
    baseline = arms.get("none")
    adaptive = arms.get("adaptive")
    if baseline is None or adaptive is None:
        return None, [*errors, f"{block_id}: paired arm is missing"]
    for policy, record in (("none", baseline), ("adaptive", adaptive)):
        if not _arm_complete(record):
            errors.append(f"{block_id}:{policy}: incomplete proof gates")
        if record.get("task_selectors") != expected["task_selectors"]:
            errors.append(f"{block_id}:{policy}: task order drifted")
        if record.get("seed_label") != expected["seed_label"]:
            errors.append(f"{block_id}:{policy}: seed label drifted")
        if record.get("seed_wired") is not False:
            errors.append(f"{block_id}:{policy}: seed wiring was not registered")
        if record.get("policy", policy) != policy:
            errors.append(f"{block_id}:{policy}: policy identity drifted")
    baseline_vector = _official_score_vector(baseline, expected["task_selectors"])
    adaptive_vector = _official_score_vector(adaptive, expected["task_selectors"])
    if baseline_vector is None or adaptive_vector is None:
        errors.append(f"{block_id}: exact official task-score vector is missing")
    score_equal = baseline_vector is not None and baseline_vector == adaptive_vector
    no_regression = bool(
        baseline_vector is not None
        and adaptive_vector is not None
        and all(
            isinstance(base[1], (int, float))
            and isinstance(adapt[1], (int, float))
            and adapt[1] >= base[1]
            for base, adapt in zip(baseline_vector, adaptive_vector, strict=True)
        )
    )
    if not score_equal:
        errors.append(f"{block_id}: adaptive official score vector differs")
    if not no_regression:
        errors.append(f"{block_id}: adaptive official score regressed")
    base_cost = _positive_metric(baseline, "charged_cost_nano_usd")
    adaptive_cost = _positive_metric(adaptive, "charged_cost_nano_usd")
    base_tokens = _positive_metric(baseline, "raw_total_input_plus_output_tokens")
    adaptive_tokens = _positive_metric(adaptive, "raw_total_input_plus_output_tokens")
    if None in (base_cost, adaptive_cost, base_tokens, adaptive_tokens):
        errors.append(f"{block_id}: positive provider denominators are missing")
        return None, errors
    assert base_cost is not None and adaptive_cost is not None
    assert base_tokens is not None and adaptive_tokens is not None
    cost_ratio = adaptive_cost / base_cost
    token_ratio = adaptive_tokens / base_tokens
    return {
        "block_id": block_id,
        "task_selectors": list(expected["task_selectors"]),
        "arm_order": list(expected_order),
        "score_vector_equal": score_equal,
        "no_adaptive_regression": no_regression,
        "none": {
            "charged_cost_nano_usd": base_cost,
            "raw_total_input_plus_output_tokens": base_tokens,
            "official_score_vector": baseline_vector,
        },
        "adaptive": {
            "charged_cost_nano_usd": adaptive_cost,
            "raw_total_input_plus_output_tokens": adaptive_tokens,
            "official_score_vector": adaptive_vector,
        },
        "charged_cost_ratio": cost_ratio,
        "raw_token_ratio": token_ratio,
        "charged_cost_log_ratio": math.log(cost_ratio),
        "raw_token_log_ratio": math.log(token_ratio),
    }, errors


def analyze(
    records: Any,
    prereg: dict[str, Any] | None = None,
    *,
    source_lock: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze all attempts, preserving incomplete blocks in the result."""

    if prereg is None or source_lock is None:
        loaded_prereg, loaded_source = load_registration()
        prereg = loaded_prereg if prereg is None else prereg
        source_lock = loaded_source if source_lock is None else source_lock
    schedule = _schedule_lookup(prereg, source_lock)
    blocks, normalize_errors = _normalize_blocks(records)
    seen: set[str] = set()
    details: list[dict[str, Any]] = []
    pair_errors: list[str] = list(normalize_errors)
    incomplete_ids: list[str] = []
    for block in blocks:
        block_id = block.get("block_id")
        if not isinstance(block_id, str) or block_id not in schedule:
            pair_errors.append(f"{block_id}: unknown block id")
            incomplete_ids.append(str(block_id))
            continue
        if block_id in seen:
            pair_errors.append(f"{block_id}: duplicate block id")
            incomplete_ids.append(block_id)
            continue
        seen.add(block_id)
        detail, errors = _pair_details(block, schedule[block_id])
        if errors:
            pair_errors.extend(errors)
        if detail is None or errors:
            incomplete_ids.append(block_id)
        else:
            details.append(detail)
    missing_ids = [block_id for block_id in schedule if block_id not in seen]
    if missing_ids:
        pair_errors.extend(f"{block_id}: block attempt is missing" for block_id in missing_ids)
        incomplete_ids.extend(missing_ids)
    # Deterministic schedule order, not input order, makes the aggregate easy
    # to audit and prevents an accidental cherry-pick from changing inference.
    details.sort(key=lambda item: schedule[item["block_id"]]["block_index"])
    cost_logs = [detail["charged_cost_log_ratio"] for detail in details]
    token_logs = [detail["raw_token_log_ratio"] for detail in details]
    analysis = prereg["analysis"]
    cost_inference = _inference(
        cost_logs,
        alpha=float(analysis["alpha"]),
        minimum=int(analysis["minimum_complete_blocks"]),
    )
    token_inference = _inference(
        token_logs,
        alpha=float(analysis["alpha"]),
        minimum=int(analysis["minimum_complete_blocks"]),
    )
    attempted_count = len(blocks)
    complete_count = len(details)
    malformed = bool(pair_errors)
    if attempted_count < MAX_BLOCKS:
        decision = "INCONCLUSIVE_CONTINUE_TO_6"
    elif complete_count < MIN_COMPLETE_BLOCKS:
        decision = "INCONCLUSIVE_MINIMUM_COMPLETE_BLOCKS_NOT_MET"
    elif malformed or incomplete_ids:
        decision = "INCONCLUSIVE_INCOMPLETE_ATTEMPTS_NOT_CHERRY_PICKED"
    elif cost_inference["statistical_support"] and token_inference["statistical_support"]:
        decision = "SUPPORTED_FOR_REGISTERED_REPEATED_CAMPAIGN"
    else:
        decision = "NOT_SUPPORTED_FOR_REGISTERED_REPEATED_CAMPAIGN"
    return {
        "schema_version": prereg["schema_version"],
        "max_blocks": MAX_BLOCKS,
        "minimum_complete_blocks": MIN_COMPLETE_BLOCKS,
        "attempted_blocks": attempted_count,
        "complete_paired_blocks": complete_count,
        "incomplete_block_ids": sorted(set(incomplete_ids), key=str),
        "complete_block_ids": [detail["block_id"] for detail in details],
        "pair_errors": pair_errors,
        "pair_details": details,
        "block_log_ratios": {
            "charged_cost": cost_logs,
            "raw_tokens": token_logs,
        },
        "charged_cost_estimator": cost_inference,
        "raw_token_estimator": token_inference,
        "exact_one_sided_90_percent": {
            "alpha": float(analysis["alpha"]),
            "minimum_complete_blocks": MIN_COMPLETE_BLOCKS,
            "charged_cost": cost_inference,
            "raw_tokens": token_inference,
        },
        "decision": decision,
        "continue_to_6": attempted_count < MAX_BLOCKS,
        "statistical_support_available": complete_count >= MIN_COMPLETE_BLOCKS,
    }


def _write_block(path: Path, value: dict[str, Any]) -> None:
    long_horizon.campaign.dump(path, value)


def _execute_one_block(
    block: dict[str, Any],
    *,
    output: Path,
    prereg: dict[str, Any],
    process_baseline: list[str],
) -> dict[str, Any]:
    block_root = output / "blocks" / block["block_id"]
    block_root.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {
        key: block[key]
        for key in ("block_id", "block_index", "arm_order", "task_selectors", "seed_label", "seed_wired")
    }
    result["status"] = "in_progress"
    result["arms"] = {}
    _write_block(block_root / "block.json", result)
    for policy in block["arm_order"]:
        plan = block["plans"][policy]
        try:
            record = long_horizon.execute_arm(
                plan,
                output=block_root,
                prereg=prereg,
                process_baseline=process_baseline,
                registration_path=PREREG,
            )
        except Exception as error:  # noqa: BLE001 - retain failed attempts
            record = _failure_arm(plan, error)
        result["arms"][policy] = _decorate_arm(record, block, policy)
        _write_block(block_root / "block.json", result)
    summary = analyze([result], prereg)
    result["status"] = (
        "complete_pair" if summary["complete_paired_blocks"] == 1 else "incomplete_pair"
    )
    result["pair_errors"] = summary["pair_errors"]
    _write_block(block_root / "block.json", result)
    return result


def _aggregate(
    prereg: dict[str, Any],
    run_id: str,
    blocks: list[dict[str, Any]],
    *,
    source_lock: dict[str, Any],
    finalization: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary = analyze(blocks, prereg, source_lock=source_lock)
    records = [
        block["arms"][policy]
        for block in blocks
        for policy in block.get("arm_order", list(POLICIES))
        if isinstance(block.get("arms"), dict) and policy in block["arms"]
    ]
    aggregate: dict[str, Any] = {
        "schema_version": prereg["schema_version"],
        "run_id": run_id,
        "preregistration_sha256": _sha256(PREREG),
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "registered_block_count": MAX_BLOCKS,
        "registered_trajectory_count": MAX_BLOCKS * len(POLICIES),
        "blocks": blocks,
        "records": records,
        **summary,
    }
    if finalization is not None:
        aggregate["finalization"] = finalization
    return aggregate


def execute(run_id: str) -> dict[str, Any]:
    """Execute all six preregistered blocks, retaining every attempt."""

    prereg, source_lock = load_registration()
    if not isinstance(run_id, str) or SAFE_ID.fullmatch(run_id) is None:
        raise ValueError("run id contains unsupported characters")
    output = HERE / "results" / run_id
    if output.exists():
        raise ValueError(f"refusing to overwrite {output}")
    freshness = long_horizon.campaign.binary_freshness(long_horizon.REPO, long_horizon.BIN)
    if not freshness.get("fresh"):
        raise RuntimeError(f"binary freshness preflight failed: {freshness.get('blocker')}")
    baseline = long_horizon.campaign.process_snapshot()
    schedule = build_schedule(prereg, source_lock)
    output.mkdir(parents=True)
    blocks: list[dict[str, Any]] = []
    for block in schedule:
        result = _execute_one_block(
            block,
            output=output,
            prereg=prereg,
            process_baseline=baseline,
        )
        blocks.append(result)
        # A durable progress artifact makes a stopped campaign auditable while
        # leaving the sealed aggregate untouched until all fixed blocks finish.
        _write_block(
            output / "aggregate.partial.json",
            _aggregate(prereg, run_id, blocks, source_lock=source_lock),
        )
    aggregate = _aggregate(prereg, run_id, blocks, source_lock=source_lock)
    _write_block(output / "aggregate.json", aggregate)
    return aggregate


def _missing_block(block: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        key: block[key]
        for key in ("block_id", "block_index", "arm_order", "task_selectors", "seed_label", "seed_wired")
    } | {
        "status": "incomplete_missing_artifacts",
        "arms": {
            policy: _failure_arm(block["plans"][policy], ValueError(reason))
            for policy in POLICIES
        },
        "pair_errors": [f"{block['block_id']}: {reason}"],
    }


def _rebuild_block(
    block: dict[str, Any], *, output: Path, prereg: dict[str, Any]
) -> dict[str, Any]:
    block_root = output / "blocks" / block["block_id"]
    block_path = block_root / "block.json"
    persisted: dict[str, Any] | None = None
    if block_path.is_file():
        value = _load_json(block_path)
        if isinstance(value, dict) and value.get("block_id") == block["block_id"]:
            persisted = value
    arms: dict[str, dict[str, Any]] = {}
    for policy in block["arm_order"]:
        candidate = persisted.get("arms", {}).get(policy) if persisted else None
        raw = block_root / "raw" / policy
        isolated = block_root / "isolated" / policy
        required = (
            raw / "adapter_result.json",
            raw / "provider-events.json",
            raw / "provenance.json",
            raw / "progress.ndjson",
            isolated / "relay-ledger.json",
        )
        if isinstance(candidate, dict) and candidate.get("status") == "completed_official":
            arms[policy] = _decorate_arm(candidate, block, policy)
        elif all(path.is_file() for path in required):
            try:
                rebuilt = long_horizon.rebuild_arm_from_artifacts(
                    block["plans"][policy],
                    output=block_root,
                    prereg=prereg,
                    registration_path=PREREG,
                )
            except Exception as error:  # noqa: BLE001 - artifact failure is retained
                rebuilt = _failure_arm(block["plans"][policy], error)
            arms[policy] = _decorate_arm(rebuilt, block, policy)
        elif isinstance(candidate, dict):
            arms[policy] = _decorate_arm(candidate, block, policy)
        else:
            arms[policy] = _failure_arm(
                block["plans"][policy],
                ValueError(f"{policy} arm artifacts are missing"),
            )
    result = {
        key: block[key]
        for key in ("block_id", "block_index", "arm_order", "task_selectors", "seed_label", "seed_wired")
    }
    result["arms"] = arms
    summary = analyze([result], prereg)
    result["status"] = (
        "complete_pair" if summary["complete_paired_blocks"] == 1 else "incomplete_pair"
    )
    result["pair_errors"] = summary["pair_errors"]
    return result


def finalize(run_id: str) -> dict[str, Any]:
    """Seal an aggregate from local block artifacts without network calls."""

    prereg, source_lock = load_registration()
    if not isinstance(run_id, str) or SAFE_ID.fullmatch(run_id) is None:
        raise ValueError("run id contains unsupported characters")
    output = HERE / "results" / run_id
    if not output.is_dir():
        raise ValueError(f"run artifacts do not exist: {output}")
    aggregate_path = output / "aggregate.json"
    if aggregate_path.exists():
        raise ValueError(f"refusing to overwrite sealed aggregate {aggregate_path}")
    schedule = build_schedule(prereg, source_lock)
    blocks = [_rebuild_block(block, output=output, prereg=prereg) for block in schedule]
    aggregate = _aggregate(
        prereg,
        run_id,
        blocks,
        source_lock=source_lock,
        finalization={
            "mode": "artifact_rebuild",
            "network_calls": 0,
            "reexecuted_arms": False,
            "sealed_from": ["blocks/*/block.json", "raw/*", "isolated/*"],
        },
    )
    _write_block(aggregate_path, aggregate)
    return aggregate


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--finalize", action="store_true")
    parser.add_argument("--run-id", default=f"long-horizon-repeated-{int(time.time())}")
    args = parser.parse_args()
    if args.execute and args.finalize:
        parser.error("--execute and --finalize are mutually exclusive")
    if args.finalize:
        print(json.dumps(finalize(args.run_id), indent=2, sort_keys=True))
    elif args.execute:
        print(json.dumps(execute(args.run_id), indent=2, sort_keys=True))
    else:
        print(json.dumps(dry_run(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
