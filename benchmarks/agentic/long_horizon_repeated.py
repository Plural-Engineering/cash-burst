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


# The schema-3 registration is retained as an immutable historical record.
# New executions use the schema-4 retry registration; callers may still pass
# the legacy path explicitly when inspecting old artifacts.
LEGACY_PREREG = HERE / "preregistration.long_horizon_repeated.json"
PREREG = HERE / "preregistration.long_horizon_repeated.v2.json"
SOURCE_LOCK = HERE / "official_sources.lock.json"
POLICIES = ("none", "adaptive")
TASKS = tuple(long_horizon.TASKS)
MAX_BLOCKS = 6
MIN_COMPLETE_BLOCKS = 4
REQUIRED_COMPLETE_BLOCKS = MAX_BLOCKS
ALPHA = 0.10
MAX_PAIRED_ATTEMPTS = 3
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


def load_registration(
    registration_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load one immutable repeated registration and its source lock.

    The schema-3 registration remains readable for artifact review, but the
    default is the schema-4 retry registration.  Keeping the path explicit in
    the returned identity prevents an old run from being silently re-read as a
    schema-4 run.
    """

    path = PREREG if registration_path is None else Path(registration_path)
    prereg = _load_json(path)
    if not isinstance(prereg, dict):
        raise ValueError("repeated registration must contain an object")
    base, source_lock = long_horizon.load_registration()
    schema_version = prereg.get("schema_version")
    if schema_version not in (3, 4):
        raise ValueError("unsupported repeated registration schema")
    if schema_version == 4:
        _require_equal(prereg.get("supersedes"), LEGACY_PREREG.name, "supersedes")
        _require_equal(
            prereg.get("supersedes_sha256"), _sha256(LEGACY_PREREG), "supersedes_sha256"
        )
    else:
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
    if schema_version == 4:
        _require_equal(
            prereg.get("required_complete_blocks"),
            REQUIRED_COMPLETE_BLOCKS,
            "required_complete_blocks",
        )
    _require_equal(prereg.get("repetitions"), MAX_BLOCKS, "repetitions")
    _require_equal(prereg.get("registered_block_count"), MAX_BLOCKS, "registered_block_count")
    expected_attempts = MAX_PAIRED_ATTEMPTS if schema_version == 4 else 1
    _require_equal(
        prereg.get("registered_trajectory_count"),
        MAX_BLOCKS * len(POLICIES) * expected_attempts,
        "registered_trajectory_count",
    )
    if schema_version == 4:
        _require_equal(
            prereg.get("registered_pair_attempt_count"),
            MAX_BLOCKS * expected_attempts,
            "registered_pair_attempt_count",
        )

    if schema_version == 4:
        _require_equal(
            prereg.get("max_paired_attempts_per_block"),
            MAX_PAIRED_ATTEMPTS,
            "max_paired_attempts_per_block",
        )
        _require_equal(
            prereg.get("attempt_labels"),
            [f"attempt-{index:02d}" for index in range(1, MAX_PAIRED_ATTEMPTS + 1)],
            "attempt_labels",
        )
        retry_rule = prereg.get("retry_rule")
        if not isinstance(retry_rule, dict):
            raise ValueError("retry_rule is missing from schema-4 registration")
        _require_equal(retry_rule.get("unit"), "whole_paired_attempt", "retry_rule.unit")
        _require_equal(
            retry_rule.get("selection"),
            "first_complete_paired_attempt_only",
            "retry_rule.selection",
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
    if schema_version == 4:
        _require_equal(
            analysis.get("required_complete_blocks"),
            REQUIRED_COMPLETE_BLOCKS,
            "analysis.required_complete_blocks",
        )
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
    """Return the sealed block/arm schedule, including retry trajectories."""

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
            trajectory_id = _trajectory_id(
                block_id,
                policy,
                attempt_index=1,
                include_attempt=_max_attempts(prereg) > 1,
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
        attempt_plans: list[dict[str, Any]] = []
        for attempt_index in range(1, _max_attempts(prereg) + 1):
            attempt_plans.append(
                {
                    "attempt_index": attempt_index,
                    "attempt_id": _attempt_id(block_id, attempt_index),
                    "arm_order": list(arm_order),
                    "plans": {
                        policy: _attempt_plan(
                            plans[policy],
                            block_id=block_id,
                            attempt_index=attempt_index,
                            include_attempt=_max_attempts(prereg) > 1,
                        )
                        for policy in POLICIES
                    },
                }
            )
        schedule.append(
            {
                "block_id": block_id,
                "block_index": index,
                "arm_order": arm_order,
                "task_selectors": task_order,
                "seed_label": seed_label,
                "seed_wired": False,
                "plans": plans,
                "attempts": attempt_plans,
            }
        )
    return schedule


def _max_attempts(prereg: dict[str, Any]) -> int:
    """Return the registered pair-attempt limit (one for schema-3)."""

    value = prereg.get("max_paired_attempts_per_block", 1)
    if isinstance(value, bool):
        raise ValueError("max_paired_attempts_per_block must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("max_paired_attempts_per_block must be an integer") from error
    if parsed < 1 or parsed > MAX_PAIRED_ATTEMPTS:
        raise ValueError("max_paired_attempts_per_block is outside the supported bound")
    return parsed


def _registration_path(prereg: dict[str, Any]) -> Path:
    """Resolve the immutable file corresponding to a loaded schema."""

    return LEGACY_PREREG if prereg.get("schema_version") == 3 else PREREG


def _attempt_id(block_id: str, attempt_index: int) -> str:
    return f"{block_id}.attempt-{attempt_index:02d}"


def _trajectory_id(
    block_id: str,
    policy: str,
    *,
    attempt_index: int,
    include_attempt: bool = True,
) -> str:
    attempt = f".attempt-{attempt_index:02d}" if include_attempt else ""
    return (
        "bfcl_v4_multi_turn_long_horizon.repeated."
        f"{block_id}.forced_cache_burst{attempt}.{policy}"
    )


def _attempt_plan(
    plan: dict[str, Any],
    *,
    block_id: str,
    attempt_index: int,
    include_attempt: bool = True,
) -> dict[str, Any]:
    """Copy a registered arm plan with a unique, deterministic attempt ID."""

    result = dict(plan)
    result["attempt_index"] = attempt_index
    result["attempt_id"] = _attempt_id(block_id, attempt_index)
    result["trajectory_id"] = _trajectory_id(
        block_id,
        plan["policy"],
        attempt_index=attempt_index,
        include_attempt=include_attempt,
    )
    return result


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
        "max_paired_attempts_per_block": _max_attempts(prereg),
        "registered_trajectory_count": prereg["registered_trajectory_count"],
        "schedule": [
            {
                key: block[key]
                for key in (
                    "block_id",
                    "block_index",
                    "arm_order",
                    "task_selectors",
                    "seed_label",
                    "seed_wired",
                )
            }
            | {
                "attempts": [
                    {
                        "attempt_index": attempt["attempt_index"],
                        "attempt_id": attempt["attempt_id"],
                        "trajectory_ids": {
                            policy: attempt["plans"][policy]["trajectory_id"]
                            for policy in POLICIES
                        },
                    }
                    for attempt in block.get("attempts", [])
                ]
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


_NON_RETRYABLE_FAILURE_CLASSES = frozenset(
    {
        "quality",
        "economics",
        "cleanup",
        "process_isolation",
        "source",
        "accounting",
        "ambiguous",
        "incomplete_proof_gate",
    }
)


def _explicit_failure_class(record: dict[str, Any]) -> str | None:
    """Read an explicit failure classification without inferring one.

    Missing provenance/source artifacts are a consequence of a transport
    interruption and are not themselves a source failure.  A retry is blocked
    only by an explicit class (or a non-empty accounting failure list), which
    keeps the rule deterministic and allows the observed upstream 422/502 and
    overload failures to be replaced as a whole pair.
    """

    candidates: list[Any] = [record.get("failure_class"), record.get("retry_failure_class")]
    adapter_result = record.get("adapter_result")
    if isinstance(adapter_result, dict):
        candidates.extend(
            [adapter_result.get("failure_class"), adapter_result.get("retry_failure_class")]
        )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate in _NON_RETRYABLE_FAILURE_CLASSES:
            return candidate
    metrics = record.get("provider_metrics")
    if isinstance(metrics, dict):
        failures = metrics.get("accounting_failures")
        if isinstance(failures, list) and failures:
            return "accounting"
    source = record.get("source_proof")
    if isinstance(source, dict):
        if source.get("failure_class") == "source":
            return "source"
        if source.get("matches") is False:
            # A missing provenance file is expected when transport stopped
            # before an official result; an explicit resolved revision mismatch
            # (or a bare false verdict) is a source-integrity failure.
            if source.get("resolved_revision") not in (None, "") or "error" not in source:
                return "source"
    return None


def arm_retry_eligibility(record: Any) -> dict[str, Any]:
    """Apply the sealed schema-4 arm-level replacement predicate."""

    if not isinstance(record, dict):
        return {"eligible": False, "reason": "arm record is not an object"}
    adapter = record.get("adapter_result")
    if not isinstance(adapter, dict):
        return {"eligible": False, "reason": "adapter_result is missing"}
    if record.get("official_success") is not None:
        return {"eligible": False, "reason": "official outcome is present"}
    if adapter.get("official_success") is not None:
        return {"eligible": False, "reason": "adapter official outcome is present"}
    if adapter.get("status") != "incomplete_infrastructure":
        return {
            "eligible": False,
            "reason": "adapter_result.status is not incomplete_infrastructure",
        }
    cleanup = record.get("cleanup")
    if not isinstance(cleanup, dict) or cleanup.get("complete") is not True:
        return {"eligible": False, "reason": "cleanup is incomplete"}
    process_isolation = record.get("process_isolation")
    if (
        not isinstance(process_isolation, dict)
        or process_isolation.get("complete") is not True
    ):
        return {"eligible": False, "reason": "process isolation is incomplete"}
    failure_class = _explicit_failure_class(record)
    if failure_class is not None:
        return {
            "eligible": False,
            "reason": f"explicit non-retryable failure class: {failure_class}",
            "failure_class": failure_class,
        }
    return {"eligible": True, "reason": "provider infrastructure replacement is eligible"}


def pair_retry_eligibility(attempt: Any, expected: dict[str, Any]) -> dict[str, Any]:
    """A retry is possible only when *both* arms satisfy the predicate."""

    if not isinstance(attempt, dict):
        return {"eligible": False, "reason": "pair attempt is not an object", "arms": {}}
    arms = attempt.get("arms")
    if not isinstance(arms, dict):
        return {"eligible": False, "reason": "pair arms are missing", "arms": {}}
    arm_results = {
        policy: arm_retry_eligibility(arms.get(policy)) for policy in POLICIES
    }
    eligible = all(item["eligible"] for item in arm_results.values())
    return {
        "eligible": eligible,
        "reason": (
            "both arms are eligible for whole-pair replacement"
            if eligible
            else "whole-pair replacement is prohibited for at least one arm"
        ),
        "arms": arm_results,
        "registered_arm_order": expected.get("arm_order"),
    }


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
    if all(
        isinstance(item, dict)
        and (isinstance(item.get("arms"), dict) or isinstance(item.get("attempts"), list))
        for item in value
    ):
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


def _select_first_complete_attempt(
    block: dict[str, Any], expected: dict[str, Any], *, max_attempts: int
) -> tuple[dict[str, Any] | None, list[str], list[dict[str, Any]]]:
    """Select exactly the first complete pair and retain all attempts.

    A direct ``arms`` block is the schema-3 representation and is treated as a
    single immutable attempt.  Schema-4 wrappers carry an ``attempts`` list;
    later attempts are valid only after an eligible whole-pair infrastructure
    failure.  Any attempt after an ineligible failure is malformed rather than
    silently cherry-picked.
    """

    attempts_value = block.get("attempts")
    if not isinstance(attempts_value, list):
        return block, [], [block]
    if not attempts_value:
        return None, [f"{block.get('block_id')}: attempts are empty"], []
    errors: list[str] = []
    attempts: list[dict[str, Any]] = []
    selected: dict[str, Any] | None = None
    expected_block_id = expected["block_id"]
    for offset, raw_attempt in enumerate(attempts_value, start=1):
        if not isinstance(raw_attempt, dict):
            errors.append(f"{expected_block_id}: attempt {offset} is not an object")
            continue
        attempt = dict(raw_attempt)
        attempt_index = attempt.get("attempt_index", offset)
        attempt_id = attempt.get("attempt_id")
        expected_attempt_id = _attempt_id(expected_block_id, offset)
        if attempt_index != offset:
            errors.append(f"{expected_block_id}: attempt index is not deterministic")
        if attempt_id != expected_attempt_id:
            errors.append(f"{expected_block_id}: attempt id is not deterministic")
        attempts.append(attempt)
        detail, pair_errors = _pair_details(attempt, expected)
        complete = detail is not None and not pair_errors
        attempt["complete_pair"] = complete
        attempt["pair_errors"] = pair_errors
        if complete:
            if selected is None:
                selected = attempt
                if offset != len(attempts_value) and any(
                    isinstance(item, dict) for item in attempts_value[offset:]
                ):
                    errors.append(
                        f"{expected_block_id}: attempts exist after the first complete pair"
                    )
            else:
                errors.append(f"{expected_block_id}: multiple complete attempts")
            continue
        retry = pair_retry_eligibility(attempt, expected)
        attempt["retry_eligibility"] = retry
        is_last = offset == len(attempts_value)
        if not is_last:
            if not retry["eligible"]:
                errors.append(
                    f"{expected_block_id}: attempt {offset} was retried after an ineligible failure"
                )
        elif retry["eligible"] and len(attempts_value) < max_attempts:
            errors.append(
                f"{expected_block_id}: retry-eligible attempt ended before registered limit or completion"
            )
    if len(attempts) > max_attempts:
        errors.append(f"{expected_block_id}: attempt count exceeds registered limit")
    return selected, errors, attempts


def _schedule_lookup(
    prereg: dict[str, Any], source_lock: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    return {block["block_id"]: block for block in build_schedule(prereg, source_lock)}


def _registration_identity_errors(
    block: dict[str, Any], *, expected_sha256: str
) -> list[str]:
    """Reject persisted arms from a different immutable registration."""

    errors: list[str] = []
    candidates: list[Any] = [block]
    attempts = block.get("attempts")
    if isinstance(attempts, list):
        candidates.extend(attempts)
        for attempt in attempts:
            if isinstance(attempt, dict) and isinstance(attempt.get("arms"), dict):
                candidates.extend(attempt["arms"].values())
    if isinstance(block.get("arms"), dict):
        candidates.extend(block["arms"].values())
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        identity = candidate.get("identity")
        observed = (
            identity.get("preregistration_sha256")
            if isinstance(identity, dict)
            else candidate.get("registration_sha256", candidate.get("preregistration_sha256"))
        )
        if observed is not None and observed != expected_sha256:
            errors.append(
                f"{block.get('block_id')}: refusing to reinterpret artifacts from a different registration"
            )
    return sorted(set(errors))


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
        registration_file = _registration_path(prereg)
        identity_errors = _registration_identity_errors(
            block, expected_sha256=_sha256(registration_file)
        )
        if identity_errors:
            pair_errors.extend(identity_errors)
        selected, selection_errors, _attempts = _select_first_complete_attempt(
            block,
            schedule[block_id],
            max_attempts=_max_attempts(prereg),
        )
        if selection_errors:
            pair_errors.extend(selection_errors)
        detail, errors = (
            _pair_details(selected, schedule[block_id])
            if selected is not None
            else (None, [f"{block_id}: no complete paired attempt selected"])
        )
        if errors:
            pair_errors.extend(errors)
        if detail is None or identity_errors or selection_errors or errors:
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
    required_complete_blocks = int(
        prereg.get("required_complete_blocks", REQUIRED_COMPLETE_BLOCKS)
    )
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
    elif complete_count < required_complete_blocks:
        decision = "INCONCLUSIVE_REQUIRED_COMPLETE_BLOCKS_NOT_MET"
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
        "required_complete_blocks": required_complete_blocks,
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
        "support_requires_all_blocks": required_complete_blocks == MAX_BLOCKS,
    }


def _write_block(path: Path, value: dict[str, Any]) -> None:
    long_horizon.campaign.dump(path, value)


def _execute_pair_attempt(
    block: dict[str, Any],
    *,
    attempt_spec: dict[str, Any],
    output: Path,
    prereg: dict[str, Any],
    process_baseline: list[str],
) -> dict[str, Any]:
    """Execute both arms once in the sealed order and persist the attempt."""

    block_root = output / "blocks" / block["block_id"]
    if _max_attempts(prereg) > 1:
        attempt_root = block_root / attempt_spec["attempt_id"]
    else:
        # Keep schema-3 artifact paths byte-compatible for historical review.
        attempt_root = block_root
    attempt_root.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {
        key: block[key]
        for key in (
            "block_id",
            "block_index",
            "arm_order",
            "task_selectors",
            "seed_label",
            "seed_wired",
        )
    }
    result.update(
        {
            "attempt_index": attempt_spec["attempt_index"],
            "attempt_id": attempt_spec["attempt_id"],
            "registration_sha256": _sha256(_registration_path(prereg)),
            "status": "in_progress",
            "arms": {},
        }
    )
    _write_block(attempt_root / "attempt.json", result)
    for policy in block["arm_order"]:
        plan = attempt_spec["plans"][policy]
        try:
            record = long_horizon.execute_arm(
                plan,
                output=attempt_root,
                prereg=prereg,
                process_baseline=process_baseline,
                registration_path=_registration_path(prereg),
            )
        except Exception as error:  # noqa: BLE001 - retain failed attempts
            record = _failure_arm(plan, error)
        decorated = _decorate_arm(record, block, policy)
        decorated["attempt_index"] = attempt_spec["attempt_index"]
        decorated["attempt_id"] = attempt_spec["attempt_id"]
        result["arms"][policy] = decorated
        _write_block(attempt_root / "attempt.json", result)
    summary = analyze([result], prereg)
    result["status"] = (
        "complete_pair" if summary["complete_paired_blocks"] == 1 else "incomplete_pair"
    )
    result["pair_errors"] = summary["pair_errors"]
    _write_block(attempt_root / "attempt.json", result)
    return result


def _execute_one_block(
    block: dict[str, Any],
    *,
    output: Path,
    prereg: dict[str, Any],
    process_baseline: list[str],
) -> dict[str, Any]:
    """Execute a block, replacing only explicitly eligible whole-pair attempts."""

    block_root = output / "blocks" / block["block_id"]
    block_root.mkdir(parents=True, exist_ok=True)
    wrapper: dict[str, Any] = {
        key: block[key]
        for key in (
            "block_id",
            "block_index",
            "arm_order",
            "task_selectors",
            "seed_label",
            "seed_wired",
        )
    }
    wrapper.update(
        {
            "registration_sha256": _sha256(_registration_path(prereg)),
            "status": "in_progress",
            "attempts": [],
            "selected_attempt_index": None,
            "selected_attempt_id": None,
        }
    )
    _write_block(block_root / "block.json", wrapper)
    expected_attempts = block.get("attempts", [])
    max_attempts = _max_attempts(prereg)
    if not isinstance(expected_attempts, list) or len(expected_attempts) != max_attempts:
        raise ValueError(f"{block['block_id']}: sealed attempt schedule is malformed")
    for offset, attempt_spec in enumerate(expected_attempts, start=1):
        result = _execute_pair_attempt(
            block,
            attempt_spec=attempt_spec,
            output=output,
            prereg=prereg,
            process_baseline=process_baseline,
        )
        wrapper["attempts"].append(result)
        detail, pair_errors = _pair_details(result, block)
        complete = detail is not None and not pair_errors
        result["complete_pair"] = complete
        if complete:
            wrapper["selected_attempt_index"] = offset
            wrapper["selected_attempt_id"] = attempt_spec["attempt_id"]
            wrapper["arms"] = result["arms"]
            wrapper["status"] = "complete_pair"
            _write_block(block_root / "block.json", wrapper)
            break
        retry = pair_retry_eligibility(result, block)
        result["retry_eligibility"] = retry
        if not retry["eligible"] or offset >= max_attempts:
            wrapper["status"] = "incomplete_pair"
            wrapper["arms"] = result["arms"]
            _write_block(block_root / "block.json", wrapper)
            break
        # The next attempt is deterministic and already sealed in the JSON
        # registration; no ad-hoc task or arm order is generated here.
        _write_block(block_root / "block.json", wrapper)
    else:  # pragma: no cover - max_attempts is positive and loop always breaks
        wrapper["status"] = "incomplete_pair"
        _write_block(block_root / "block.json", wrapper)
    if wrapper["status"] != "complete_pair":
        wrapper.setdefault("arms", {})
    return wrapper


def _aggregate(
    prereg: dict[str, Any],
    run_id: str,
    blocks: list[dict[str, Any]],
    *,
    source_lock: dict[str, Any],
    finalization: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary = analyze(blocks, prereg, source_lock=source_lock)
    records: list[dict[str, Any]] = []
    attempt_records: list[dict[str, Any]] = []
    for block in blocks:
        attempts = block.get("attempts")
        candidates = attempts if isinstance(attempts, list) else [block]
        for attempt in candidates:
            if not isinstance(attempt, dict) or not isinstance(attempt.get("arms"), dict):
                continue
            for policy in block.get("arm_order", list(POLICIES)):
                record = attempt["arms"].get(policy)
                if not isinstance(record, dict):
                    continue
                records.append(record)
                attempt_records.append(
                    {
                        "block_id": block.get("block_id"),
                        "attempt_index": attempt.get("attempt_index", 1),
                        "attempt_id": attempt.get("attempt_id"),
                        "policy": policy,
                        "status": record.get("status"),
                        "official_success": record.get("official_success"),
                        "retry_eligibility": attempt.get("retry_eligibility"),
                    }
                )
    aggregate: dict[str, Any] = {
        "schema_version": prereg["schema_version"],
        "run_id": run_id,
        "preregistration_sha256": _sha256(_registration_path(prereg)),
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "registered_block_count": MAX_BLOCKS,
        "registered_trajectory_count": int(
            prereg.get("registered_trajectory_count", MAX_BLOCKS * len(POLICIES))
        ),
        "registered_pair_attempt_count": MAX_BLOCKS * _max_attempts(prereg),
        "blocks": blocks,
        "records": records,
        "attempt_records": attempt_records,
        "executed_pair_attempts": len(
            [
                attempt
                for block in blocks
                for attempt in (block.get("attempts", [block]) if isinstance(block, dict) else [])
                if isinstance(attempt, dict)
            ]
        ),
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


def _rebuild_attempt(
    block: dict[str, Any],
    attempt_spec: dict[str, Any],
    persisted: dict[str, Any] | None,
    *,
    output: Path,
    prereg: dict[str, Any],
) -> dict[str, Any]:
    """Rebuild one persisted attempt without rerunning network/provider work."""

    attempt_root = output / attempt_spec["attempt_id"] if _max_attempts(prereg) > 1 else output
    arms: dict[str, dict[str, Any]] = {}
    for policy in block["arm_order"]:
        plan = attempt_spec["plans"][policy]
        candidate = persisted.get("arms", {}).get(policy) if persisted else None
        raw = attempt_root / "raw" / policy
        isolated = attempt_root / "isolated" / policy
        required = (
            raw / "adapter_result.json",
            raw / "provider-events.json",
            raw / "provenance.json",
            raw / "progress.ndjson",
            isolated / "relay-ledger.json",
        )
        if isinstance(candidate, dict) and candidate.get("status") == "completed_official":
            rebuilt = candidate
        elif all(path.is_file() for path in required):
            try:
                rebuilt = long_horizon.rebuild_arm_from_artifacts(
                    plan,
                    output=attempt_root,
                    prereg=prereg,
                    registration_path=_registration_path(prereg),
                )
            except Exception as error:  # noqa: BLE001 - artifact failure is retained
                rebuilt = _failure_arm(plan, error)
        elif isinstance(candidate, dict):
            rebuilt = candidate
        else:
            rebuilt = _failure_arm(
                plan,
                ValueError(f"{policy} arm artifacts are missing"),
            )
        decorated = _decorate_arm(rebuilt, block, policy)
        decorated["attempt_index"] = attempt_spec["attempt_index"]
        decorated["attempt_id"] = attempt_spec["attempt_id"]
        arms[policy] = decorated
    result = {
        key: block[key]
        for key in (
            "block_id",
            "block_index",
            "arm_order",
            "task_selectors",
            "seed_label",
            "seed_wired",
        )
    }
    result.update(
        {
            "attempt_index": attempt_spec["attempt_index"],
            "attempt_id": attempt_spec["attempt_id"],
            "registration_sha256": _sha256(_registration_path(prereg)),
            "arms": arms,
        }
    )
    detail, errors = _pair_details(result, block)
    result["status"] = "complete_pair" if detail is not None and not errors else "incomplete_pair"
    result["pair_errors"] = errors
    if result["status"] != "complete_pair":
        result["retry_eligibility"] = pair_retry_eligibility(result, block)
    return result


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
    expected_sha = _sha256(_registration_path(prereg))
    if persisted is not None and _registration_identity_errors(
        persisted, expected_sha256=expected_sha
    ):
        raise ValueError(
            f"{block['block_id']}: refusing to reinterpret artifacts from a different registration"
        )
    scheduled_attempts = block.get("attempts", [])
    if not isinstance(scheduled_attempts, list):
        raise ValueError(f"{block['block_id']}: sealed attempt schedule is malformed")
    persisted_attempts = persisted.get("attempts", []) if persisted else []
    if _max_attempts(prereg) == 1 and not isinstance(persisted_attempts, list):
        persisted_attempts = []
    if _max_attempts(prereg) == 1:
        candidates = [persisted] if persisted is not None else []
    else:
        candidates = persisted_attempts if isinstance(persisted_attempts, list) else []
    attempts: list[dict[str, Any]] = []
    for index, attempt_spec in enumerate(scheduled_attempts, start=1):
        candidate = candidates[index - 1] if index <= len(candidates) else None
        if candidate is None and _max_attempts(prereg) > 1:
            # A foreground process can stop after flushing attempt.json but
            # before the parent block.json update.  Discover that durable
            # attempt rather than silently dropping it during finalization.
            attempt_path = block_root / attempt_spec["attempt_id"] / "attempt.json"
            if attempt_path.is_file():
                candidate = _load_json(attempt_path)
        if candidate is None:
            break
        if not isinstance(candidate, dict) or candidate.get("attempt_id", attempt_spec["attempt_id"]) != attempt_spec["attempt_id"]:
            raise ValueError(f"{block['block_id']}: persisted attempt schedule drifted")
        if _registration_identity_errors(candidate, expected_sha256=expected_sha):
            raise ValueError(
                f"{block['block_id']}: refusing to reinterpret artifacts from a different registration"
            )
        attempt = _rebuild_attempt(
            block,
            attempt_spec,
            candidate,
            output=block_root,
            prereg=prereg,
        )
        attempts.append(attempt)
        if attempt["status"] == "complete_pair":
            break
        retry = pair_retry_eligibility(attempt, block)
        if not retry["eligible"]:
            break
    result = {
        key: block[key]
        for key in (
            "block_id",
            "block_index",
            "arm_order",
            "task_selectors",
            "seed_label",
            "seed_wired",
        )
    }
    result.update(
        {
            "registration_sha256": expected_sha,
            "attempts": attempts,
            "selected_attempt_index": next(
                (item["attempt_index"] for item in attempts if item["status"] == "complete_pair"),
                None,
            ),
            "selected_attempt_id": next(
                (item["attempt_id"] for item in attempts if item["status"] == "complete_pair"),
                None,
            ),
            "status": "complete_pair" if any(
                item["status"] == "complete_pair" for item in attempts
            ) else "incomplete_pair",
        }
    )
    if attempts:
        selected = next(
            (item for item in attempts if item["status"] == "complete_pair"), attempts[-1]
        )
        result["arms"] = selected["arms"]
    else:
        result["arms"] = {}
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
