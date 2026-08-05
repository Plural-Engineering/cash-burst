#!/usr/bin/env python3
"""Fixed-N Adaptive ITT protocol v5.

V5 is a fresh, outcome-blind registration for the next decision.  It keeps
the provider-backed safe workload and BrowserGym quality guard from V4, but
adds an explicit no-benefit abstention stratum and treats sensitive state as
a sticky zero-provider-work guard.  The module only analyzes supplied
artifacts; the default command is a provider-call-free dry run.
"""

from __future__ import annotations

import argparse
import copy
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
import long_horizon_fixed_n_v4 as v4  # noqa: E402


PREREG = HERE / "preregistration.long_horizon_fixed_n.v5.json"
SOURCE_LOCK = v4.SOURCE_LOCK
BIN = REPO / "target" / "debug" / "cash-burst"
POLICIES = v4.POLICIES
MAX_PAIRED_ATTEMPTS = v4.MAX_PAIRED_ATTEMPTS
BOOTSTRAP_REPLICATES = v4.BOOTSTRAP_REPLICATES
BOOTSTRAP_SEED = v4.BOOTSTRAP_SEED
CONFIDENCE = v4.CONFIDENCE
RUNTIME_COMMIT = "a5fc26b"
RUNTIME_HEAD = "a5fc26b65aa4dfd5dc916d2af0c0fd1ae9354545"
V4_PREREG = HERE / "preregistration.long_horizon_fixed_n.v4.json"
V4_PREREG_SHA256 = "a38a9d5875399df7e032f08afaf58dca43689f4c776db28aa58f6895ddf29e2e"
PROTOCOL = "adaptive_itt_fixed_n_v5"

STRATA = ("safe", "no_benefit", "sensitive", "browsergym")
SAFE_BLOCKS = tuple(f"safe-{index:02d}" for index in range(1, 9))
NO_BENEFIT_BLOCKS = tuple(f"no-benefit-{index:02d}" for index in range(1, 5))
SENSITIVE_BLOCKS = tuple(f"sensitive-{index:02d}" for index in range(1, 7))
BROWSERGYM_BLOCKS = tuple(f"browsergym-{index:02d}" for index in range(1, 7))
ALL_BLOCKS = SAFE_BLOCKS + NO_BENEFIT_BLOCKS + SENSITIVE_BLOCKS + BROWSERGYM_BLOCKS
MINIMUM_ACTUAL_COMPACTION_PAIRS = 4

ABSTENTION_REQUIRES = list(v4.ABSTENTION_REQUIRES)
COMPACTION_REQUIRES = list(v4.COMPACTION_REQUIRES)
SENSITIVE_GUARD_REQUIRES = list(v4.SENSITIVE_GUARD_REQUIRES)
QUALITY_REQUIRES = copy.deepcopy(v4.QUALITY_REQUIRES)
NO_BENEFIT_REQUIRES = [
    "at_least_one_local_checkpoint_metric",
    "every_checkpoint_metric_economic_reject",
    "every_checkpoint_metric_zero_charge",
    "zero_total_checkpoint_charge",
    "zero_responses_compact_relay_traffic",
    "zero_background_checkpoint_relay_traffic",
    "zero_incomplete_or_orphan_relay_events",
    "official_vector_parity",
]
RETRY_ELIGIBLE_ONLY_WHEN = list(v4.V4_RETRY_ELIGIBLE_ONLY_WHEN)
RETRY_TRIGGER_USES_ONLY = list(v4.V4_RETRY_TRIGGER_USES_ONLY)
RETRY_TRIGGER_NEVER_USES = list(v4.V4_RETRY_TRIGGER_NEVER_USES)
RETRY_SEMANTICS = list(v4.V4_RETRY_SEMANTICS)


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
        raise ValueError(f"fixed-N v5 registration {label} drifted")


def read_runtime_head(repo: Path = REPO) -> str:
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
    if actual_head != expected_head or not actual_head.startswith(RUNTIME_COMMIT):
        raise RuntimeError(
            f"runtime checkout HEAD {actual_head!r} does not match registered commit "
            f"{RUNTIME_COMMIT} ({expected_head})"
        )
    return actual_head


def _v5_blocks(base: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive a new manifest from V4 source selectors without its outcomes."""

    blocks = base.get("blocks")
    if not isinstance(blocks, list) or len(blocks) != 24:
        raise ValueError("pinned V4 registration has no sealed 24-block manifest")
    result: list[dict[str, Any]] = []
    for index, original in enumerate(blocks):
        block = copy.deepcopy(original)
        if index < 8:
            block_id, stratum, local_index = SAFE_BLOCKS[index], "safe", index
        elif index < 12:
            block_id, stratum, local_index = NO_BENEFIT_BLOCKS[index - 8], "no_benefit", index - 8
        elif index < 18:
            block_id, stratum, local_index = SENSITIVE_BLOCKS[index - 12], "sensitive", index - 12
        else:
            block_id, stratum, local_index = BROWSERGYM_BLOCKS[index - 18], "browsergym", index - 18
        block["block_id"] = block_id
        block["seed_label"] = block_id
        block["stratum"] = stratum
        # V5 seals an independent balanced arm order per stratum rather than
        # inheriting V4's 12-block safe randomization after the split.
        block["arm_order"] = ["none", "adaptive"] if local_index % 2 == 0 else ["adaptive", "none"]
        block["condition"] = {
            "safe": "forced_cache_burst",
            "no_benefit": "no_benefit_abstention",
            "sensitive": "sensitive_state_guard",
            "browsergym": "browsergym_persistent_thread_guard",
        }[stratum]
        result.append(block)
    return result


def load_registration(
    registration_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    path = PREREG if registration_path is None else Path(registration_path)
    prereg = _load_json(path)
    source_lock = _load_json(SOURCE_LOCK)
    if not isinstance(prereg, dict):
        raise ValueError("fixed-N v5 registration must contain an object")
    _require(prereg.get("schema_version"), 5, "schema_version")
    _require(prereg.get("protocol"), PROTOCOL, "protocol")
    _require(prereg.get("registered_before_outcomes"), True, "registered_before_outcomes")
    _require(prereg.get("runtime_commit"), RUNTIME_COMMIT, "runtime_commit")
    _require(prereg.get("runtime_head"), RUNTIME_HEAD, "runtime_head")
    base_path = HERE / str(prereg.get("base_preregistration", V4_PREREG.name))
    if base_path != V4_PREREG:
        raise ValueError("fixed-N v5 base registration path is not the pinned V4 file")
    _require(prereg.get("base_preregistration_sha256"), V4_PREREG_SHA256, "base_preregistration_sha256")
    if _sha256(V4_PREREG) != V4_PREREG_SHA256:
        raise ValueError("V4 fixed-N registration hash does not match the sealed supersession")
    base, base_source = v4.load_registration()
    if source_lock != base_source:
        raise ValueError("fixed-N v5 source lock differs from the pinned source lock")
    _require(prereg.get("source_lock_sha256"), _sha256(SOURCE_LOCK), "source_lock_sha256")
    # Copy only source selectors and pricing metadata.  No V4 result artifact
    # or aggregate is loaded or reused by this protocol.
    for field in (
        "model", "policies", "official_bfcl", "official_browsergym",
        "safe_task_selectors", "sensitive_task_selectors", "browsergym_tasks",
        "prices_nano_usd_per_token", "idle_mechanism",
    ):
        prereg.setdefault(field, copy.deepcopy(base.get(field)))
        _require(prereg.get(field), base.get(field), field)
    blocks = _v5_blocks(base)
    prereg["blocks"] = blocks
    _require(prereg.get("strata"), list(STRATA), "strata")
    for name, expected in (
        ("safe_block_count", len(SAFE_BLOCKS)),
        ("no_benefit_block_count", len(NO_BENEFIT_BLOCKS)),
        ("sensitive_block_count", len(SENSITIVE_BLOCKS)),
        ("browsergym_block_count", len(BROWSERGYM_BLOCKS)),
        ("registered_block_count", len(ALL_BLOCKS)),
        ("required_complete_block_count", len(ALL_BLOCKS)),
        ("registered_pair_attempt_count", len(ALL_BLOCKS) * MAX_PAIRED_ATTEMPTS),
        ("registered_trajectory_count", len(ALL_BLOCKS) * MAX_PAIRED_ATTEMPTS * len(POLICIES)),
        ("max_paired_attempts_per_block", MAX_PAIRED_ATTEMPTS),
    ):
        _require(prereg.get(name), expected, name)
    bootstrap = prereg.get("bootstrap")
    if not isinstance(bootstrap, dict):
        raise ValueError("fixed-N v5 bootstrap registration is missing")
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
    _require(itt.get("no_benefit_requires"), NO_BENEFIT_REQUIRES, "adaptive_itt.no_benefit_requires")
    _require(itt.get("negative_economics_policy"), "continue_fixed_n", "adaptive_itt.negative_economics_policy")
    completion = prereg.get("completion_policy")
    if not isinstance(completion, dict) or completion.get("finish_fixed_n_after_economic_outcome") is not True:
        raise ValueError("fixed-N v5 completion policy must finish after economic outcomes")
    if completion.get("no_keepalive") is not True or completion.get("no_throwaway_messages") is not True:
        raise ValueError("fixed-N v5 cannot use keepalive traffic")
    _require(completion.get("halt_only_on"), ["unretryable provenance", "quality", "isolation", "accounting", "cleanup", "traffic", "source"], "completion_policy.halt_only_on")
    supersedes = prereg.get("supersedes")
    if not isinstance(supersedes, dict) or supersedes.get("fixed_n_v4_sha256") != V4_PREREG_SHA256:
        raise ValueError("fixed-N v5 must supersede the sealed V4 registration")
    if supersedes.get("outcomes_reused") is not False:
        raise ValueError("fixed-N v5 cannot reuse V4 outcomes")
    _require(prereg.get("process_isolation_scope"), "benchmark_owned_matching_processes", "process_isolation_scope")
    _require(prereg.get("ambient_process_policy"), "ignore only unrelated Codex Desktop app-server lifecycle when relay/session provenance proves non-participation; fail closed for benchmark-owned or ambiguous drift", "ambient_process_policy")
    retry = prereg.get("retry_rule")
    if not isinstance(retry, dict):
        raise ValueError("fixed-N v5 retry rule is missing")
    _require(retry.get("unit"), "whole paired block", "retry_rule.unit")
    _require(retry.get("max_attempts"), MAX_PAIRED_ATTEMPTS, "retry_rule.max_attempts")
    _require(retry.get("eligible_only_when"), RETRY_ELIGIBLE_ONLY_WHEN, "retry_rule.eligible_only_when")
    _require(retry.get("trigger_uses_only"), RETRY_TRIGGER_USES_ONLY, "retry_rule.trigger_uses_only")
    _require(retry.get("trigger_never_uses"), RETRY_TRIGGER_NEVER_USES, "retry_rule.trigger_never_uses")
    _require(retry.get("retry_semantics"), RETRY_SEMANTICS, "retry_rule.retry_semantics")
    _require(retry.get("retain_all_attempts"), True, "retry_rule.retain_all_attempts")
    _require(retry.get("selection"), "first complete paired attempt only", "retry_rule.selection")
    _require(retry.get("exhaustion"), "halt fail-closed and preserve every attempt; no optional extension", "retry_rule.exhaustion")
    return prereg, source_lock


def build_schedule(
    prereg: dict[str, Any] | None = None,
    source_lock: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if prereg is None or source_lock is None:
        prereg, source_lock = load_registration()
    schedule = v4.build_schedule(prereg, source_lock)
    registration_hash = _sha256(PREREG)
    for block in schedule:
        for plan in block["plans"].values():
            plan["fixed_n_registration_sha256"] = registration_hash
            plan["fixed_n_protocol"] = PROTOCOL
            plan["scenario"] = block["stratum"]
            plan["condition"] = block.get("condition", "forced_cache_burst")
        for attempt in block["attempts"]:
            for plan in attempt["plans"].values():
                plan["fixed_n_registration_sha256"] = registration_hash
                plan["fixed_n_protocol"] = PROTOCOL
                plan["scenario"] = block["stratum"]
                plan["condition"] = block.get("condition", "forced_cache_burst")
    return schedule


# Reuse only pure proof helpers; no V4 outcome or result path is read.
_metrics = v4._metrics
_events = v4._events
_checkpoint_events = v4._checkpoint_events
_event_charge = v4._event_charge
_event_charge_is_zero = v4._event_charge_is_zero
_ledger_events = v4._ledger_events
_checkpoint_charge = v4._checkpoint_charge
_relay_has_forbidden_or_invalid_event = v4._relay_has_forbidden_or_invalid_event
_relay_metadata_has_incomplete_or_orphan = v4._relay_metadata_has_incomplete_or_orphan
_relay_metadata_has_compact_or_background = v4._relay_metadata_has_compact_or_background
_base_gates = v4._base_gates
_official_quality_vector = v4._official_quality_vector
_valid_abstention = v4._valid_abstention
_valid_compaction = v4._valid_compaction
_sensitive_guard = v4._sensitive_guard
_safe_mode = v4._safe_mode
_identity_gate = v4._identity_gate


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
            continue
        if index < len(attempts) - 1 and not pair_retry_eligibility(attempt).get("eligible"):
            errors.append(f"{expected['block_id']}: retried after ineligible failure")
    if len(attempts) > MAX_PAIRED_ATTEMPTS:
        errors.append(f"{expected['block_id']}: attempt count exceeds registered limit")
    return selected, errors


def _classify_bfcl_v5(record: dict[str, Any], plan: dict[str, Any]) -> None:
    v4._classify_bfcl_v4(record, plan)
    if plan.get("stratum") == "no_benefit" and plan.get("policy") == "adaptive":
        mode = "local_economic_abstention" if _valid_abstention(record) else None
        record["no_benefit_mechanism_mode"] = mode
        record["fixed_n_v5_gates"] = {
            "base": _base_gates(record),
            "local_economic_abstention": mode == "local_economic_abstention",
        }
        if mode is not None:
            record["status"] = "completed_official"


def _valid_arm_v5(record: Any, plan: dict[str, Any]) -> bool:
    if not isinstance(record, dict):
        return False
    stratum = plan.get("stratum")
    if stratum == "browsergym":
        return v4._valid_arm(record, plan)
    if record.get("status") != "completed_official" or record.get("official_success") is not True:
        return False
    if _official_quality_vector(record, plan) is None:
        return False
    if stratum == "safe":
        return _base_gates(record) if plan.get("policy") == "none" else _safe_mode(record) is not None
    if stratum == "no_benefit":
        return _base_gates(record) if plan.get("policy") == "none" else _valid_abstention(record)
    return _base_gates(record) if plan.get("policy") == "none" else _sensitive_guard(record)


def _fully_valid_completed_arm(record: Any, plan: dict[str, Any]) -> tuple[bool, str]:
    if not isinstance(record, dict) or record.get("status") != "completed_official" or record.get("official_success") is not True:
        return False, "official completed outcome is missing"
    try:
        valid = _valid_arm_v5(record, plan)
        vector = _official_quality_vector(record, plan)
    except (KeyError, TypeError, ValueError):
        return False, "completed arm proof or official quality vector is missing"
    if not valid or vector is None:
        return False, "completed arm proof or official quality vector is invalid"
    return True, "fully valid completed arm"


def _arm_retry_detail(record: Any, plan: dict[str, Any]) -> dict[str, Any]:
    infrastructure, reason = v4._arm_infrastructure_retry_eligible(record)
    if infrastructure:
        return {"eligible": True, "kind": "infrastructure", "reason": reason}
    completed, reason = _fully_valid_completed_arm(record, plan)
    if completed:
        return {"eligible": True, "kind": "completed", "reason": reason}
    return {"eligible": False, "kind": "invalid", "reason": reason}


def pair_retry_eligibility(attempt: Any) -> dict[str, Any]:
    """Allow whole-pair replacement for explicit infrastructure outcomes only."""

    arms = attempt.get("arms") if isinstance(attempt, dict) else None
    if not isinstance(arms, dict) or set(arms) != set(POLICIES):
        return {"eligible": False, "reason": "pair arms do not match the registered policies", "arms": {}}
    plans = attempt.get("plans") if isinstance(attempt.get("plans"), dict) else {}
    if set(plans) != set(POLICIES):
        return {"eligible": False, "reason": "pair plans do not match the registered policies", "arms": {}}
    details: dict[str, dict[str, Any]] = {}
    has_infrastructure = False
    for policy in POLICIES:
        detail = _arm_retry_detail(arms.get(policy), plans[policy])
        details[policy] = detail
        has_infrastructure = has_infrastructure or detail.get("kind") == "infrastructure"
    eligible = has_infrastructure and all(item.get("eligible") is True for item in details.values())
    return {
        "eligible": eligible,
        "reason": "at least one explicit infrastructure arm and all other arms are infrastructure or fully valid" if eligible else "pair is not infrastructure-retryable",
        "arms": details,
    }


def pair_detail(attempt: dict[str, Any], block: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    arms = attempt.get("arms")
    plans = attempt.get("plans") if isinstance(attempt.get("plans"), dict) else {}
    if not isinstance(arms, dict) or set(arms) != set(POLICIES) or set(plans) != set(POLICIES):
        return None, [f"{block['block_id']}: paired arms or plans are missing"]
    if not _identity_gate(arms):
        errors.append(f"{block['block_id']}: paired binary/configuration identity is not equal and fresh")
    for policy in POLICIES:
        if not _valid_arm_v5(arms[policy], plans[policy]):
            errors.append(f"{block['block_id']}:{policy}: proof gates incomplete")
    if errors:
        return None, errors
    browser = block.get("stratum") == "browsergym"
    if browser:
        baseline_vector = v4.fixed._browser_score_vector(arms["none"], plans["none"])
        adaptive_vector = v4.fixed._browser_score_vector(arms["adaptive"], plans["adaptive"])
    else:
        selectors = list(block.get("task_selectors", []))
        baseline_vector = v4.fixed._bfcl_score_vector(arms["none"], selectors)
        adaptive_vector = v4.fixed._bfcl_score_vector(arms["adaptive"], selectors)
    if baseline_vector is None or adaptive_vector is None:
        return None, [f"{block['block_id']}: exact official score vector is missing"]
    equal = baseline_vector == adaptive_vector
    no_regression = all(adaptive[1] >= baseline[1] for baseline, adaptive in zip(baseline_vector, adaptive_vector, strict=True))
    if not equal:
        errors.append(f"{block['block_id']}: adaptive official vector differs")
    if not no_regression:
        errors.append(f"{block['block_id']}: adaptive official score regressed")
    base_cost = v4.fixed._positive_metric(arms["none"], "charged_cost_nano_usd")
    adaptive_cost = v4.fixed._positive_metric(arms["adaptive"], "charged_cost_nano_usd")
    base_tokens = v4.fixed._positive_metric(arms["none"], "raw_total_input_plus_output_tokens")
    adaptive_tokens = v4.fixed._positive_metric(arms["adaptive"], "raw_total_input_plus_output_tokens")
    if None in (base_cost, adaptive_cost, base_tokens, adaptive_tokens):
        errors.append(f"{block['block_id']}: positive provider denominators are missing")
        return None, errors
    assert base_cost is not None and adaptive_cost is not None and base_tokens is not None and adaptive_tokens is not None
    stratum = block.get("stratum")
    mode = _safe_mode(arms["adaptive"]) if stratum == "safe" else "local_economic_abstention" if stratum == "no_benefit" else None
    if stratum == "safe" and mode is None:
        errors.append(f"{block['block_id']}: Adaptive safe arm is neither valid compaction nor valid local abstention")
    if stratum == "no_benefit" and not _valid_abstention(arms["adaptive"]):
        errors.append(f"{block['block_id']}: no-benefit arm did not abstain economically")
    if stratum == "sensitive" and not _sensitive_guard(arms["adaptive"]):
        errors.append(f"{block['block_id']}: sensitive abstention guard failed")
    if errors:
        return None, errors
    return {
        "block_id": block["block_id"],
        "stratum": stratum,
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
            "checkpoint_charge": _checkpoint_charge(arms["adaptive"]),
        },
        "charged_cost_ratio": adaptive_cost / base_cost,
        "raw_token_ratio": adaptive_tokens / base_tokens,
    }, []


def _positive_ratio_logs(values: list[dict[str, Any]], key: str) -> list[float]:
    logs: list[float] = []
    for item in values:
        baseline = item["none"][key]
        adaptive = item["adaptive"][key]
        if baseline <= 0 or adaptive <= 0:
            return []
        logs.append(math.log(adaptive / baseline))
    return logs


def analyze(records: Any, prereg: dict[str, Any] | None = None, *, source_lock: dict[str, Any] | None = None) -> dict[str, Any]:
    if prereg is None or source_lock is None:
        loaded, locked = load_registration()
        prereg = loaded if prereg is None else prereg
        source_lock = locked if source_lock is None else source_lock
    schedule = {item["block_id"]: item for item in build_schedule(prereg, source_lock)}
    raw_values = records.get("blocks", []) if isinstance(records, dict) else records
    values = raw_values if isinstance(raw_values, list) else []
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
    no_benefit = [item for item in details if item["stratum"] == "no_benefit"]
    sensitive = [item for item in details if item["stratum"] == "sensitive"]
    browser = [item for item in details if item["stratum"] == "browsergym"]
    safe_cost_logs = _positive_ratio_logs(safe, "charged_cost_nano_usd")
    safe_token_logs = _positive_ratio_logs(safe, "raw_total_input_plus_output_tokens")
    safe_totals = {
        policy: {
            "charged_cost_nano_usd": sum(item[policy]["charged_cost_nano_usd"] for item in safe),
            "raw_total_input_plus_output_tokens": sum(item[policy]["raw_total_input_plus_output_tokens"] for item in safe),
        }
        for policy in POLICIES
    }
    ratio_of_sums = {
        "charged_cost": safe_totals["adaptive"]["charged_cost_nano_usd"] / safe_totals["none"]["charged_cost_nano_usd"] if safe_totals["none"]["charged_cost_nano_usd"] else None,
        "raw_tokens": safe_totals["adaptive"]["raw_total_input_plus_output_tokens"] / safe_totals["none"]["raw_total_input_plus_output_tokens"] if safe_totals["none"]["raw_total_input_plus_output_tokens"] else None,
    }
    bootstrap = {
        "charged_cost": v4._bootstrap_upper(safe_cost_logs, seed=BOOTSTRAP_SEED),
        "raw_tokens": v4._bootstrap_upper(safe_token_logs, seed=BOOTSTRAP_SEED),
    }
    quality = bool(details) and all(item["score_vector_equal"] and item["no_adaptive_regression"] for item in details)
    no_benefit_guard = len(no_benefit) == len(NO_BENEFIT_BLOCKS) and all(
        item["adaptive"]["mechanism_mode"] == "local_economic_abstention" and item["adaptive"]["checkpoint_charge"] == 0
        for item in no_benefit
    )
    sensitive_guard = len(sensitive) == len(SENSITIVE_BLOCKS) and all(
        item["adaptive"]["sensitive_state_skip"] and not item["adaptive"]["provider_compaction"] and item["adaptive"]["checkpoint_charge"] == 0
        for item in sensitive
    )
    browser_guard = len(browser) == len(BROWSERGYM_BLOCKS) and all(item["score_vector_equal"] and item["no_adaptive_regression"] for item in browser)
    complete = len(details) == len(ALL_BLOCKS) and not missing and not errors
    exposure = sum(item["adaptive"]["mechanism_mode"] == "provider_compaction" for item in safe)
    cost_gate = bool(
        complete
        and len(safe) == len(SAFE_BLOCKS)
        and bootstrap["charged_cost"]["upper"] is not None
        and bootstrap["charged_cost"]["upper"] < 0
        and ratio_of_sums["charged_cost"] is not None
        and ratio_of_sums["charged_cost"] < 1
    )
    raw_secondary_gate = bool(
        complete
        and len(safe) == len(SAFE_BLOCKS)
        and bootstrap["raw_tokens"]["upper"] is not None
        and bootstrap["raw_tokens"]["upper"] < 0
        and ratio_of_sums["raw_tokens"] is not None
        and ratio_of_sums["raw_tokens"] < 1
    )
    if not complete:
        decision = "INCONCLUSIVE_INCOMPLETE_FIXED_N"
    elif exposure < MINIMUM_ACTUAL_COMPACTION_PAIRS:
        decision = "INCONCLUSIVE_INSUFFICIENT_MECHANISM_EXPOSURE"
    elif quality and no_benefit_guard and sensitive_guard and browser_guard and cost_gate:
        decision = "SUPPORTED_FIXED_N_V5"
    else:
        decision = "NOT_SUPPORTED_FIXED_N_V5"
    return {
        "schema_version": prereg["schema_version"],
        "protocol": PROTOCOL,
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
        "all_no_benefit_pairs_abstained": no_benefit_guard,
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
        "status": "registered_adaptive_itt_fixed_n_v5_dry_run",
        "provider_calls": 0,
        "schema_version": prereg["schema_version"],
        "protocol": PROTOCOL,
        "preregistration_sha256": _sha256(PREREG),
        "superseded_preregistration_sha256": _sha256(V4_PREREG),
        "runtime_commit": runtime_head,
        "registered_runtime_commit": RUNTIME_COMMIT,
        "runtime_head": runtime_head,
        "runtime_head_matches": runtime_head == RUNTIME_HEAD,
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "registered_block_count": len(ALL_BLOCKS),
        "required_complete_block_count": len(ALL_BLOCKS),
        "minimum_actual_compaction_pairs": MINIMUM_ACTUAL_COMPACTION_PAIRS,
        "bootstrap": prereg["bootstrap"],
        "schedule": [{"block_id": item["block_id"], "stratum": item["stratum"], "condition": item.get("condition"), "task_selectors": item["task_selectors"], "arm_order": item["arm_order"], "attempt_ids": [attempt["attempt_id"] for attempt in item["attempts"]]} for item in schedule],
        "binary_freshness": freshness,
        "matching_processes": long_horizon.campaign.exact_campaign_processes(processes),
        "runnable": bool(runtime_head == RUNTIME_HEAD and freshness.get("fresh") and long_horizon.campaign.process_snapshot_available(processes) and not long_horizon.campaign.exact_campaign_processes(processes)),
    }


def _base_metadata(block: dict[str, Any], attempt: dict[str, Any]) -> dict[str, Any]:
    return {
        key: block[key]
        for key in ("block_id", "block_index", "stratum", "task_selectors", "arm_order", "seed_label", "seed_wired")
    } | {
        "attempt_index": attempt["attempt_index"],
        "attempt_id": attempt["attempt_id"],
        "registration_sha256": _sha256(PREREG),
        "protocol": PROTOCOL,
    }


def _execute_pair_attempt(
    block: dict[str, Any],
    attempt: dict[str, Any],
    *,
    output: Path,
    prereg: dict[str, Any],
    process_baseline: list[str],
) -> dict[str, Any]:
    """Execute one sealed pair while retaining every terminal attempt artifact."""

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
                v4._normalize_process_isolation(record)
                v4._recompute_gates(record, plan, browser=True)
                v4.fixed._classify_browser(record, plan)
            else:
                record = dict(long_horizon.execute_arm(plan, output=attempt_root, prereg=prereg, process_baseline=process_baseline, registration_path=PREREG))
                v4._normalize_process_isolation(record)
                v4._recompute_gates(record, plan, browser=False)
                _classify_bfcl_v5(record, plan)
        except Exception as error:  # noqa: BLE001 - preserve failed attempt evidence
            record = v4.v3._failure_arm(plan, error)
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


def execute(run_id: str, *, resume: bool = False) -> dict[str, Any]:
    """Run the registered campaign; root owns the single mutable provider run."""

    prereg, source_lock = load_registration()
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
        raise RuntimeError("matching fixed-N v5 campaign process already exists")
    output.mkdir(parents=True, exist_ok=True)
    run_meta_path = output / "run.json"
    if run_meta_path.exists():
        run_meta = _load_json(run_meta_path)
        if not isinstance(run_meta, dict) or run_meta.get("run_id") != run_id or run_meta.get("preregistration_sha256") != _sha256(PREREG) or run_meta.get("runtime_head") != runtime_head:
            raise ValueError("existing run metadata does not match fixed-N v5 registration")
    else:
        long_horizon.campaign.dump(
            run_meta_path,
            {
                "run_id": run_id,
                "protocol": PROTOCOL,
                "runtime_commit": runtime_head,
                "registered_runtime_commit": RUNTIME_COMMIT,
                "runtime_head": runtime_head,
                "preregistration_sha256": _sha256(PREREG),
                "source_lock_sha256": _sha256(SOURCE_LOCK),
                "resume": bool(resume),
            },
        )
    schedule = build_schedule(prereg, source_lock)
    blocks: list[dict[str, Any]] = []
    for block in schedule:
        block_root = output / "blocks" / block["block_id"]
        block_root.mkdir(parents=True, exist_ok=True)
        block_path = block_root / "block.json"
        if block_path.exists():
            existing = _load_json(block_path)
            if not isinstance(existing, dict) or existing.get("registration_sha256") != _sha256(PREREG):
                raise ValueError(f"sealed block artifact does not match fixed-N v5 registration: {block_path}")
            if existing.get("status") == "complete_pair":
                selected, errors = _first_complete_attempt(existing, block)
                if selected is None or errors:
                    raise RuntimeError(f"sealed fixed-N v5 block proof is invalid: {block['block_id']}")
                blocks.append(existing)
                continue
            raise RuntimeError(f"cannot resume an unsealed fixed-N v5 block: {block['block_id']}")
        wrapper = _base_metadata(block, block["attempts"][0])
        wrapper.update({"status": "in_progress", "attempts": [], "selected_attempt_id": None})
        long_horizon.campaign.dump(block_path, wrapper)
        for attempt in block["attempts"]:
            result = _execute_pair_attempt(block, attempt, output=output, prereg=prereg, process_baseline=process_baseline)
            wrapper["attempts"].append(result)
            wrapper["status"] = result["status"]
            long_horizon.campaign.dump(block_path, wrapper)
            if result["status"] == "complete_pair":
                wrapper["selected_attempt_id"] = attempt["attempt_id"]
                wrapper["arms"] = result["arms"]
                long_horizon.campaign.dump(block_path, wrapper)
                break
            if not pair_retry_eligibility(result).get("eligible"):
                wrapper["arms"] = result.get("arms", {})
                long_horizon.campaign.dump(block_path, wrapper)
                break
        blocks.append(wrapper)
        long_horizon.campaign.dump(output / "aggregate.partial.json", {"run_id": run_id, "protocol": PROTOCOL, **analyze(blocks, prereg, source_lock=source_lock)})
        if wrapper.get("status") != "complete_pair":
            break
    aggregate = {"run_id": run_id, "protocol": PROTOCOL, "runtime_head": runtime_head, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), **analyze(blocks, prereg, source_lock=source_lock)}
    long_horizon.campaign.dump(output / "aggregate.json", aggregate)
    return aggregate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="reserved provider-backed execution; root owns the mutable run")
    parser.add_argument("--run-id", help="accepted for interface parity; execution is intentionally not launched here")
    args = parser.parse_args(argv)
    if args.execute:
        print(json.dumps({"status": "blocked", "reason": "V5 provider campaign is root-owned; use dry run only in this lane"}, sort_keys=True))
        return 2
    try:
        print(json.dumps(dry_run(), indent=2, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"status": "error", "error": str(error)}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
