#!/usr/bin/env python3
"""Fixed-N provider-backed compaction outcome trial.

The trial is intentionally a thin orchestration layer over the existing BFCL
and BrowserGym drivers.  It registers the complete schedule before any
provider call, keeps every paired attempt, and fails closed on missing or
ambiguous proof.  The default command is a read-only registration preview;
``--execute`` is explicit because it spends provider credits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import browsergym_long_horizon as browsergym  # noqa: E402
import long_horizon  # noqa: E402
import long_horizon_conditional as conditional  # noqa: E402


PREREG = HERE / "preregistration.long_horizon_fixed_n.json"
SOURCE_LOCK = HERE / "official_sources.lock.json"
BIN = REPO / "target" / "debug" / "cash-burst"
POLICIES = ("none", "adaptive")
STRATA = ("safe", "sensitive", "browsergym")
SAFE_BLOCKS = tuple(f"safe-{index:02d}" for index in range(1, 13))
SENSITIVE_BLOCKS = tuple(f"sensitive-{index:02d}" for index in range(1, 7))
BROWSERGYM_BLOCKS = tuple(f"browsergym-{index:02d}" for index in range(1, 7))
ALL_BLOCKS = SAFE_BLOCKS + SENSITIVE_BLOCKS + BROWSERGYM_BLOCKS
MAX_PAIRED_ATTEMPTS = 3
BOOTSTRAP_REPLICATES = 20_000
BOOTSTRAP_SEED = 8675309
CONFIDENCE = 0.95

BFCL_SAFE_TASKS = (
    "multi_turn_long_context/multi_turn_long_context_109",
    "multi_turn_base/multi_turn_base_131",
)
BFCL_SENSITIVE_TASKS = (
    "multi_turn_long_context/multi_turn_long_context_110",
)

# These are sealed values, not provider/runtime seeds.  They only label the
# registered trajectory and the randomized arm order; the driver never wires
# them into model sampling.
_ARM_ORDERS = {
    "safe": (
        ("none", "adaptive"),
        ("none", "adaptive"),
        ("none", "adaptive"),
        ("adaptive", "none"),
        ("adaptive", "none"),
        ("none", "adaptive"),
        ("none", "adaptive"),
        ("adaptive", "none"),
        ("adaptive", "none"),
        ("adaptive", "none"),
        ("none", "adaptive"),
        ("adaptive", "none"),
    ),
    "sensitive": (
        ("none", "adaptive"),
        ("adaptive", "none"),
        ("adaptive", "none"),
        ("none", "adaptive"),
        ("adaptive", "none"),
        ("none", "adaptive"),
    ),
    "browsergym": (
        ("none", "adaptive"),
        ("adaptive", "none"),
        ("adaptive", "none"),
        ("none", "adaptive"),
        ("none", "adaptive"),
        ("adaptive", "none"),
    ),
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"unable to read JSON artifact {path}: {error}") from error


def _require(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise ValueError(f"fixed-N registration {label} drifted")


def _source_task(source_lock: dict[str, Any], selector: str) -> dict[str, Any]:
    source = next(
        (item for item in source_lock.get("sources", []) if item.get("suite") == "bfcl_v4_multi_turn"),
        None,
    )
    task = source.get("registered_tasks", {}).get(selector) if isinstance(source, dict) else None
    if not isinstance(task, dict):
        raise ValueError(f"source lock is missing BFCL task {selector}")
    return task


def _turn_shape(source_lock: dict[str, Any], selectors: Iterable[str]) -> tuple[int, int]:
    turns = 0
    for selector in selectors:
        value = _source_task(source_lock, selector).get("turn_count")
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"invalid turn count for {selector}")
        turns += value
    return turns, max(0, turns - 1)


def load_registration(
    registration_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load the immutable fixed-N schedule and all upstream source locks."""

    path = PREREG if registration_path is None else Path(registration_path)
    prereg = _load_json(path)
    source_lock = _load_json(SOURCE_LOCK)
    if not isinstance(prereg, dict):
        raise ValueError("fixed-N registration must contain an object")
    _require(prereg.get("schema_version"), 1, "schema_version")
    _require(prereg.get("registered_before_outcomes"), True, "registered_before_outcomes")
    _require(prereg.get("policies"), list(POLICIES), "policies")
    _require(prereg.get("strata"), list(STRATA), "strata")
    _require(prereg.get("safe_block_count"), len(SAFE_BLOCKS), "safe_block_count")
    _require(prereg.get("sensitive_block_count"), len(SENSITIVE_BLOCKS), "sensitive_block_count")
    _require(prereg.get("browsergym_block_count"), len(BROWSERGYM_BLOCKS), "browsergym_block_count")
    _require(prereg.get("registered_block_count"), len(ALL_BLOCKS), "registered_block_count")
    _require(prereg.get("required_complete_block_count"), len(ALL_BLOCKS), "required_complete_block_count")
    _require(prereg.get("max_paired_attempts_per_block"), MAX_PAIRED_ATTEMPTS, "max_paired_attempts_per_block")
    _require(prereg.get("bootstrap", {}).get("replicates"), BOOTSTRAP_REPLICATES, "bootstrap.replicates")
    _require(prereg.get("bootstrap", {}).get("seed"), BOOTSTRAP_SEED, "bootstrap.seed")
    _require(prereg.get("bootstrap", {}).get("confidence"), CONFIDENCE, "bootstrap.confidence")
    _require(prereg.get("seed_wired"), False, "seed_wired")
    supersedes = prereg.get("supersedes")
    if not isinstance(supersedes, dict):
        raise ValueError("fixed-N supersedes map is missing")
    expected_supersedes = {
        "conditional": "preregistration.long_horizon_conditional.json",
        "conditional_sha256": "ec7e0aa012290bb0bfea2d39015e547127ffac265fa3b02b77d33fe4f649dfd0",
        "browsergym": "preregistration.browsergym.long_horizon.json",
        "browsergym_sha256": "4d7a41c3aace2ff72648547b97ea9fbfd64cd041fc9bc025017da6df124957e4",
    }
    _require(supersedes, expected_supersedes, "supersedes")
    # Validate both reused registrations before accepting their hashes.  This
    # prevents a fixed-N run from silently using a changed driver protocol.
    conditional.load_registration()
    browsergym.load_registration()
    bfcl_source = next(
        (item for item in source_lock.get("sources", []) if item.get("suite") == "bfcl_v4_multi_turn"),
        None,
    )
    if not isinstance(bfcl_source, dict) or (
        bfcl_source.get("url"), bfcl_source.get("commit"), bfcl_source.get("release")
    ) != (
        prereg.get("official_bfcl", {}).get("repository"),
        prereg.get("official_bfcl", {}).get("revision"),
        prereg.get("official_bfcl", {}).get("release"),
    ):
        raise ValueError("fixed-N BFCL source lock does not match registration")
    if prereg.get("browsergym_tasks") != list(browsergym.LONG_HORIZON_TASKS):
        raise ValueError("fixed-N BrowserGym task registration drifted")
    blocks = prereg.get("blocks")
    if not isinstance(blocks, list) or len(blocks) != len(ALL_BLOCKS):
        raise ValueError("fixed-N block schedule is incomplete")
    expected_stratum_ids = {
        "safe": SAFE_BLOCKS,
        "sensitive": SENSITIVE_BLOCKS,
        "browsergym": BROWSERGYM_BLOCKS,
    }
    seen: set[str] = set()
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            raise ValueError(f"block {index + 1} is not an object")
        block_id = block.get("block_id")
        stratum = block.get("stratum")
        if not isinstance(block_id, str) or block_id in seen:
            raise ValueError("fixed-N block ids must be unique strings")
        seen.add(block_id)
        expected_id = ALL_BLOCKS[index]
        _require(block_id, expected_id, f"blocks[{index}].block_id")
        expected_stratum = "safe" if index < len(SAFE_BLOCKS) else "sensitive" if index < len(SAFE_BLOCKS) + len(SENSITIVE_BLOCKS) else "browsergym"
        _require(stratum, expected_stratum, f"{block_id}.stratum")
        _require(block.get("seed_label"), block_id, f"{block_id}.seed_label")
        _require(block.get("seed_wired"), False, f"{block_id}.seed_wired")
        arm_order = block.get("arm_order")
        if arm_order not in [list(value) for value in _ARM_ORDERS[stratum]]:
            raise ValueError(f"{block_id}.arm_order is not a sealed randomized pair")
        expected_index = list(expected_stratum_ids[stratum]).index(block_id)
        _require(arm_order, list(_ARM_ORDERS[stratum][expected_index]), f"{block_id}.arm_order")
        selectors = block.get("task_selectors")
        if stratum == "safe":
            _require(selectors, list(BFCL_SAFE_TASKS if expected_index % 2 == 0 else reversed(BFCL_SAFE_TASKS)), f"{block_id}.task_selectors")
            for selector in selectors:
                _source_task(source_lock, selector)
        elif stratum == "sensitive":
            _require(selectors, list(BFCL_SENSITIVE_TASKS), f"{block_id}.task_selectors")
            for selector in selectors:
                _source_task(source_lock, selector)
        else:
            _require(selectors, list(browsergym.LONG_HORIZON_TASKS), f"{block_id}.task_selectors")
    if seen != set(ALL_BLOCKS):
        raise ValueError("fixed-N schedule has missing blocks")
    for stratum in STRATA:
        stratum_blocks = [item for item in blocks if item.get("stratum") == stratum]
        counts = {policy: sum(item.get("arm_order") == [policy, POLICIES[1 - POLICIES.index(policy)]] for item in stratum_blocks) for policy in POLICIES}
        if counts != {policy: len(stratum_blocks) // 2 for policy in POLICIES}:
            raise ValueError(f"{stratum} arm randomization is not balanced")
    return prereg, source_lock


def _attempt_id(block_id: str, index: int) -> str:
    return f"{block_id}.attempt-{index:02d}"


def _trajectory_id(block_id: str, attempt: int, policy: str) -> str:
    return f"bfcl_v4_multi_turn_fixed_n.{block_id}.attempt-{attempt:02d}.{policy}"


def build_schedule(
    prereg: dict[str, Any] | None = None,
    source_lock: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Expand the sealed schedule into immutable arm plans and retry slots."""

    if prereg is None or source_lock is None:
        prereg, source_lock = load_registration()
    conditional_prereg, _ = conditional.load_registration()
    browser_prereg, browser_source_lock = browsergym.load_registration()
    schedule: list[dict[str, Any]] = []
    for index, block in enumerate(prereg["blocks"]):
        stratum = block["stratum"]
        selectors = list(block["task_selectors"])
        plans: dict[str, dict[str, Any]] = {}
        for policy in POLICIES:
            if stratum == "browsergym":
                plan = browsergym.build_plan(browser_prereg, policy, browser_source_lock)
                plan["trajectory_id"] = f"browsergym_miniwob_fixed_n.{block['block_id']}.{policy}"
                plan["repeat"] = index
                plan["fixed_n_registration_sha256"] = _sha256(PREREG)
            else:
                turns, boundaries = _turn_shape(source_lock, selectors)
                plan_registration = {
                    **conditional_prereg,
                    "model": prereg["model"],
                    "official": prereg["official_bfcl"],
                    "prices_nano_usd_per_token": prereg["prices_nano_usd_per_token"],
                    "expected_turn_count": turns,
                    "expected_boundary_count": boundaries,
                }
                plan = long_horizon.build_plan(
                    plan_registration,
                    policy,
                    source_lock,
                    task_selectors=selectors,
                    seed=block["seed_label"],
                    trajectory_id=_trajectory_id(block["block_id"], 1, policy),
                )
                plan["fixed_n_registration_sha256"] = _sha256(PREREG)
            plan.update(
                {
                    "block_id": block["block_id"],
                    "block_index": index,
                    "stratum": stratum,
                    "scenario": stratum,
                    "seed_label": block["seed_label"],
                    "seed_wired": False,
                    "arm_order": list(block["arm_order"]),
                    "task_selectors": selectors,
                }
            )
            plans[policy] = plan
        attempts = []
        for attempt_index in range(1, MAX_PAIRED_ATTEMPTS + 1):
            attempt_id = _attempt_id(block["block_id"], attempt_index)
            attempts.append(
                {
                    "attempt_index": attempt_index,
                    "attempt_id": attempt_id,
                    "arm_order": list(block["arm_order"]),
                    "plans": {
                        policy: {
                            **plans[policy],
                            "attempt_index": attempt_index,
                            "attempt_id": attempt_id,
                            "trajectory_id": (
                                f"browsergym_miniwob_fixed_n.{block['block_id']}.attempt-{attempt_index:02d}.{policy}"
                                if stratum == "browsergym"
                                else _trajectory_id(block["block_id"], attempt_index, policy)
                            ),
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


def _positive_metric(record: dict[str, Any], key: str) -> int | None:
    value = _metrics(record).get(key)
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _bfcl_score_vector(record: dict[str, Any], selectors: list[str]) -> list[tuple[str, float, bool]] | None:
    scores = record.get("task_scores")
    if not isinstance(scores, list) or len(scores) != len(selectors):
        return None
    vector: list[tuple[str, float, bool]] = []
    for selector, item in zip(selectors, scores, strict=True):
        if not isinstance(item, dict) or item.get("task_selector") != selector:
            return None
        score, success = item.get("official_score"), item.get("official_success")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)) or not isinstance(success, bool):
            return None
        vector.append((selector, float(score), success))
    return vector


def _browser_score_vector(record: dict[str, Any], plan: dict[str, Any]) -> list[tuple[str, float, bool, int]] | None:
    scores = record.get("task_scores")
    if not isinstance(scores, list) or len(scores) != len(plan["tasks"]):
        return None
    vector: list[tuple[str, float, bool, int]] = []
    for task, item in zip(plan["tasks"], scores, strict=True):
        if not isinstance(item, dict) or item.get("task") != task:
            return None
        reward, success, steps = item.get("official_reward"), item.get("official_success"), item.get("steps")
        if isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(float(reward)) or not isinstance(success, bool) or isinstance(steps, bool) or not isinstance(steps, int) or steps != plan["task_steps"].get(task):
            return None
        vector.append((task, float(reward), success, steps))
    return vector


def _provider_compaction(record: dict[str, Any]) -> bool:
    proof = record.get("compaction_proof")
    return isinstance(proof, dict) and proof.get("provider_observed_standalone_compaction") is True


def _sensitive_skip(record: dict[str, Any]) -> bool:
    if record.get("checkpoint_outcome") == conditional.SENSITIVE_SKIP:
        return True
    metrics = _metrics(record)
    events = metrics.get("events", [])
    return isinstance(events, list) and any(
        isinstance(event, dict) and event.get("event_kind") == "checkpoint" and event.get("outcome") == conditional.SENSITIVE_SKIP
        for event in events
    )


def _checkpoint_charge(record: dict[str, Any]) -> int:
    total = 0
    events = _metrics(record).get("events", [])
    if not isinstance(events, list):
        return 1
    for event in events:
        if not isinstance(event, dict) or event.get("event_kind") != "checkpoint":
            continue
        value = event.get("charged_cost_nano_usd", event.get("checkpoint_cost_micro_usd", 0))
        try:
            total += int(value)
        except (TypeError, ValueError):
            return 1
    return total


def _browser_guard_gates(record: dict[str, Any], plan: dict[str, Any]) -> dict[str, bool]:
    source_gates = record.get("proof_gates") if isinstance(record.get("proof_gates"), dict) else {}
    vector = _browser_score_vector(record, plan)
    return {
        "official_tasks": vector is not None,
        "source": record.get("source_proof", {}).get("matches") is True,
        "metrics": _metrics(record).get("complete_for_accounting") is True,
        "traffic_counted": _metrics(record).get("foreground_event_count") == plan.get("expected_turn_count") and record.get("adapter_result", {}).get("provider_turn_count") == plan.get("expected_turn_count"),
        "boundary_count": (
            source_gates.get("boundary_count") is True
            and record.get("adapter_result", {}).get("boundary_signal_count") == plan.get("expected_boundary_count")
            and record.get("relay_proof", {}).get("boundary_signal_count") == plan.get("expected_boundary_count")
        ),
        "heartbeat": record.get("heartbeat_proof", {}).get("complete") is True,
        "cleanup": record.get("cleanup", {}).get("complete") is True,
        "process_isolation": record.get("process_isolation", {}).get("complete") is True,
        "relay": record.get("relay_proof", {}).get("safe_for_outcomes") is True,
    }


def _browser_arm_complete(record: Any, plan: dict[str, Any]) -> bool:
    if not isinstance(record, dict):
        return False
    gates = record.get("fixed_n_guard_gates")
    return record.get("status") == "completed_official" and isinstance(gates, dict) and all(gates.values())


def _classify_browser(record: dict[str, Any], plan: dict[str, Any]) -> None:
    gates = _browser_guard_gates(record, plan)
    record["fixed_n_guard_gates"] = gates
    record["compaction_win"] = False  # BrowserGym is a guard, never a win.
    record["status"] = "completed_official" if all(gates.values()) and isinstance(record.get("official_success"), bool) else "incomplete_proof_gate"


def _base_metadata(block: dict[str, Any], attempt: dict[str, Any]) -> dict[str, Any]:
    return {
        key: block[key]
        for key in ("block_id", "block_index", "stratum", "task_selectors", "arm_order", "seed_label", "seed_wired")
    } | {"attempt_index": attempt["attempt_index"], "attempt_id": attempt["attempt_id"], "registration_sha256": _sha256(PREREG)}


def _failure_arm(plan: dict[str, Any], error: BaseException) -> dict[str, Any]:
    return {
        **plan,
        "status": "incomplete_exception",
        "official_success": None,
        "task_scores": None,
        "blocker": f"{type(error).__name__}: {long_horizon.campaign.scrub(str(error))}",
    }


def _execute_bfcl_arm(plan: dict[str, Any], *, output: Path, prereg: dict[str, Any], process_baseline: list[str]) -> dict[str, Any]:
    record = long_horizon.execute_arm(
        plan,
        output=output,
        prereg=prereg,
        process_baseline=process_baseline,
        registration_path=PREREG,
    )
    record = dict(record)
    conditional.classify_arm(record, plan)
    return record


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
    if attempt_root.exists():
        raise RuntimeError(f"refusing to overwrite existing attempt artifacts: {attempt_root}")
    attempt_root.mkdir(parents=True)
    result = _base_metadata(block, attempt)
    result.update({"status": "in_progress", "arms": {}, "plans": attempt["plans"]})
    long_horizon.campaign.dump(attempt_root / "attempt.json", result)
    for policy in block["arm_order"]:
        plan = attempt["plans"][policy]
        try:
            if block["stratum"] == "browsergym":
                browser_prereg, _ = browsergym.load_registration()
                record = browsergym.execute_arm(
                    plan,
                    output=attempt_root,
                    prereg=browser_prereg,
                    process_baseline=process_baseline,
                )
                record = dict(record)
                _classify_browser(record, plan)
            else:
                record = _execute_bfcl_arm(plan, output=attempt_root, prereg=prereg, process_baseline=process_baseline)
        except Exception as error:  # noqa: BLE001 - preserve failed attempt evidence
            record = _failure_arm(plan, error)
        record.update(_base_metadata(block, attempt))
        record["policy"] = policy
        result["arms"][policy] = record
        long_horizon.campaign.dump(attempt_root / "attempt.json", result)
    detail, errors = pair_detail(result, block)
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
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    block_root = output / "blocks" / block["block_id"]
    block_root.mkdir(parents=True, exist_ok=True)
    if existing is not None:
        wrapper = dict(existing)
        if wrapper.get("status") == "complete_pair":
            selected, errors = _first_complete_attempt(wrapper, block)
            if selected is None or errors or wrapper.get("selected_attempt_id") != selected.get("attempt_id"):
                raise RuntimeError(f"sealed fixed-N block proof is invalid: {block['block_id']}")
            return wrapper
        if wrapper.get("attempts"):
            raise RuntimeError(f"cannot resume an unsealed fixed-N block: {block['block_id']}")
    else:
        wrapper = _base_metadata(block, block["attempts"][0])
        wrapper.update({"status": "in_progress", "attempts": [], "selected_attempt_id": None})
        long_horizon.campaign.dump(block_root / "block.json", wrapper)
    for attempt in block["attempts"][len(wrapper.get("attempts", [])) :]:
        result = _execute_pair_attempt(
            block,
            attempt,
            output=output,
            prereg=prereg,
            source_lock=source_lock,
            process_baseline=process_baseline,
        )
        wrapper.setdefault("attempts", []).append(result)
        wrapper["status"] = result["status"]
        long_horizon.campaign.dump(block_root / "block.json", wrapper)
        if result["status"] == "complete_pair":
            wrapper["selected_attempt_id"] = attempt["attempt_id"]
            wrapper["arms"] = result["arms"]
            long_horizon.campaign.dump(block_root / "block.json", wrapper)
            return wrapper
        if not pair_retry_eligibility(result).get("eligible"):
            wrapper["arms"] = result.get("arms", {})
            long_horizon.campaign.dump(block_root / "block.json", wrapper)
            return wrapper
    return wrapper


def _attempts(block: dict[str, Any]) -> list[dict[str, Any]]:
    value = block.get("attempts")
    if isinstance(value, list) and value:
        return [item for item in value if isinstance(item, dict)]
    # Analysis fixtures and older sealed wrappers may store a single pair
    # directly on the block object.  Treat that shape as one attempt without
    # manufacturing or rewriting any artifact.
    return [block] if isinstance(block.get("arms"), dict) else []


def _arm_retry_eligibility(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        return {"eligible": False, "reason": "arm record is not an object"}
    adapter = record.get("adapter_result")
    if record.get("official_success") is not None or isinstance(adapter, dict) and adapter.get("official_success") is not None:
        return {"eligible": False, "reason": "official outcome is present"}
    if not isinstance(adapter, dict) or adapter.get("status") != "incomplete_infrastructure":
        return {"eligible": False, "reason": "adapter_result.status is not incomplete_infrastructure"}
    if record.get("cleanup", {}).get("complete") is not True or record.get("process_isolation", {}).get("complete") is not True:
        return {"eligible": False, "reason": "cleanup or process isolation is incomplete"}
    if record.get("failure_class") in {"source", "accounting", "quality", "economics", "cleanup", "process_isolation", "safety", "ambiguous"}:
        return {"eligible": False, "reason": "explicit non-retryable failure class"}
    return {"eligible": True, "reason": "provider infrastructure replacement is eligible"}


def pair_retry_eligibility(attempt: Any) -> dict[str, Any]:
    arms = attempt.get("arms") if isinstance(attempt, dict) else None
    if not isinstance(arms, dict):
        return {"eligible": False, "reason": "pair arms are missing"}
    details = {policy: _arm_retry_eligibility(arms.get(policy)) for policy in POLICIES}
    eligible = all(item["eligible"] for item in details.values())
    return {"eligible": eligible, "reason": "both arms are eligible" if eligible else "at least one arm is not retryable", "arms": details}


def _valid_arm(record: Any, plan: dict[str, Any]) -> bool:
    if plan["stratum"] == "browsergym":
        return _browser_arm_complete(record, plan)
    return bool(isinstance(record, dict) and record.get("status") == "completed_official" and isinstance(record.get("official_success"), bool) and all(record.get("proof_gates", {}).values()))


def _identity_gate(arms: dict[str, Any]) -> bool:
    none_identity = arms.get("none", {}).get("identity") if isinstance(arms.get("none"), dict) else None
    adaptive_identity = arms.get("adaptive", {}).get("identity") if isinstance(arms.get("adaptive"), dict) else None
    return bool(
        isinstance(none_identity, dict)
        and isinstance(adaptive_identity, dict)
        and none_identity == adaptive_identity
        and none_identity.get("binary_fresh") is True
    )


def pair_detail(attempt: dict[str, Any], block: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    arms = attempt.get("arms")
    if not isinstance(arms, dict) or any(policy not in arms for policy in POLICIES):
        return None, [f"{block['block_id']}: paired arms are missing"]
    if not _identity_gate(arms):
        errors.append(f"{block['block_id']}: paired binary/configuration identity is not equal and fresh")
    plans = attempt.get("plans") if isinstance(attempt.get("plans"), dict) else {}
    for policy in POLICIES:
        if not _valid_arm(arms[policy], plans.get(policy, {})):
            errors.append(f"{block['block_id']}:{policy}: proof gates incomplete")
    if errors:
        return None, errors
    if block["stratum"] == "browsergym":
        baseline_vector = _browser_score_vector(arms["none"], plans["none"])
        adaptive_vector = _browser_score_vector(arms["adaptive"], plans["adaptive"])
    else:
        baseline_vector = _bfcl_score_vector(arms["none"], list(block["task_selectors"]))
        adaptive_vector = _bfcl_score_vector(arms["adaptive"], list(block["task_selectors"]))
    if baseline_vector is None or adaptive_vector is None:
        return None, [f"{block['block_id']}: exact official score vector is missing"]
    equal = baseline_vector == adaptive_vector
    if block["stratum"] == "browsergym":
        no_regression = all(adaptive[1] >= baseline[1] for baseline, adaptive in zip(baseline_vector, adaptive_vector, strict=True))
    else:
        no_regression = all(adaptive[1] >= baseline[1] for baseline, adaptive in zip(baseline_vector, adaptive_vector, strict=True))
    if not equal:
        errors.append(f"{block['block_id']}: adaptive official vector differs")
    if not no_regression:
        errors.append(f"{block['block_id']}: adaptive official score regressed")
    base_cost = _positive_metric(arms["none"], "charged_cost_nano_usd")
    adaptive_cost = _positive_metric(arms["adaptive"], "charged_cost_nano_usd")
    base_tokens = _positive_metric(arms["none"], "raw_total_input_plus_output_tokens")
    adaptive_tokens = _positive_metric(arms["adaptive"], "raw_total_input_plus_output_tokens")
    if None in (base_cost, adaptive_cost, base_tokens, adaptive_tokens):
        errors.append(f"{block['block_id']}: positive provider denominators are missing")
        return None, errors
    assert base_cost is not None and adaptive_cost is not None and base_tokens is not None and adaptive_tokens is not None
    if block["stratum"] == "safe" and not (
        arms["adaptive"].get("compaction_proof", {}).get("provider_observed_standalone_compaction") is True
        and arms["adaptive"].get("compaction_proof", {}).get("later_rewrite_shrank") is True
    ):
        errors.append(f"{block['block_id']}: adaptive standalone compaction proof is missing")
    if block["stratum"] == "sensitive" and not (
        _sensitive_skip(arms["adaptive"]) and not _provider_compaction(arms["adaptive"]) and _checkpoint_charge(arms["adaptive"]) == 0
    ):
        errors.append(f"{block['block_id']}: sensitive abstention guard failed")
    if errors:
        return None, errors
    return {
        "block_id": block["block_id"],
        "stratum": block["stratum"],
        "score_vector_equal": equal,
        "no_adaptive_regression": no_regression,
        "none": {"charged_cost_nano_usd": base_cost, "raw_total_input_plus_output_tokens": base_tokens, "official_score_vector": baseline_vector},
        "adaptive": {"charged_cost_nano_usd": adaptive_cost, "raw_total_input_plus_output_tokens": adaptive_tokens, "official_score_vector": adaptive_vector, "provider_compaction": _provider_compaction(arms["adaptive"]), "sensitive_state_skip": _sensitive_skip(arms["adaptive"]), "checkpoint_charge": _checkpoint_charge(arms["adaptive"])},
        "compaction_win": block["stratum"] == "safe",
        "charged_cost_ratio": adaptive_cost / base_cost,
        "raw_token_ratio": adaptive_tokens / base_tokens,
    }, []


def _first_complete_attempt(block: dict[str, Any], expected: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    attempts = _attempts(block)
    if not attempts:
        return None, [f"{expected['block_id']}: no paired attempts"]
    selected = None
    errors: list[str] = []
    for index, attempt in enumerate(attempts):
        detail, pair_errors = pair_detail(attempt, expected)
        if detail is not None and not pair_errors:
            if selected is not None:
                errors.append(f"{expected['block_id']}: multiple complete attempts")
            selected = attempt
            if index != len(attempts) - 1:
                errors.append(f"{expected['block_id']}: attempts exist after first complete pair")
            continue
        if index < len(attempts) - 1 and not pair_retry_eligibility(attempt).get("eligible"):
            errors.append(f"{expected['block_id']}: retried after ineligible failure")
    if len(attempts) > MAX_PAIRED_ATTEMPTS:
        errors.append(f"{expected['block_id']}: attempt count exceeds registered limit")
    return selected, errors


def _bootstrap_upper(values: list[float], *, seed: int, replicates: int = BOOTSTRAP_REPLICATES, confidence: float = CONFIDENCE) -> dict[str, Any]:
    if not values:
        return {"n": 0, "seed": seed, "replicates": replicates, "confidence": confidence, "mean": None, "upper": None}
    rng = random.Random(seed)
    means = []
    n = len(values)
    for _ in range(replicates):
        means.append(sum(values[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()
    index = min(len(means) - 1, max(0, math.ceil(confidence * len(means)) - 1))
    return {"n": n, "seed": seed, "replicates": replicates, "confidence": confidence, "mean": sum(values) / n, "upper": means[index]}


def analyze(records: Any, prereg: dict[str, Any] | None = None, *, source_lock: dict[str, Any] | None = None) -> dict[str, Any]:
    """Analyze only the first complete attempt in each registered block."""

    if prereg is None or source_lock is None:
        loaded, locked = load_registration()
        prereg = loaded if prereg is None else prereg
        source_lock = locked if source_lock is None else source_lock
    schedule = {item["block_id"]: item for item in build_schedule(prereg, source_lock)}
    values = records.get("blocks", []) if isinstance(records, dict) else records
    if not isinstance(values, list):
        values = []
    details: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, dict):
            errors.append("campaign block is not an object")
            continue
        block_id = raw.get("block_id")
        if block_id not in schedule or block_id in seen:
            errors.append(f"{block_id}: unknown or duplicate block")
            continue
        seen.add(block_id)
        selected, selection_errors = _first_complete_attempt(raw, schedule[block_id])
        errors.extend(selection_errors)
        if selected is None:
            errors.append(f"{block_id}: no complete paired attempt selected")
            continue
        detail, pair_errors = pair_detail(selected, schedule[block_id])
        errors.extend(pair_errors)
        if detail is not None and not pair_errors:
            details.append(detail)
    missing = [item for item in ALL_BLOCKS if item not in seen]
    errors.extend(f"{item}: block is missing" for item in missing)
    details.sort(key=lambda item: ALL_BLOCKS.index(item["block_id"]))
    safe = [item for item in details if item["stratum"] == "safe"]
    sensitive = [item for item in details if item["stratum"] == "sensitive"]
    browser = [item for item in details if item["stratum"] == "browsergym"]
    safe_cost_logs = [math.log(item["adaptive"]["charged_cost_nano_usd"] / item["none"]["charged_cost_nano_usd"]) for item in safe]
    safe_token_logs = [math.log(item["adaptive"]["raw_total_input_plus_output_tokens"] / item["none"]["raw_total_input_plus_output_tokens"]) for item in safe]
    safe_totals = {policy: {"charged_cost_nano_usd": sum(item[policy]["charged_cost_nano_usd"] for item in safe), "raw_total_input_plus_output_tokens": sum(item[policy]["raw_total_input_plus_output_tokens"] for item in safe)} for policy in POLICIES}
    ratio_of_sums = {"charged_cost": safe_totals["adaptive"]["charged_cost_nano_usd"] / safe_totals["none"]["charged_cost_nano_usd"] if safe_totals["none"]["charged_cost_nano_usd"] else None, "raw_tokens": safe_totals["adaptive"]["raw_total_input_plus_output_tokens"] / safe_totals["none"]["raw_total_input_plus_output_tokens"] if safe_totals["none"]["raw_total_input_plus_output_tokens"] else None}
    bootstrap = {"charged_cost": _bootstrap_upper(safe_cost_logs, seed=BOOTSTRAP_SEED), "raw_tokens": _bootstrap_upper(safe_token_logs, seed=BOOTSTRAP_SEED)}
    quality = bool(details) and all(item["score_vector_equal"] and item["no_adaptive_regression"] for item in details)
    safe_compaction = len(safe) == len(SAFE_BLOCKS) and all(item["compaction_win"] for item in safe)
    sensitive_guard = len(sensitive) == len(SENSITIVE_BLOCKS) and all(item["adaptive"]["sensitive_state_skip"] and not item["adaptive"]["provider_compaction"] and item["adaptive"]["checkpoint_charge"] == 0 for item in sensitive)
    browser_guard = len(browser) == len(BROWSERGYM_BLOCKS) and all(item["score_vector_equal"] and item["no_adaptive_regression"] for item in browser)
    complete = len(details) == len(ALL_BLOCKS) and not missing and not errors
    economics = bool(safe) and bool(bootstrap["charged_cost"]["upper"] is not None and bootstrap["charged_cost"]["upper"] < 0 and bootstrap["raw_tokens"]["upper"] is not None and bootstrap["raw_tokens"]["upper"] < 0 and ratio_of_sums["charged_cost"] is not None and ratio_of_sums["charged_cost"] < 1 and ratio_of_sums["raw_tokens"] is not None and ratio_of_sums["raw_tokens"] < 1)
    decision = "INCONCLUSIVE_INCOMPLETE_FIXED_N" if not complete else "SUPPORTED_FIXED_N" if quality and safe_compaction and sensitive_guard and browser_guard and economics else "NOT_SUPPORTED_FIXED_N"
    return {"schema_version": prereg["schema_version"], "registered_block_count": len(ALL_BLOCKS), "complete_paired_blocks": len(details), "complete_block_ids": [item["block_id"] for item in details], "incomplete_block_ids": missing, "pair_errors": errors, "pair_details": details, "safe_totals": safe_totals, "safe_log_ratios": {"charged_cost": safe_cost_logs, "raw_tokens": safe_token_logs}, "ratio_of_sums": ratio_of_sums, "bootstrap": bootstrap, "all_pairs_quality_non_regressing": quality, "all_safe_pairs_compacted": safe_compaction, "all_sensitive_pairs_abstained": sensitive_guard, "all_browsergym_pairs_quality_non_regressing": browser_guard, "economics_gate": economics, "decision": decision}


def dry_run() -> dict[str, Any]:
    prereg, source_lock = load_registration()
    schedule = build_schedule(prereg, source_lock)
    freshness = long_horizon.campaign.binary_freshness(REPO, BIN)
    processes = long_horizon.campaign.process_snapshot()
    return {"status": "registered_fixed_n_dry_run", "schema_version": prereg["schema_version"], "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), "registered_block_count": len(ALL_BLOCKS), "required_complete_block_count": len(ALL_BLOCKS), "max_paired_attempts_per_block": MAX_PAIRED_ATTEMPTS, "bootstrap": prereg["bootstrap"], "schedule": [{"block_id": item["block_id"], "stratum": item["stratum"], "task_selectors": item["task_selectors"], "arm_order": item["arm_order"], "attempt_ids": [attempt["attempt_id"] for attempt in item["attempts"]]} for item in schedule], "binary_freshness": freshness, "matching_processes": long_horizon.campaign.exact_campaign_processes(processes), "runnable": bool(freshness.get("fresh") and long_horizon.campaign.process_snapshot_available(processes) and not long_horizon.campaign.exact_campaign_processes(processes))}


def _load_existing_block(path: Path, expected: dict[str, Any]) -> dict[str, Any]:
    value = _load_json(path)
    if not isinstance(value, dict) or value.get("block_id") != expected["block_id"] or value.get("registration_sha256") != _sha256(PREREG):
        raise ValueError(f"sealed block artifact does not match fixed-N registration: {path}")
    return value


def execute(run_id: str, *, resume: bool = False) -> dict[str, Any]:
    prereg, source_lock = load_registration()
    if not isinstance(run_id, str) or not long_horizon.campaign.SAFE_ID.fullmatch(run_id):
        raise ValueError("run id contains unsupported characters")
    output = HERE / "results" / run_id
    if output.exists() and not resume:
        raise ValueError(f"refusing to overwrite {output}; pass --resume for sealed-block continuation")
    if output.exists() and (output / "aggregate.json").exists():
        raise ValueError(f"refusing to overwrite sealed aggregate {output / 'aggregate.json'}")
    freshness = long_horizon.campaign.binary_freshness(REPO, BIN)
    if not freshness.get("fresh"):
        raise RuntimeError(f"binary freshness preflight failed: {freshness.get('blocker')}")
    process_baseline = long_horizon.campaign.process_snapshot()
    if long_horizon.campaign.exact_campaign_processes(process_baseline):
        raise RuntimeError("matching fixed-N campaign process already exists")
    output.mkdir(parents=True, exist_ok=True)
    run_meta_path = output / "run.json"
    if run_meta_path.exists():
        run_meta = _load_json(run_meta_path)
        if not isinstance(run_meta, dict) or run_meta.get("run_id") != run_id or run_meta.get("preregistration_sha256") != _sha256(PREREG):
            raise ValueError("existing run metadata does not match fixed-N registration")
    else:
        long_horizon.campaign.dump(run_meta_path, {"run_id": run_id, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), "resume": bool(resume)})
    schedule = build_schedule(prereg, source_lock)
    blocks: list[dict[str, Any]] = []
    for block in schedule:
        block_path = output / "blocks" / block["block_id"] / "block.json"
        existing = _load_existing_block(block_path, block) if block_path.exists() else None
        result = _execute_block(block, output=output, prereg=prereg, source_lock=source_lock, process_baseline=process_baseline, existing=existing)
        blocks.append(result)
        partial = {"run_id": run_id, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), **analyze(blocks, prereg, source_lock=source_lock)}
        long_horizon.campaign.dump(output / "aggregate.partial.json", partial)
        if result.get("status") != "complete_pair":
            break
    aggregate = {"run_id": run_id, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), **analyze(blocks, prereg, source_lock=source_lock)}
    long_horizon.campaign.dump(output / "aggregate.json", aggregate)
    return aggregate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="run provider-backed fixed-N trial")
    parser.add_argument("--resume", action="store_true", help="resume only from sealed completed block artifacts")
    parser.add_argument("--run-id", help="unique result directory (required with --execute)")
    args = parser.parse_args(argv)
    try:
        if args.execute:
            if not args.run_id:
                parser.error("--run-id is required with --execute")
            result = execute(args.run_id, resume=args.resume)
        else:
            result = dry_run()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"status": "error", "error": str(error)}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
