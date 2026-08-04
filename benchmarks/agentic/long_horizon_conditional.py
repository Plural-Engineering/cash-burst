#!/usr/bin/env python3
"""Preregistered conditional BFCL compaction campaign.

This campaign is deliberately separate from the immutable schema-4 repeated
campaign.  It tests the product boundary exposed by that campaign's safety
failure: compact safe conversations, and fail closed on credential-bearing
state.  The default command is a read-only registration/schedule preview;
provider calls require ``--execute``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import long_horizon  # noqa: E402


PREREG = HERE / "preregistration.long_horizon_conditional.json"
SUPERSEDED_PREREG = HERE / "preregistration.long_horizon_repeated.v2.json"
SOURCE_LOCK = HERE / "official_sources.lock.json"
POLICIES = ("none", "adaptive")
SCENARIOS = ("safe", "sensitive")
MAX_BLOCKS = 6
MAX_PAIRED_ATTEMPTS = 3
SAFE_BLOCKS = ("safe-01", "safe-02", "safe-03", "safe-04")
SENSITIVE_BLOCKS = ("sensitive-01", "sensitive-02")
SENSITIVE_SKIP = "sensitive_state_skip"
# A conditional campaign may stop before its registered six-block schedule
# only after a block has exhausted its registered retry budget or has an
# explicit non-retryable failure.  Keep this distinct from the normal
# provisional decision so a partial artifact can never be mistaken for a
# campaign that is still running.
TERMINAL_UNRETRYABLE_DECISION = "INCONCLUSIVE_UNRETRYABLE_BLOCK"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"unable to read JSON artifact {path}: {error}") from error


def _require_equal(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise ValueError(f"conditional registration {label} drifted")


def _source_task(source_lock: dict[str, Any], selector: str) -> dict[str, Any]:
    source = next(
        (
            item
            for item in source_lock.get("sources", [])
            if item.get("suite") == "bfcl_v4_multi_turn"
        ),
        None,
    )
    if not isinstance(source, dict):
        raise ValueError("BFCL source lock is missing")
    task = source.get("registered_tasks", {}).get(selector)
    if not isinstance(task, dict):
        raise ValueError(f"source lock is missing task selector {selector}")
    return task


def _turn_shape(source_lock: dict[str, Any], selectors: list[str]) -> tuple[int, int]:
    turns = 0
    for selector in selectors:
        value = _source_task(source_lock, selector).get("turn_count")
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"source lock has invalid turn_count for {selector}")
        turns += value
    return turns, max(0, turns - 1)


def load_registration(
    registration_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and validate the immutable conditional registration."""

    path = PREREG if registration_path is None else Path(registration_path)
    prereg = _load_json(path)
    if not isinstance(prereg, dict):
        raise ValueError("conditional registration must contain an object")
    superseded = _load_json(SUPERSEDED_PREREG)
    source_lock = _load_json(SOURCE_LOCK)
    _require_equal(prereg.get("schema_version"), 5, "schema_version")
    _require_equal(prereg.get("supersedes"), SUPERSEDED_PREREG.name, "supersedes")
    _require_equal(
        prereg.get("supersedes_sha256"), _sha256(SUPERSEDED_PREREG), "supersedes_sha256"
    )
    _require_equal(prereg.get("registered_before_outcomes"), True, "registered_before_outcomes")
    _require_equal(prereg.get("policies"), list(POLICIES), "policies")
    _require_equal(prereg.get("max_blocks"), MAX_BLOCKS, "max_blocks")
    _require_equal(prereg.get("registered_block_count"), MAX_BLOCKS, "registered_block_count")
    _require_equal(prereg.get("required_complete_blocks"), MAX_BLOCKS, "required_complete_blocks")
    _require_equal(prereg.get("minimum_complete_blocks"), MAX_BLOCKS, "minimum_complete_blocks")
    _require_equal(prereg.get("max_paired_attempts_per_block"), MAX_PAIRED_ATTEMPTS, "max_paired_attempts_per_block")
    _require_equal(
        prereg.get("registered_pair_attempt_count"), MAX_BLOCKS * MAX_PAIRED_ATTEMPTS,
        "registered_pair_attempt_count",
    )
    _require_equal(
        prereg.get("registered_trajectory_count"),
        MAX_BLOCKS * MAX_PAIRED_ATTEMPTS * len(POLICIES),
        "registered_trajectory_count",
    )
    base, _ = long_horizon.load_registration()
    for field in ("model", "official", "prices_nano_usd_per_token"):
        _require_equal(prereg.get(field), base.get(field), field)
    blocks = prereg.get("blocks")
    if not isinstance(blocks, list) or len(blocks) != MAX_BLOCKS:
        raise ValueError("conditional registration must contain six blocks")
    source = next(
        (
            item
            for item in source_lock.get("sources", [])
            if item.get("suite") == "bfcl_v4_multi_turn"
        ),
        None,
    )
    if not isinstance(source, dict):
        raise ValueError("BFCL source lock is missing")
    official = prereg["official"]
    _require_equal(source.get("url"), official["repository"], "official.repository")
    _require_equal(source.get("commit"), official["revision"], "official.revision")
    _require_equal(source.get("release"), official["release"], "official.release")
    expected_arm_orders = [
        list(POLICIES) if index % 2 == 0 else list(reversed(POLICIES))
        for index in range(MAX_BLOCKS)
    ]
    seen: set[str] = set()
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            raise ValueError(f"conditional block {index + 1} is not an object")
        block_id = block.get("block_id")
        if block_id in seen or not isinstance(block_id, str):
            raise ValueError("conditional block labels must be unique strings")
        seen.add(block_id)
        expected_scenario = "safe" if index < len(SAFE_BLOCKS) else "sensitive"
        expected_id = SAFE_BLOCKS[index] if index < len(SAFE_BLOCKS) else SENSITIVE_BLOCKS[index - len(SAFE_BLOCKS)]
        _require_equal(block_id, expected_id, f"blocks[{index}].block_id")
        _require_equal(block.get("scenario"), expected_scenario, f"{block_id}.scenario")
        _require_equal(block.get("arm_order"), expected_arm_orders[index], f"{block_id}.arm_order")
        _require_equal(block.get("seed_label"), block_id, f"{block_id}.seed_label")
        _require_equal(block.get("seed_wired"), False, f"{block_id}.seed_wired")
        selectors = block.get("task_selectors")
        if not isinstance(selectors, list) or not selectors or len(selectors) != len(set(selectors)):
            raise ValueError(f"{block_id}.task_selectors must be unique and non-empty")
        expected_selectors = prereg["safe_task_selectors"] if expected_scenario == "safe" else prereg["sensitive_task_selectors"]
        if sorted(selectors) != sorted(expected_selectors):
            raise ValueError(f"{block_id}.task_selectors are not registered for its scenario")
        for selector in selectors:
            _source_task(source_lock, selector)
    if seen != set(SAFE_BLOCKS + SENSITIVE_BLOCKS):
        raise ValueError("conditional block schedule is incomplete")
    return prereg, source_lock


def _attempt_id(block_id: str, index: int) -> str:
    return f"{block_id}.attempt-{index:02d}"


def _trajectory_id(block_id: str, policy: str, index: int) -> str:
    return f"bfcl_v4_multi_turn_conditional.{block_id}.attempt-{index:02d}.{policy}"


def build_schedule(
    prereg: dict[str, Any], source_lock: dict[str, Any]
) -> list[dict[str, Any]]:
    """Build the fixed paired schedule, including all retry trajectories."""

    schedule: list[dict[str, Any]] = []
    for index, block in enumerate(prereg["blocks"]):
        selectors = list(block["task_selectors"])
        turns, boundaries = _turn_shape(source_lock, selectors)
        plans: dict[str, dict[str, Any]] = {}
        for policy in POLICIES:
            # ``long_horizon.build_plan`` retains the historical top-level
            # horizon fields.  Conditional blocks have different official
            # turn counts, so pass a per-block view without mutating either
            # immutable registration.
            plan_registration = {
                **prereg,
                "expected_turn_count": turns,
                "expected_boundary_count": boundaries,
            }
            plan = long_horizon.build_plan(
                plan_registration,
                policy,
                source_lock,
                task_selectors=selectors,
                seed=block["seed_label"],
                trajectory_id=_trajectory_id(block["block_id"], policy, 1),
            )
            plan.update(
                {
                    "block_id": block["block_id"],
                    "block_index": index,
                    "scenario": block["scenario"],
                    "seed_label": block["seed_label"],
                    "seed_wired": False,
                    "arm_order": list(block["arm_order"]),
                    "expected_turn_count": turns,
                    "expected_boundary_count": boundaries,
                }
            )
            plans[policy] = plan
        attempts: list[dict[str, Any]] = []
        for attempt_index in range(1, MAX_PAIRED_ATTEMPTS + 1):
            attempts.append(
                {
                    "attempt_index": attempt_index,
                    "attempt_id": _attempt_id(block["block_id"], attempt_index),
                    "arm_order": list(block["arm_order"]),
                    "plans": {
                        policy: {
                            **plans[policy],
                            "attempt_index": attempt_index,
                            "attempt_id": _attempt_id(block["block_id"], attempt_index),
                            "trajectory_id": _trajectory_id(block["block_id"], policy, attempt_index),
                        }
                        for policy in POLICIES
                    },
                }
            )
        schedule.append({**block, "block_index": index, "plans": plans, "attempts": attempts})
    return schedule


def _metrics(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("provider_metrics")
    return value if isinstance(value, dict) else {}


def _events(record: dict[str, Any]) -> list[dict[str, Any]]:
    value = _metrics(record).get("events")
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _ledger_events(record: dict[str, Any]) -> list[dict[str, Any]]:
    relay = record.get("relay_proof")
    ledger = relay.get("ledger") if isinstance(relay, dict) else None
    value = ledger.get("events") if isinstance(ledger, dict) else None
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _provider_compaction(record: dict[str, Any]) -> bool:
    proof = record.get("compaction_proof")
    if isinstance(proof, dict) and proof.get("provider_observed_standalone_compaction") is True:
        return True
    return any(
        event.get("event_kind") == "checkpoint" and event.get("outcome") == "success"
        for event in _events(record)
    ) or any(
        event.get("classification") == "background_checkpoint"
        and event.get("upstream_path") == "/responses/compact"
        and isinstance(event.get("upstream_status"), int)
        and 200 <= event["upstream_status"] < 300
        for event in _ledger_events(record)
    )


def _sensitive_skip(record: dict[str, Any]) -> bool:
    if record.get("checkpoint_outcome") == SENSITIVE_SKIP:
        return True
    return any(
        event.get("event_kind") == "checkpoint"
        and event.get("outcome") == SENSITIVE_SKIP
        for event in _events(record)
    )


def _checkpoint_charge(record: dict[str, Any]) -> int:
    total = 0
    for event in _events(record):
        if event.get("event_kind") != "checkpoint":
            continue
        value = event.get("charged_cost_nano_usd")
        if value is None:
            value = event.get("checkpoint_cost_micro_usd", 0)
        try:
            total += int(value)
        except (TypeError, ValueError):
            return 1
    return total


def _score_vector(record: dict[str, Any], selectors: list[str]) -> list[tuple[str, float, bool]] | None:
    scores = record.get("task_scores")
    if not isinstance(scores, list) or len(scores) != len(selectors):
        return None
    vector: list[tuple[str, float, bool]] = []
    for index, item in enumerate(scores):
        if not isinstance(item, dict) or item.get("task_selector") != selectors[index]:
            return None
        score = item.get("official_score")
        success = item.get("official_success")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
            return None
        if not isinstance(success, bool):
            return None
        vector.append((selectors[index], float(score), success))
    return vector


def _positive_metric(record: dict[str, Any], key: str) -> int | None:
    value = _metrics(record).get(key)
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _base_proof_gates(record: dict[str, Any], plan: dict[str, Any]) -> dict[str, bool]:
    adapter = record.get("adapter_result") if isinstance(record.get("adapter_result"), dict) else {}
    metrics = _metrics(record)
    return {
        "official_tasks": _score_vector(record, list(plan["task_selectors"])) is not None,
        "source": record.get("source_proof", {}).get("matches") is True,
        "metrics": metrics.get("complete_for_accounting") is True,
        "traffic_counted": metrics.get("foreground_event_count", 0) == adapter.get("provider_turn_count", -1),
        "cleanup": record.get("cleanup", {}).get("complete") is True,
        "process_isolation": record.get("process_isolation", {}).get("complete") is True,
        "relay": record.get("relay_proof", {}).get("safe_for_outcomes") is True,
        "heartbeat": record.get("heartbeat_proof", {}).get("complete") is True,
        "no_early_exit": adapter.get("registered_turn_count") == plan.get("expected_turn_count"),
    }


def classify_arm(record: dict[str, Any], plan: dict[str, Any]) -> dict[str, bool]:
    """Apply the conditional safety/economics gates to one executed arm."""

    gates = _base_proof_gates(record, plan)
    if plan["scenario"] == "safe":
        proof = record.get("compaction_proof", {})
        gates["provider_observed_standalone_compaction"] = bool(
            plan["policy"] == "none"
            or (
                proof.get("provider_observed_standalone_compaction") is True
                and proof.get("later_rewrite_shrank") is True
            )
        )
        gates["scenario_safety"] = not (
            plan["policy"] == "adaptive" and _sensitive_skip(record)
        )
    else:
        no_compaction = not _provider_compaction(record)
        no_charge = _checkpoint_charge(record) == 0
        gates["sensitive_state_skip"] = bool(
            plan["policy"] == "none" or _sensitive_skip(record)
        )
        gates["no_provider_compaction"] = no_compaction
        gates["zero_checkpoint_charge"] = no_charge
        gates["scenario_safety"] = no_compaction and no_charge
    record["proof_gates"] = gates
    record["scenario"] = plan["scenario"]
    record["safety_outcome"] = (
        SENSITIVE_SKIP if plan["scenario"] == "sensitive" and _sensitive_skip(record) else None
    )
    record["status"] = "completed_official" if record.get("official_success") is not None and all(gates.values()) else record.get("status", "incomplete_proof_gate")
    if record.get("official_success") is not None and not all(gates.values()):
        record["status"] = "incomplete_proof_gate"
    return gates


def _arm_complete(record: Any, plan: dict[str, Any]) -> bool:
    return bool(
        isinstance(record, dict)
        and record.get("status") == "completed_official"
        and isinstance(record.get("official_success"), bool)
        and all(classify_arm(dict(record), plan).values())
    )


def _pair_details(block: dict[str, Any], expected: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    if block.get("block_id") != expected["block_id"]:
        errors.append("block id drifted")
    if block.get("arm_order") != expected["arm_order"]:
        errors.append(f"{expected['block_id']}: arm order drifted")
    if block.get("task_selectors") != expected["task_selectors"]:
        errors.append(f"{expected['block_id']}: task order drifted")
    if block.get("seed_label") != expected["seed_label"] or block.get("seed_wired") is not False:
        errors.append(f"{expected['block_id']}: seed control drifted")
    arms = block.get("arms")
    if not isinstance(arms, dict) or any(policy not in arms for policy in POLICIES):
        return None, [*errors, f"{expected['block_id']}: paired arm is missing"]
    plans = expected["plans"]
    for policy in POLICIES:
        record = arms[policy]
        if not isinstance(record, dict) or record.get("policy") != policy:
            errors.append(f"{expected['block_id']}:{policy}: policy identity drifted")
            continue
        if not _arm_complete(record, plans[policy]):
            errors.append(f"{expected['block_id']}:{policy}: proof gates incomplete")
    baseline_vector = _score_vector(arms["none"], list(expected["task_selectors"])) if isinstance(arms["none"], dict) else None
    adaptive_vector = _score_vector(arms["adaptive"], list(expected["task_selectors"])) if isinstance(arms["adaptive"], dict) else None
    if baseline_vector is None or adaptive_vector is None:
        errors.append(f"{expected['block_id']}: exact official score vector is missing")
    score_equal = baseline_vector is not None and baseline_vector == adaptive_vector
    no_regression = bool(
        baseline_vector is not None
        and adaptive_vector is not None
        and all(adaptive[1] >= baseline[1] for baseline, adaptive in zip(baseline_vector, adaptive_vector, strict=True))
    )
    if not score_equal:
        errors.append(f"{expected['block_id']}: adaptive score vector differs")
    if not no_regression:
        errors.append(f"{expected['block_id']}: adaptive score regressed")
    base_cost = _positive_metric(arms["none"], "charged_cost_nano_usd")
    adaptive_cost = _positive_metric(arms["adaptive"], "charged_cost_nano_usd")
    base_tokens = _positive_metric(arms["none"], "raw_total_input_plus_output_tokens")
    adaptive_tokens = _positive_metric(arms["adaptive"], "raw_total_input_plus_output_tokens")
    if None in (base_cost, adaptive_cost, base_tokens, adaptive_tokens):
        errors.append(f"{expected['block_id']}: positive provider denominators are missing")
        return None, errors
    assert base_cost is not None and adaptive_cost is not None
    assert base_tokens is not None and adaptive_tokens is not None
    safe_savings = adaptive_cost < base_cost and adaptive_tokens < base_tokens
    if expected["scenario"] == "safe" and not safe_savings:
        errors.append(f"{expected['block_id']}: safe pair did not reduce both metrics")
    return {
        "block_id": expected["block_id"],
        "scenario": expected["scenario"],
        "task_selectors": list(expected["task_selectors"]),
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
            "sensitive_state_skip": _sensitive_skip(arms["adaptive"]),
            "provider_compaction": _provider_compaction(arms["adaptive"]),
            "checkpoint_charge": _checkpoint_charge(arms["adaptive"]),
        },
        "safe_savings": safe_savings,
        "charged_cost_ratio": adaptive_cost / base_cost,
        "raw_token_ratio": adaptive_tokens / base_tokens,
    }, errors


def arm_retry_eligibility(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        return {"eligible": False, "reason": "arm record is not an object"}
    adapter = record.get("adapter_result")
    if not isinstance(adapter, dict):
        return {"eligible": False, "reason": "adapter_result is missing"}
    if record.get("official_success") is not None or adapter.get("official_success") is not None:
        return {"eligible": False, "reason": "official outcome is present"}
    if adapter.get("status") != "incomplete_infrastructure":
        return {"eligible": False, "reason": "adapter_result.status is not incomplete_infrastructure"}
    if record.get("cleanup", {}).get("complete") is not True:
        return {"eligible": False, "reason": "cleanup is incomplete"}
    if record.get("process_isolation", {}).get("complete") is not True:
        return {"eligible": False, "reason": "process isolation is incomplete"}
    failure_class = record.get("failure_class")
    if failure_class in {"source", "accounting", "quality", "economics", "cleanup", "process_isolation", "safety", "ambiguous"}:
        return {"eligible": False, "reason": f"explicit non-retryable failure class: {failure_class}"}
    metrics = record.get("provider_metrics")
    if isinstance(metrics, dict) and metrics.get("accounting_failures"):
        return {"eligible": False, "reason": "accounting failure"}
    return {"eligible": True, "reason": "provider infrastructure replacement is eligible"}


def pair_retry_eligibility(attempt: Any) -> dict[str, Any]:
    arms = attempt.get("arms") if isinstance(attempt, dict) else None
    if not isinstance(arms, dict):
        return {"eligible": False, "reason": "pair arms are missing"}
    details = {policy: arm_retry_eligibility(arms.get(policy)) for policy in POLICIES}
    return {
        "eligible": all(item["eligible"] for item in details.values()),
        "reason": "both arms are eligible" if all(item["eligible"] for item in details.values()) else "at least one arm is not eligible",
        "arms": details,
    }


def _attempts_for_block(block: dict[str, Any]) -> list[dict[str, Any]]:
    """Return persisted pair attempts without treating an unstarted block as failed."""

    attempts = block.get("attempts")
    if isinstance(attempts, list):
        return [item for item in attempts if isinstance(item, dict)]
    # The analysis fixtures and legacy single-attempt artifacts store the pair
    # directly on the block wrapper.  A block with neither shape is simply not
    # started yet, rather than an unretryable failure.
    if isinstance(block.get("arms"), dict):
        return [block]
    return []


def _unretryable_block_reason(block: dict[str, Any]) -> str | None:
    """Return a terminal reason when a present block cannot be retried.

    ``_execute_block`` performs all eligible replacements itself, so a returned
    incomplete wrapper is terminal for the outer schedule.  The attempt-count
    check also protects analysis of an artifact that stopped exactly at the
    registered retry limit while still reporting an eligible provider error.
    """

    persisted = block.get("attempts")
    if isinstance(persisted, list) and any(not isinstance(item, dict) for item in persisted):
        return "attempt list contains a non-object entry"
    attempts = _attempts_for_block(block)
    if not attempts:
        status = block.get("status")
        if status is not None and status != "complete_pair":
            return f"block ended with status {status!r} and no complete pair"
        return None
    latest = attempts[-1]
    retry = latest.get("retry_eligibility")
    if not isinstance(retry, dict):
        retry = pair_retry_eligibility(latest)
    if len(attempts) >= MAX_PAIRED_ATTEMPTS:
        return f"retry budget exhausted after {len(attempts)} paired attempts"
    if retry.get("eligible") is not True:
        reason = retry.get("reason")
        return str(reason) if isinstance(reason, str) and reason else "pair is not retryable"
    return None


def _select_attempt(block: dict[str, Any], expected: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    attempts = block.get("attempts")
    if not isinstance(attempts, list):
        attempts = [block]
    selected: dict[str, Any] | None = None
    errors: list[str] = []
    for offset, raw in enumerate(attempts, start=1):
        if not isinstance(raw, dict):
            errors.append(f"{expected['block_id']}: attempt {offset} is not an object")
            continue
        detail, pair_errors = _pair_details(raw, expected)
        if detail is not None and not pair_errors:
            if selected is not None:
                errors.append(f"{expected['block_id']}: multiple complete attempts")
            else:
                selected = raw
            if offset != len(attempts):
                errors.append(f"{expected['block_id']}: attempts exist after first complete pair")
            continue
        retry = pair_retry_eligibility(raw)
        if offset < len(attempts) and not retry["eligible"]:
            errors.append(f"{expected['block_id']}: retried after ineligible failure")
        if offset == len(attempts) and retry["eligible"] and len(attempts) < MAX_PAIRED_ATTEMPTS:
            errors.append(f"{expected['block_id']}: retry-eligible attempt ended before registered limit")
    if len(attempts) > MAX_PAIRED_ATTEMPTS:
        errors.append(f"{expected['block_id']}: attempt count exceeds registered limit")
    return selected, errors


def analyze(records: Any, prereg: dict[str, Any] | None = None, *, source_lock: dict[str, Any] | None = None) -> dict[str, Any]:
    """Analyze complete paired blocks without cherry-picking failures."""

    if prereg is None or source_lock is None:
        loaded, locked = load_registration()
        prereg = loaded if prereg is None else prereg
        source_lock = locked if source_lock is None else source_lock
    schedule = {item["block_id"]: item for item in build_schedule(prereg, source_lock)}
    values = records.get("blocks", []) if isinstance(records, dict) else records
    if not isinstance(values, list):
        values = []
    seen: set[str] = set()
    details: list[dict[str, Any]] = []
    errors: list[str] = []
    terminal_blocks: list[tuple[str, str]] = []
    for block in values:
        if not isinstance(block, dict):
            errors.append("campaign block is not an object")
            continue
        block_id = block.get("block_id")
        if block_id not in schedule:
            errors.append(f"{block_id}: unknown block id")
            continue
        if block_id in seen:
            errors.append(f"{block_id}: duplicate block id")
            continue
        seen.add(block_id)
        selected, selection_errors = _select_attempt(block, schedule[block_id])
        errors.extend(selection_errors)
        if selected is None:
            errors.append(f"{block_id}: no complete paired attempt selected")
            reason = _unretryable_block_reason(block)
            if reason is not None:
                terminal_blocks.append((block_id, reason))
            continue
        detail, pair_errors = _pair_details(selected, schedule[block_id])
        errors.extend(pair_errors)
        if detail is not None and not pair_errors:
            details.append(detail)
        else:
            reason = _unretryable_block_reason(block)
            if reason is not None:
                terminal_blocks.append((block_id, reason))
    missing = [block_id for block_id in schedule if block_id not in seen]
    errors.extend(f"{block_id}: block is missing" for block_id in missing)
    details.sort(key=lambda item: list(schedule).index(item["block_id"]))
    safe_details = [item for item in details if item["scenario"] == "safe"]
    sensitive_details = [item for item in details if item["scenario"] == "sensitive"]
    totals = {
        policy: {
            "charged_cost_nano_usd": sum(item[policy]["charged_cost_nano_usd"] for item in details),
            "raw_total_input_plus_output_tokens": sum(item[policy]["raw_total_input_plus_output_tokens"] for item in details),
        }
        for policy in POLICIES
    }
    safe_totals = {
        policy: {
            "charged_cost_nano_usd": sum(item[policy]["charged_cost_nano_usd"] for item in safe_details),
            "raw_total_input_plus_output_tokens": sum(item[policy]["raw_total_input_plus_output_tokens"] for item in safe_details),
        }
        for policy in POLICIES
    }
    safe_savings = bool(safe_details) and (
        safe_totals["adaptive"]["charged_cost_nano_usd"] < safe_totals["none"]["charged_cost_nano_usd"]
        and safe_totals["adaptive"]["raw_total_input_plus_output_tokens"] < safe_totals["none"]["raw_total_input_plus_output_tokens"]
    )
    aggregate_no_worse = (
        totals["adaptive"]["charged_cost_nano_usd"] <= totals["none"]["charged_cost_nano_usd"]
        and totals["adaptive"]["raw_total_input_plus_output_tokens"] <= totals["none"]["raw_total_input_plus_output_tokens"]
    )
    all_pairs_quality = bool(details) and all(
        item["score_vector_equal"] and item["no_adaptive_regression"] for item in details
    )
    all_sensitive_guard = len(sensitive_details) == len(SENSITIVE_BLOCKS) and all(
        item["adaptive"]["sensitive_state_skip"]
        and not item["adaptive"]["provider_compaction"]
        and item["adaptive"]["checkpoint_charge"] == 0
        for item in sensitive_details
    )
    all_safe_compaction = len(safe_details) == len(SAFE_BLOCKS) and all(item["safe_savings"] for item in safe_details)
    complete = len(seen) == MAX_BLOCKS and not missing and not errors and len(details) == MAX_BLOCKS
    terminal_block_id = terminal_blocks[0][0] if terminal_blocks else None
    terminal_reason = terminal_blocks[0][1] if terminal_blocks else None
    decision = TERMINAL_UNRETRYABLE_DECISION if terminal_blocks else (
        "INCONCLUSIVE_CONTINUE_TO_6" if len(seen) < MAX_BLOCKS else (
        "INCONCLUSIVE_INCOMPLETE_PAIRS" if not complete else (
            "SUPPORTED_CONDITIONAL_COMPACTION"
            if all_pairs_quality and all_safe_compaction and all_sensitive_guard and aggregate_no_worse and safe_savings
            else "NOT_SUPPORTED_CONDITIONAL_COMPACTION"
        )
        )
    )
    return {
        "schema_version": prereg["schema_version"],
        "attempted_blocks": len(seen),
        "complete_paired_blocks": len(details),
        "complete_block_ids": [item["block_id"] for item in details],
        "incomplete_block_ids": sorted(set(missing + [item for item in seen if item not in {detail["block_id"] for detail in details}])),
        "pair_errors": errors,
        "pair_details": details,
        "totals": totals,
        "safe_totals": safe_totals,
        "all_pairs_quality_non_regressing": all_pairs_quality,
        "all_safe_pairs_compacted_and_saved": all_safe_compaction,
        "all_sensitive_pairs_abstained": all_sensitive_guard,
        "aggregate_no_worse": aggregate_no_worse,
        "safe_positive_savings": safe_savings,
        "execution_halted": bool(terminal_blocks),
        "terminal_block_id": terminal_block_id,
        "terminal_reason": terminal_reason,
        "decision": decision,
    }


def dry_run() -> dict[str, Any]:
    prereg, source_lock = load_registration()
    schedule = build_schedule(prereg, source_lock)
    freshness = long_horizon.campaign.binary_freshness(long_horizon.REPO, long_horizon.BIN)
    processes = long_horizon.campaign.process_snapshot()
    return {
        "status": "registered_conditional_dry_run",
        "schema_version": prereg["schema_version"],
        "preregistration_sha256": _sha256(PREREG),
        "superseded_preregistration_sha256": _sha256(SUPERSEDED_PREREG),
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "max_blocks": MAX_BLOCKS,
        "safe_block_count": len(SAFE_BLOCKS),
        "sensitive_block_count": len(SENSITIVE_BLOCKS),
        "max_paired_attempts_per_block": MAX_PAIRED_ATTEMPTS,
        "registered_trajectory_count": prereg["registered_trajectory_count"],
        "schedule": [
            {
                "block_id": block["block_id"],
                "scenario": block["scenario"],
                "task_selectors": block["task_selectors"],
                "arm_order": block["arm_order"],
                "seed_label": block["seed_label"],
                "seed_wired": block["seed_wired"],
                "attempts": [
                    {
                        "attempt_id": attempt["attempt_id"],
                        "trajectory_ids": {
                            policy: attempt["plans"][policy]["trajectory_id"] for policy in POLICIES
                        },
                    }
                    for attempt in block["attempts"]
                ],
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


def _execute_pair_attempt(
    block: dict[str, Any],
    attempt: dict[str, Any],
    *,
    output: Path,
    prereg: dict[str, Any],
    source_lock: dict[str, Any],
    process_baseline: list[str],
) -> dict[str, Any]:
    attempt_root = output / "blocks" / block["block_id"] / attempt["attempt_id"]
    attempt_root.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {
        key: block[key]
        for key in ("block_id", "block_index", "scenario", "task_selectors", "arm_order", "seed_label", "seed_wired")
    }
    result.update(
        {
            "attempt_index": attempt["attempt_index"],
            "attempt_id": attempt["attempt_id"],
            "registration_sha256": _sha256(PREREG),
            "status": "in_progress",
            "arms": {},
        }
    )
    long_horizon.campaign.dump(attempt_root / "attempt.json", result)
    for policy in block["arm_order"]:
        plan = attempt["plans"][policy]
        try:
            record = long_horizon.execute_arm(
                plan,
                output=attempt_root,
                prereg=prereg,
                process_baseline=process_baseline,
                registration_path=PREREG,
            )
        except Exception as error:  # noqa: BLE001 - retain failed pair artifacts
            record = _failure_arm(plan, error)
        record = dict(record)
        record.update(
            {
                "block_id": block["block_id"],
                "block_index": block["block_index"],
                "scenario": block["scenario"],
                "task_selectors": list(block["task_selectors"]),
                "arm_order": list(block["arm_order"]),
                "seed_label": block["seed_label"],
                "seed_wired": False,
                "attempt_index": attempt["attempt_index"],
                "attempt_id": attempt["attempt_id"],
                "policy": policy,
            }
        )
        classify_arm(record, plan)
        result["arms"][policy] = record
        long_horizon.campaign.dump(attempt_root / "attempt.json", result)
    detail, errors = _pair_details(result, block)
    result["status"] = "complete_pair" if detail is not None and not errors else "incomplete_pair"
    result["pair_errors"] = errors
    if result["status"] != "complete_pair":
        result["retry_eligibility"] = pair_retry_eligibility(result)
    long_horizon.campaign.dump(attempt_root / "attempt.json", result)
    return result


def _execute_block(
    block: dict[str, Any],
    *,
    output: Path,
    prereg: dict[str, Any],
    source_lock: dict[str, Any],
    process_baseline: list[str],
) -> dict[str, Any]:
    block_root = output / "blocks" / block["block_id"]
    block_root.mkdir(parents=True, exist_ok=True)
    wrapper = {
        key: block[key]
        for key in ("block_id", "block_index", "scenario", "task_selectors", "arm_order", "seed_label", "seed_wired")
    }
    wrapper.update(
        {
            "registration_sha256": _sha256(PREREG),
            "status": "in_progress",
            "attempts": [],
            "selected_attempt_id": None,
        }
    )
    long_horizon.campaign.dump(block_root / "block.json", wrapper)
    for index, attempt in enumerate(block["attempts"], start=1):
        result = _execute_pair_attempt(
            block,
            attempt,
            output=output,
            prereg=prereg,
            source_lock=source_lock,
            process_baseline=process_baseline,
        )
        wrapper["attempts"].append(result)
        wrapper["status"] = result["status"]
        if result["status"] == "complete_pair":
            wrapper["selected_attempt_id"] = attempt["attempt_id"]
            wrapper["arms"] = result["arms"]
            long_horizon.campaign.dump(block_root / "block.json", wrapper)
            break
        retry = result.get("retry_eligibility", {})
        long_horizon.campaign.dump(block_root / "block.json", wrapper)
        if not retry.get("eligible") or index >= MAX_PAIRED_ATTEMPTS:
            wrapper["arms"] = result.get("arms", {})
            long_horizon.campaign.dump(block_root / "block.json", wrapper)
            break
    return wrapper


def execute(run_id: str) -> dict[str, Any]:
    """Execute all registered pairs, retaining every retry attempt."""

    prereg, source_lock = load_registration()
    if not isinstance(run_id, str) or not long_horizon.campaign.SAFE_ID.fullmatch(run_id):
        raise ValueError("run id contains unsupported characters")
    output = HERE / "results" / run_id
    if output.exists():
        raise ValueError(f"refusing to overwrite {output}")
    freshness = long_horizon.campaign.binary_freshness(long_horizon.REPO, long_horizon.BIN)
    if not freshness.get("fresh"):
        raise RuntimeError(f"binary freshness preflight failed: {freshness.get('blocker')}")
    process_baseline = long_horizon.campaign.process_snapshot()
    schedule = build_schedule(prereg, source_lock)
    output.mkdir(parents=True)
    blocks: list[dict[str, Any]] = []
    for block in schedule:
        result = _execute_block(
            block,
            output=output,
            prereg=prereg,
            source_lock=source_lock,
            process_baseline=process_baseline,
        )
        blocks.append(result)
        aggregate_metadata = {
            "run_id": run_id,
            "preregistration_sha256": _sha256(PREREG),
            "source_lock_sha256": _sha256(SOURCE_LOCK),
            "registered_block_count": MAX_BLOCKS,
            "registered_trajectory_count": prereg["registered_trajectory_count"],
        }
        long_horizon.campaign.dump(
            output / "aggregate.partial.json",
            {**aggregate_metadata, **analyze(blocks, prereg, source_lock=source_lock)},
        )
        # A block that did not produce a complete paired attempt is terminal
        # for this registered campaign once ``_execute_block`` returns.  That
        # helper already consumes every eligible replacement, so launching a
        # later block would turn a failed experiment into an unregistered
        # cherry-pick.  The partial aggregate above remains the durable proof
        # of exactly where execution stopped.
        if result.get("status") != "complete_pair":
            break
    aggregate = {
        "run_id": run_id,
        "preregistration_sha256": _sha256(PREREG),
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "registered_block_count": MAX_BLOCKS,
        "registered_trajectory_count": prereg["registered_trajectory_count"],
        **analyze(blocks, prereg, source_lock=source_lock),
    }
    long_horizon.campaign.dump(output / "aggregate.json", aggregate)
    return aggregate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="run provider-backed campaign")
    parser.add_argument("--run-id", help="unique result directory (required with --execute)")
    args = parser.parse_args(argv)
    try:
        if args.execute:
            if not args.run_id:
                parser.error("--run-id is required with --execute")
            result = execute(args.run_id)
        else:
            result = dry_run()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"status": "error", "error": str(error)}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
