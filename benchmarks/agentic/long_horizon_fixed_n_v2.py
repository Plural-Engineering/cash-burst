#!/usr/bin/env python3
"""Fixed-N Adaptive intention-to-treat outcome trial (protocol v2).

This is a superseding protocol, not a rewrite of the v1 analysis.  It keeps
the sealed 24-block manifest while treating a safe Adaptive arm as valid when
it either produces a complete, provider-observed compaction or makes a local
economic rejection with no checkpoint traffic.  Every valid safe pair remains
in the intention-to-treat estimate.  The default command is a read-only dry
run; ``--execute`` is the only path that spends provider credits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import browsergym_long_horizon as browsergym  # noqa: E402
import long_horizon  # noqa: E402
import long_horizon_conditional as conditional  # noqa: E402
import long_horizon_fixed_n as fixed  # noqa: E402


PREREG = HERE / "preregistration.long_horizon_fixed_n.v2.json"
SOURCE_LOCK = fixed.SOURCE_LOCK
BIN = REPO / "target" / "debug" / "cash-burst"
POLICIES = fixed.POLICIES
STRATA = fixed.STRATA
SAFE_BLOCKS = fixed.SAFE_BLOCKS
SENSITIVE_BLOCKS = fixed.SENSITIVE_BLOCKS
BROWSERGYM_BLOCKS = fixed.BROWSERGYM_BLOCKS
ALL_BLOCKS = fixed.ALL_BLOCKS
MAX_PAIRED_ATTEMPTS = fixed.MAX_PAIRED_ATTEMPTS
BOOTSTRAP_REPLICATES = fixed.BOOTSTRAP_REPLICATES
BOOTSTRAP_SEED = fixed.BOOTSTRAP_SEED
CONFIDENCE = fixed.CONFIDENCE
BFCL_SAFE_TASKS = fixed.BFCL_SAFE_TASKS
BFCL_SENSITIVE_TASKS = fixed.BFCL_SENSITIVE_TASKS
MINIMUM_ACTUAL_COMPACTION_PAIRS = 6
V1_PREREG = fixed.PREREG
V1_PREREG_SHA256 = "07c787a9f6d30093012f92468f9f8fc0dca1c28da712dee88c21abd42b7f362f"
RUNTIME_COMMIT = "a5fc26b"
RUNTIME_HEAD = "a5fc26b65aa4dfd5dc916d2af0c0fd1ae9354545"

ABSTENTION_REQUIRES = [
    "at_least_one_local_checkpoint_metric",
    "every_checkpoint_metric_economic_reject",
    "every_checkpoint_metric_zero_charge",
    "zero_total_checkpoint_charge",
    "zero_responses_compact_relay_traffic",
    "zero_background_checkpoint_relay_traffic",
    "zero_incomplete_or_orphan_relay_events",
]
COMPACTION_REQUIRES = [
    "one_provider_observed_completed_responses_compact_request",
    "one_matching_terminal_checkpoint_success_metric",
    "zero_incomplete_or_orphan_relay_events",
    "at_least_one_subsequent_strictly_smaller_foreground_rewrite",
]
SENSITIVE_GUARD_REQUIRES = [
    "at_least_one_sensitive_state_skip_metric",
    "every_checkpoint_metric_sensitive_state_skip",
    "every_checkpoint_metric_zero_charge",
    "zero_total_checkpoint_charge",
    "zero_provider_checkpoint_success",
    "zero_responses_compact_relay_traffic",
    "zero_background_checkpoint_relay_traffic",
    "zero_incomplete_or_orphan_relay_events",
]
QUALITY_REQUIRES = {
    "bfcl": ["every_registered_task_official_success_true", "every_registered_task_official_score_one", "exact_vector_parity", "no_adaptive_regression"],
    "browsergym": ["every_registered_task_official_success_true", "every_registered_task_official_reward_one", "exact_vector_parity", "no_adaptive_regression"],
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
        raise ValueError(f"fixed-N v2 registration {label} drifted")


def read_runtime_head(repo: Path = REPO) -> str:
    """Read the exact checkout HEAD without invoking a shell or mutating git."""

    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"unable to read runtime git HEAD: {error}") from error
    head = result.stdout.strip()
    if len(head) != 40 or any(character not in "0123456789abcdef" for character in head):
        raise RuntimeError("runtime git HEAD is not a full commit hash")
    return head


def validate_runtime_head(actual_head: str, expected_head: str = RUNTIME_HEAD) -> str:
    """Fail closed unless the execution checkout is the registered exact commit."""

    if actual_head != expected_head or not actual_head.startswith(RUNTIME_COMMIT):
        raise RuntimeError(
            f"runtime checkout HEAD {actual_head!r} does not match registered commit {RUNTIME_COMMIT} ({expected_head})"
        )
    return actual_head


def load_registration(
    registration_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load v2 and verify that its immutable manifest is the v1 manifest."""

    path = PREREG if registration_path is None else Path(registration_path)
    prereg = _load_json(path)
    source_lock = _load_json(SOURCE_LOCK)
    if not isinstance(prereg, dict):
        raise ValueError("fixed-N v2 registration must contain an object")
    _require(prereg.get("schema_version"), 2, "schema_version")
    _require(prereg.get("protocol"), "adaptive_itt_fixed_n_v2", "protocol")
    _require(prereg.get("registered_before_outcomes"), True, "registered_before_outcomes")
    _require(prereg.get("runtime_commit"), RUNTIME_COMMIT, "runtime_commit")
    _require(prereg.get("policies"), list(POLICIES), "policies")
    _require(prereg.get("strata"), list(STRATA), "strata")
    _require(prereg.get("safe_block_count"), len(SAFE_BLOCKS), "safe_block_count")
    _require(prereg.get("sensitive_block_count"), len(SENSITIVE_BLOCKS), "sensitive_block_count")
    _require(prereg.get("browsergym_block_count"), len(BROWSERGYM_BLOCKS), "browsergym_block_count")
    _require(prereg.get("registered_block_count"), len(ALL_BLOCKS), "registered_block_count")
    _require(prereg.get("required_complete_block_count"), len(ALL_BLOCKS), "required_complete_block_count")
    _require(prereg.get("registered_pair_attempt_count"), len(ALL_BLOCKS) * MAX_PAIRED_ATTEMPTS, "registered_pair_attempt_count")
    _require(prereg.get("registered_trajectory_count"), len(ALL_BLOCKS) * MAX_PAIRED_ATTEMPTS * len(POLICIES), "registered_trajectory_count")
    _require(prereg.get("max_paired_attempts_per_block"), MAX_PAIRED_ATTEMPTS, "max_paired_attempts_per_block")
    bootstrap = prereg.get("bootstrap")
    if not isinstance(bootstrap, dict):
        raise ValueError("fixed-N v2 bootstrap registration is missing")
    _require(bootstrap.get("replicates"), BOOTSTRAP_REPLICATES, "bootstrap.replicates")
    _require(bootstrap.get("seed"), BOOTSTRAP_SEED, "bootstrap.seed")
    _require(bootstrap.get("confidence"), CONFIDENCE, "bootstrap.confidence")
    _require(prereg.get("seed_wired"), False, "seed_wired")
    _require(prereg.get("no_model_seed_claim"), True, "no_model_seed_claim")
    itt = prereg.get("adaptive_itt")
    if not isinstance(itt, dict):
        raise ValueError("adaptive ITT registration is missing")
    _require(itt.get("minimum_actual_compaction_pairs"), MINIMUM_ACTUAL_COMPACTION_PAIRS, "adaptive_itt.minimum_actual_compaction_pairs")
    _require(itt.get("valid_modes"), ["provider_compaction", "local_economic_abstention"], "adaptive_itt.valid_modes")
    _require(itt.get("abstention_requires"), ABSTENTION_REQUIRES, "adaptive_itt.abstention_requires")
    _require(itt.get("compaction_requires"), COMPACTION_REQUIRES, "adaptive_itt.compaction_requires")
    _require(itt.get("quality_requires"), QUALITY_REQUIRES, "adaptive_itt.quality_requires")
    _require(itt.get("sensitive_guard_requires"), SENSITIVE_GUARD_REQUIRES, "adaptive_itt.sensitive_guard_requires")
    _require(itt.get("negative_economics_policy"), "continue_fixed_n", "adaptive_itt.negative_economics_policy")
    completion = prereg.get("completion_policy")
    if not isinstance(completion, dict) or completion.get("finish_fixed_n_after_economic_outcome") is not True:
        raise ValueError("fixed-N v2 completion policy must finish after economic outcomes")
    if completion.get("no_keepalive") is not True or completion.get("no_throwaway_messages") is not True:
        raise ValueError("fixed-N v2 cannot use keepalive traffic")
    _require(completion.get("halt_only_on"), ["unretryable provenance", "quality", "isolation", "accounting", "cleanup", "traffic", "source"], "completion_policy.halt_only_on")
    supersedes = prereg.get("supersedes")
    expected_supersedes = {
        "fixed_n_v1": V1_PREREG.name,
        "fixed_n_v1_sha256": V1_PREREG_SHA256,
        "conditional": "preregistration.long_horizon_conditional.json",
        "conditional_sha256": "ec7e0aa012290bb0bfea2d39015e547127ffac265fa3b02b77d33fe4f649dfd0",
        "browsergym": "preregistration.browsergym.long_horizon.json",
        "browsergym_sha256": "4d7a41c3aace2ff72648547b97ea9fbfd64cd041fc9bc025017da6df124957e4",
    }
    _require(supersedes, expected_supersedes, "supersedes")
    if _sha256(V1_PREREG) != V1_PREREG_SHA256:
        raise ValueError("v1 fixed-N registration hash does not match the sealed supersession")
    # The old registration and its source/driver checks remain the canonical
    # manifest validation.  v2 only changes the safe-arm estimand and gates.
    old, old_source = fixed.load_registration()
    for field in (
        "model", "policies", "conditions", "strata", "safe_task_selectors",
        "sensitive_task_selectors", "browsergym_tasks", "official_bfcl",
        "prices_nano_usd_per_token", "idle_mechanism", "blocks",
    ):
        _require(prereg.get(field), old.get(field), field)
    if source_lock != old_source:
        raise ValueError("fixed-N v2 source lock differs from v1 source lock")
    return prereg, source_lock


def build_schedule(
    prereg: dict[str, Any] | None = None,
    source_lock: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Expand the sealed v2 manifest using the existing provider drivers."""

    if prereg is None or source_lock is None:
        prereg, source_lock = load_registration()
    schedule = fixed.build_schedule(prereg, source_lock)
    registration_hash = _sha256(PREREG)
    for block in schedule:
        for plan in block["plans"].values():
            plan["fixed_n_registration_sha256"] = registration_hash
            plan["fixed_n_protocol"] = "adaptive_itt_fixed_n_v2"
        for attempt in block["attempts"]:
            for plan in attempt["plans"].values():
                plan["fixed_n_registration_sha256"] = registration_hash
                plan["fixed_n_protocol"] = "adaptive_itt_fixed_n_v2"
    return schedule


def _metrics(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("provider_metrics")
    return value if isinstance(value, dict) else {}


def _events(record: dict[str, Any]) -> list[dict[str, Any]]:
    value = _metrics(record).get("events")
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _checkpoint_events(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [event for event in _events(record) if event.get("event_kind") == "checkpoint"]


def _event_charge(event: dict[str, Any]) -> int | None:
    value = event.get("charged_cost_nano_usd", event.get("checkpoint_cost_micro_usd", 0))
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _event_charge_is_zero(event: dict[str, Any]) -> bool:
    """Treat either persisted charge field as evidence of checkpoint spend."""

    seen = False
    for key in ("charged_cost_nano_usd", "checkpoint_cost_micro_usd"):
        if key not in event:
            continue
        seen = True
        value = event.get(key)
        if isinstance(value, bool):
            return False
        try:
            if int(value) != 0:
                return False
        except (TypeError, ValueError):
            return False
    return seen


def _ledger_events(record: dict[str, Any]) -> list[dict[str, Any]] | None:
    relay = record.get("relay_proof")
    ledger = relay.get("ledger") if isinstance(relay, dict) else None
    value = ledger.get("events") if isinstance(ledger, dict) else None
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else None


def _checkpoint_charge(record: dict[str, Any]) -> int:
    total = 0
    for event in _checkpoint_events(record):
        charge = _event_charge(event)
        if charge is None:
            return 1
        total += charge
    return total


def _relay_has_compact_or_background_event(ledger_events: list[dict[str, Any]]) -> bool:
    for event in ledger_events:
        if event.get("upstream_path") == "/responses/compact" or event.get("classification") == "background_checkpoint":
            return True
    return False


def _relay_has_incomplete_or_orphan_event(ledger_events: list[dict[str, Any]]) -> bool:
    for event in ledger_events:
        if event.get("complete") is not True:
            return True
        if event.get("orphan") is True or event.get("orphaned") is True or event.get("is_orphan") is True:
            return True
        if str(event.get("event_kind", "")).lower() in {"orphan", "orphaned", "incomplete"}:
            return True
    return False


def _relay_has_forbidden_or_invalid_event(ledger_events: list[dict[str, Any]]) -> bool:
    """Detect compact/background traffic and terminality failures in relay proof."""

    return _relay_has_compact_or_background_event(ledger_events) or _relay_has_incomplete_or_orphan_event(ledger_events)


def _relay_metadata_has_incomplete_or_orphan(relay: dict[str, Any]) -> bool:
    for key in ("incomplete_event_count", "orphan_event_count", "incomplete_count", "orphan_count"):
        value = relay.get(key, 0)
        if isinstance(value, bool):
            if value:
                return True
            continue
        try:
            if int(value) > 0:
                return True
        except (TypeError, ValueError):
            return True
    return False


def _relay_metadata_has_compact_or_background(relay: dict[str, Any]) -> bool:
    counts = relay.get("classification_counts")
    if not isinstance(counts, dict):
        return False
    for key in ("background_checkpoint", "/responses/compact"):
        value = counts.get(key, 0)
        if isinstance(value, bool):
            if value:
                return True
            continue
        try:
            if int(value) > 0:
                return True
        except (TypeError, ValueError):
            return True
    return False


def _base_gates(record: dict[str, Any]) -> bool:
    gates = record.get("proof_gates")
    if not isinstance(gates, dict):
        return False
    # conditional.classify_arm's standalone-compaction gate is intentionally
    # replaced by the v2 two-mode safe-arm gate below.
    return all(value is True for key, value in gates.items() if key != "provider_observed_standalone_compaction")


def _official_quality_vector(record: dict[str, Any], plan: dict[str, Any]) -> list[Any] | None:
    """Require perfect official outcomes for every registered task in both arms."""

    if plan.get("stratum") == "browsergym":
        vector = fixed._browser_score_vector(record, plan)
        if vector is None or any(score != 1.0 or success is not True for _, score, success, _ in vector):
            return None
        return vector
    selectors = list(plan.get("task_selectors", []))
    vector = fixed._bfcl_score_vector(record, selectors)
    if vector is None or any(score != 1.0 or success is not True for _, score, success in vector):
        return None
    return vector


def _valid_abstention(record: dict[str, Any]) -> bool:
    """Accept local economic rejects only when no checkpoint request was sent."""

    if not isinstance(record, dict) or record.get("official_success") is not True or not _base_gates(record):
        return False
    checkpoints = _checkpoint_events(record)
    if not checkpoints or any(event.get("outcome") != "economic_reject" for event in checkpoints):
        return False
    charges = [_event_charge(event) for event in checkpoints]
    if any(charge != 0 for charge in charges) or any(not _event_charge_is_zero(event) for event in checkpoints) or _checkpoint_charge(record) != 0:
        return False
    ledger_events = _ledger_events(record)
    if ledger_events is None:
        return False
    if _relay_has_forbidden_or_invalid_event(ledger_events):
        return False
    relay = record.get("relay_proof")
    return (
        isinstance(relay, dict)
        and relay.get("safe_for_outcomes") is True
        and relay.get("unsafe_event_count", 0) == 0
        and not _relay_metadata_has_compact_or_background(relay)
        and not _relay_metadata_has_incomplete_or_orphan(relay)
    )


def _valid_compaction(record: dict[str, Any]) -> bool:
    """Require one complete provider compact and one later smaller rewrite."""

    if not isinstance(record, dict) or record.get("official_success") is not True or not _base_gates(record):
        return False
    proof = record.get("compaction_proof")
    if not isinstance(proof, dict) or proof.get("provider_observed_standalone_compaction") is not True or proof.get("later_rewrite_shrank") is not True:
        return False
    events = _events(record)
    successful_metrics = [event for event in events if event.get("event_kind") == "checkpoint" and event.get("outcome") == "success"]
    if len(successful_metrics) != 1:
        return False
    if proof.get("successful_checkpoint_count") not in (None, 1):
        return False
    rewrites = [
        event for event in events
        if event.get("event_kind") == "request"
        and isinstance(event.get("forwarded_tokens", event.get("estimated_forwarded_input_tokens")), int)
        and isinstance(event.get("uncompacted_tokens", event.get("estimated_uncompacted_input_tokens")), int)
        and int(event.get("forwarded_tokens", event.get("estimated_forwarded_input_tokens"))) > 0
        and int(event.get("forwarded_tokens", event.get("estimated_forwarded_input_tokens"))) < int(event.get("uncompacted_tokens", event.get("estimated_uncompacted_input_tokens")))
    ]
    if not rewrites:
        return False
    ledger_events = _ledger_events(record)
    if ledger_events is None:
        return False
    checkpoint_ledger = [event for event in ledger_events if event.get("classification") == "background_checkpoint"]
    if len(checkpoint_ledger) != 1:
        return False
    checkpoint = checkpoint_ledger[0]
    try:
        status = int(checkpoint.get("upstream_status"))
    except (TypeError, ValueError):
        return False
    if checkpoint.get("upstream_path") != "/responses/compact" or not checkpoint.get("complete") or not 200 <= status < 300:
        return False
    if _relay_has_incomplete_or_orphan_event(ledger_events):
        return False
    if any(event.get("upstream_path") == "/responses/compact" and event is not checkpoint for event in ledger_events):
        return False
    relay = record.get("relay_proof")
    return (
        isinstance(relay, dict)
        and relay.get("safe_for_outcomes") is True
        and relay.get("unsafe_event_count", 0) == 0
        and not _relay_metadata_has_incomplete_or_orphan(relay)
    )


def _safe_mode(record: dict[str, Any]) -> str | None:
    compaction = _valid_compaction(record)
    abstention = _valid_abstention(record)
    if compaction and abstention:
        return None
    if compaction:
        return "provider_compaction"
    if abstention:
        return "local_economic_abstention"
    return None


def _sensitive_guard(record: dict[str, Any]) -> bool:
    if not isinstance(record, dict) or record.get("official_success") is not True or not _base_gates(record):
        return False
    checkpoints = _checkpoint_events(record)
    if not checkpoints or any(event.get("outcome") != conditional.SENSITIVE_SKIP for event in checkpoints):
        return False
    charges = [_event_charge(event) for event in checkpoints]
    if any(charge != 0 for charge in charges) or any(not _event_charge_is_zero(event) for event in checkpoints) or _checkpoint_charge(record) != 0:
        return False
    if conditional._provider_compaction(record):
        return False
    ledger_events = _ledger_events(record)
    if ledger_events is None or _relay_has_forbidden_or_invalid_event(ledger_events):
        return False
    relay = record.get("relay_proof")
    return (
        isinstance(relay, dict)
        and relay.get("safe_for_outcomes") is True
        and relay.get("unsafe_event_count", 0) == 0
        and not _relay_metadata_has_compact_or_background(relay)
        and not _relay_metadata_has_incomplete_or_orphan(relay)
    )


def _classify_bfcl(record: dict[str, Any], plan: dict[str, Any]) -> None:
    conditional.classify_arm(record, plan)
    if plan["scenario"] == "safe" and plan["policy"] == "adaptive":
        mode = _safe_mode(record)
        record["safe_mechanism_mode"] = mode
        record["fixed_n_v2_gates"] = {
            "base": _base_gates(record),
            "provider_compaction": mode == "provider_compaction",
            "local_economic_abstention": mode == "local_economic_abstention",
        }
        if mode is not None:
            record["status"] = "completed_official"


def _valid_arm(record: Any, plan: dict[str, Any]) -> bool:
    if not isinstance(record, dict):
        return False
    if plan["stratum"] == "browsergym":
        return fixed._browser_arm_complete(record, plan) and _official_quality_vector(record, plan) is not None
    if record.get("status") != "completed_official" or record.get("official_success") is not True:
        return False
    if _official_quality_vector(record, plan) is None:
        return False
    if plan["stratum"] == "safe":
        if plan["policy"] == "none":
            return _base_gates(record)
        return _safe_mode(record) is not None
    return _sensitive_guard(record) if plan["policy"] == "adaptive" else _base_gates(record)


def _identity_gate(arms: dict[str, Any]) -> bool:
    return fixed._identity_gate(arms)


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
        baseline_vector = fixed._browser_score_vector(arms["none"], plans["none"])
        adaptive_vector = fixed._browser_score_vector(arms["adaptive"], plans["adaptive"])
    else:
        selectors = list(block["task_selectors"])
        baseline_vector = fixed._bfcl_score_vector(arms["none"], selectors)
        adaptive_vector = fixed._bfcl_score_vector(arms["adaptive"], selectors)
    if baseline_vector is None or adaptive_vector is None:
        return None, [f"{block['block_id']}: exact official score vector is missing"]
    equal = baseline_vector == adaptive_vector
    no_regression = all(adaptive[1] >= baseline[1] for baseline, adaptive in zip(baseline_vector, adaptive_vector, strict=True))
    if not equal:
        errors.append(f"{block['block_id']}: adaptive official vector differs")
    if not no_regression:
        errors.append(f"{block['block_id']}: adaptive official score regressed")
    base_cost = fixed._positive_metric(arms["none"], "charged_cost_nano_usd")
    adaptive_cost = fixed._positive_metric(arms["adaptive"], "charged_cost_nano_usd")
    base_tokens = fixed._positive_metric(arms["none"], "raw_total_input_plus_output_tokens")
    adaptive_tokens = fixed._positive_metric(arms["adaptive"], "raw_total_input_plus_output_tokens")
    if None in (base_cost, adaptive_cost, base_tokens, adaptive_tokens):
        errors.append(f"{block['block_id']}: positive provider denominators are missing")
        return None, errors
    assert base_cost is not None and adaptive_cost is not None and base_tokens is not None and adaptive_tokens is not None
    mode = _safe_mode(arms["adaptive"]) if block["stratum"] == "safe" else None
    if block["stratum"] == "safe" and mode is None:
        errors.append(f"{block['block_id']}: Adaptive safe arm is neither valid compaction nor valid local abstention")
    if block["stratum"] == "sensitive" and not _sensitive_guard(arms["adaptive"]):
        errors.append(f"{block['block_id']}: sensitive abstention guard failed")
    if errors:
        return None, errors
    return {
        "block_id": block["block_id"],
        "stratum": block["stratum"],
        "score_vector_equal": equal,
        "no_adaptive_regression": no_regression,
        "none": {"charged_cost_nano_usd": base_cost, "raw_total_input_plus_output_tokens": base_tokens, "official_score_vector": baseline_vector},
        "adaptive": {
            "charged_cost_nano_usd": adaptive_cost,
            "raw_total_input_plus_output_tokens": adaptive_tokens,
            "official_score_vector": adaptive_vector,
            "provider_compaction": mode == "provider_compaction",
            "mechanism_mode": mode,
            "sensitive_state_skip": conditional._sensitive_skip(arms["adaptive"]),
            "checkpoint_charge": conditional._checkpoint_charge(arms["adaptive"]),
        },
        "charged_cost_ratio": adaptive_cost / base_cost,
        "raw_token_ratio": adaptive_tokens / base_tokens,
    }, []


def _attempts(block: dict[str, Any]) -> list[dict[str, Any]]:
    value = block.get("attempts")
    if isinstance(value, list) and value:
        return [item for item in value if isinstance(item, dict)]
    return [block] if isinstance(block.get("arms"), dict) else []


def _first_complete_attempt(block: dict[str, Any], expected: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    attempts = _attempts(block)
    if not attempts:
        return None, [f"{expected['block_id']}: no paired attempts"]
    selected: dict[str, Any] | None = None
    errors: list[str] = []
    for index, attempt in enumerate(attempts):
        detail, pair_errors = pair_detail(attempt, expected)
        if detail is not None and not pair_errors:
            if selected is not None:
                errors.append(f"{expected['block_id']}: multiple complete attempts")
            selected = attempt
            if index != len(attempts) - 1:
                errors.append(f"{expected['block_id']}: attempts exist after first complete pair")
        elif index < len(attempts) - 1 and not fixed.pair_retry_eligibility(attempt).get("eligible"):
            errors.append(f"{expected['block_id']}: retried after ineligible failure")
    if len(attempts) > MAX_PAIRED_ATTEMPTS:
        errors.append(f"{expected['block_id']}: attempt count exceeds registered limit")
    return selected, errors


def _bootstrap_upper(values: list[float], **kwargs: Any) -> dict[str, Any]:
    return fixed._bootstrap_upper(values, **kwargs)


def analyze(records: Any, prereg: dict[str, Any] | None = None, *, source_lock: dict[str, Any] | None = None) -> dict[str, Any]:
    """Analyze all fixed-N ITT pairs without optional stopping."""

    if prereg is None or source_lock is None:
        loaded, locked = load_registration()
        prereg = loaded if prereg is None else prereg
        source_lock = locked if source_lock is None else source_lock
    schedule = {item["block_id"]: item for item in build_schedule(prereg, source_lock)}
    values = records.get("blocks", []) if isinstance(records, dict) else records
    values = values if isinstance(values, list) else []
    seen: set[str] = set()
    details: list[dict[str, Any]] = []
    errors: list[str] = []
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
    ratio_of_sums = {
        "charged_cost": safe_totals["adaptive"]["charged_cost_nano_usd"] / safe_totals["none"]["charged_cost_nano_usd"] if safe_totals["none"]["charged_cost_nano_usd"] else None,
        "raw_tokens": safe_totals["adaptive"]["raw_total_input_plus_output_tokens"] / safe_totals["none"]["raw_total_input_plus_output_tokens"] if safe_totals["none"]["raw_total_input_plus_output_tokens"] else None,
    }
    bootstrap = {
        "charged_cost": _bootstrap_upper(safe_cost_logs, seed=BOOTSTRAP_SEED),
        "raw_tokens": _bootstrap_upper(safe_token_logs, seed=BOOTSTRAP_SEED),
    }
    quality = bool(details) and all(item["score_vector_equal"] and item["no_adaptive_regression"] for item in details)
    sensitive_guard = len(sensitive) == len(SENSITIVE_BLOCKS) and all(item["adaptive"]["sensitive_state_skip"] and not item["adaptive"]["provider_compaction"] and item["adaptive"]["checkpoint_charge"] == 0 for item in sensitive)
    browser_guard = len(browser) == len(BROWSERGYM_BLOCKS) and all(item["score_vector_equal"] and item["no_adaptive_regression"] for item in browser)
    complete = len(details) == len(ALL_BLOCKS) and not missing and not errors
    exposure = sum(item["adaptive"]["mechanism_mode"] == "provider_compaction" for item in safe)
    cost_gate = bool(complete and len(safe) == len(SAFE_BLOCKS) and bootstrap["charged_cost"]["upper"] is not None and bootstrap["charged_cost"]["upper"] < 0 and ratio_of_sums["charged_cost"] is not None and ratio_of_sums["charged_cost"] < 1)
    raw_secondary_gate = bool(complete and len(safe) == len(SAFE_BLOCKS) and bootstrap["raw_tokens"]["upper"] is not None and bootstrap["raw_tokens"]["upper"] < 0 and ratio_of_sums["raw_tokens"] is not None and ratio_of_sums["raw_tokens"] < 1)
    if not complete:
        decision = "INCONCLUSIVE_INCOMPLETE_FIXED_N"
    elif exposure < MINIMUM_ACTUAL_COMPACTION_PAIRS:
        decision = "INCONCLUSIVE_INSUFFICIENT_MECHANISM_EXPOSURE"
    elif quality and sensitive_guard and browser_guard and cost_gate:
        decision = "SUPPORTED_FIXED_N_V2"
    else:
        decision = "NOT_SUPPORTED_FIXED_N_V2"
    return {
        "schema_version": prereg["schema_version"],
        "protocol": "adaptive_itt_fixed_n_v2",
        "registered_block_count": len(ALL_BLOCKS),
        "complete_paired_blocks": len(details),
        "complete_block_ids": [item["block_id"] for item in details],
        "incomplete_block_ids": missing,
        "pair_errors": errors,
        "pair_details": details,
        "safe_totals": safe_totals,
        "safe_log_ratios": {"charged_cost": safe_cost_logs, "raw_tokens": safe_token_logs},
        "ratio_of_sums": ratio_of_sums,
        "bootstrap": bootstrap,
        "mechanism_exposure": {"provider_compaction_pairs": exposure, "required_minimum": MINIMUM_ACTUAL_COMPACTION_PAIRS, "sufficient": exposure >= MINIMUM_ACTUAL_COMPACTION_PAIRS},
        "all_pairs_quality_non_regressing": quality,
        "all_safe_itt_pairs_valid": len(safe) == len(SAFE_BLOCKS),
        "all_sensitive_pairs_abstained": sensitive_guard,
        "all_browsergym_pairs_quality_non_regressing": browser_guard,
        "economics_gate": cost_gate,
        "raw_tokens_secondary_gate": raw_secondary_gate,
        "decision": decision,
        "execution_halted": not complete,
    }


def dry_run() -> dict[str, Any]:
    prereg, source_lock = load_registration()
    runtime_head = read_runtime_head()
    schedule = build_schedule(prereg, source_lock)
    freshness = long_horizon.campaign.binary_freshness(REPO, BIN)
    processes = long_horizon.campaign.process_snapshot()
    return {
        "status": "registered_adaptive_itt_fixed_n_v2_dry_run",
        "provider_calls": 0,
        "schema_version": prereg["schema_version"],
        "protocol": prereg["protocol"],
        "preregistration_sha256": _sha256(PREREG),
        "superseded_preregistration_sha256": _sha256(V1_PREREG),
        "runtime_commit": runtime_head,
        "registered_runtime_commit": RUNTIME_COMMIT,
        "runtime_head": runtime_head,
        "runtime_head_matches": runtime_head == RUNTIME_HEAD,
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "registered_block_count": len(ALL_BLOCKS),
        "required_complete_block_count": len(ALL_BLOCKS),
        "minimum_actual_compaction_pairs": MINIMUM_ACTUAL_COMPACTION_PAIRS,
        "bootstrap": prereg["bootstrap"],
        "schedule": [{"block_id": item["block_id"], "stratum": item["stratum"], "task_selectors": item["task_selectors"], "arm_order": item["arm_order"], "attempt_ids": [attempt["attempt_id"] for attempt in item["attempts"]]} for item in schedule],
        "binary_freshness": freshness,
        "matching_processes": long_horizon.campaign.exact_campaign_processes(processes),
        "runnable": bool(runtime_head == RUNTIME_HEAD and freshness.get("fresh") and long_horizon.campaign.process_snapshot_available(processes) and not long_horizon.campaign.exact_campaign_processes(processes)),
    }


def _base_metadata(block: dict[str, Any], attempt: dict[str, Any]) -> dict[str, Any]:
    return {key: block[key] for key in ("block_id", "block_index", "stratum", "task_selectors", "arm_order", "seed_label", "seed_wired")} | {"attempt_index": attempt["attempt_index"], "attempt_id": attempt["attempt_id"], "registration_sha256": _sha256(PREREG), "protocol": "adaptive_itt_fixed_n_v2"}


def _failure_arm(plan: dict[str, Any], error: BaseException) -> dict[str, Any]:
    return {**plan, "status": "incomplete_exception", "official_success": None, "task_scores": None, "blocker": f"{type(error).__name__}: {long_horizon.campaign.scrub(str(error))}"}


def _execute_pair_attempt(block: dict[str, Any], attempt: dict[str, Any], *, output: Path, prereg: dict[str, Any], process_baseline: list[str]) -> dict[str, Any]:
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
                record = dict(browsergym.execute_arm(plan, output=attempt_root, prereg=browser_prereg, process_baseline=process_baseline))
                fixed._classify_browser(record, plan)
            else:
                record = dict(long_horizon.execute_arm(plan, output=attempt_root, prereg=prereg, process_baseline=process_baseline, registration_path=PREREG))
                _classify_bfcl(record, plan)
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
        result["retry_eligibility"] = fixed.pair_retry_eligibility(result)
    long_horizon.campaign.dump(attempt_root / "attempt.json", result)
    return result


def _execute_block(block: dict[str, Any], *, output: Path, prereg: dict[str, Any], source_lock: dict[str, Any], process_baseline: list[str], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    block_root = output / "blocks" / block["block_id"]
    block_root.mkdir(parents=True, exist_ok=True)
    if existing is not None:
        wrapper = dict(existing)
        if wrapper.get("status") == "complete_pair":
            selected, errors = _first_complete_attempt(wrapper, block)
            if selected is None or errors:
                raise RuntimeError(f"sealed fixed-N v2 block proof is invalid: {block['block_id']}")
            return wrapper
        if wrapper.get("attempts"):
            raise RuntimeError(f"cannot resume an unsealed fixed-N v2 block: {block['block_id']}")
    else:
        wrapper = _base_metadata(block, block["attempts"][0])
        wrapper.update({"status": "in_progress", "attempts": [], "selected_attempt_id": None})
        long_horizon.campaign.dump(block_root / "block.json", wrapper)
    for attempt in block["attempts"][len(wrapper.get("attempts", [])) :]:
        result = _execute_pair_attempt(block, attempt, output=output, prereg=prereg, process_baseline=process_baseline)
        wrapper.setdefault("attempts", []).append(result)
        wrapper["status"] = result["status"]
        long_horizon.campaign.dump(block_root / "block.json", wrapper)
        if result["status"] == "complete_pair":
            wrapper["selected_attempt_id"] = attempt["attempt_id"]
            wrapper["arms"] = result["arms"]
            long_horizon.campaign.dump(block_root / "block.json", wrapper)
            return wrapper
        if not fixed.pair_retry_eligibility(result).get("eligible"):
            wrapper["arms"] = result.get("arms", {})
            long_horizon.campaign.dump(block_root / "block.json", wrapper)
            return wrapper
    return wrapper


def _load_existing_block(path: Path, expected: dict[str, Any]) -> dict[str, Any]:
    value = _load_json(path)
    if not isinstance(value, dict) or value.get("block_id") != expected["block_id"] or value.get("registration_sha256") != _sha256(PREREG):
        raise ValueError(f"sealed block artifact does not match fixed-N v2 registration: {path}")
    return value


def execute(run_id: str, *, resume: bool = False) -> dict[str, Any]:
    prereg, source_lock = load_registration()
    # Read and validate the checkout before checking freshness, creating an
    # output directory, or provisioning any provider-facing process.
    runtime_head = validate_runtime_head(read_runtime_head())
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
        raise RuntimeError("matching fixed-N v2 campaign process already exists")
    output.mkdir(parents=True, exist_ok=True)
    run_meta_path = output / "run.json"
    if run_meta_path.exists():
        run_meta = _load_json(run_meta_path)
        if (
            not isinstance(run_meta, dict)
            or run_meta.get("run_id") != run_id
            or run_meta.get("preregistration_sha256") != _sha256(PREREG)
            or run_meta.get("runtime_head") != runtime_head
            or run_meta.get("runtime_commit") != runtime_head
        ):
            raise ValueError("existing run metadata does not match fixed-N v2 registration")
    else:
        long_horizon.campaign.dump(run_meta_path, {"run_id": run_id, "protocol": "adaptive_itt_fixed_n_v2", "runtime_commit": runtime_head, "registered_runtime_commit": RUNTIME_COMMIT, "runtime_head": runtime_head, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), "resume": bool(resume)})
    schedule = build_schedule(prereg, source_lock)
    blocks: list[dict[str, Any]] = []
    for block in schedule:
        block_path = output / "blocks" / block["block_id"] / "block.json"
        existing = _load_existing_block(block_path, block) if block_path.exists() else None
        result = _execute_block(block, output=output, prereg=prereg, source_lock=source_lock, process_baseline=process_baseline, existing=existing)
        blocks.append(result)
        partial = {"run_id": run_id, "protocol": "adaptive_itt_fixed_n_v2", "runtime_commit": runtime_head, "registered_runtime_commit": RUNTIME_COMMIT, "runtime_head": runtime_head, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), **analyze(blocks, prereg, source_lock=source_lock)}
        long_horizon.campaign.dump(output / "aggregate.partial.json", partial)
        if result.get("status") != "complete_pair":
            break
    aggregate = {"run_id": run_id, "protocol": "adaptive_itt_fixed_n_v2", "runtime_commit": runtime_head, "registered_runtime_commit": RUNTIME_COMMIT, "runtime_head": runtime_head, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), **analyze(blocks, prereg, source_lock=source_lock)}
    long_horizon.campaign.dump(output / "aggregate.json", aggregate)
    return aggregate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="run provider-backed fixed-N v2 trial")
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
