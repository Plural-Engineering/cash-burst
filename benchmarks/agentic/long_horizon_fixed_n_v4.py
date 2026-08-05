#!/usr/bin/env python3
"""Fixed-N Adaptive ITT protocol v4.

Protocol v4 is a fresh, fail-closed supersession of v3.  It keeps the sealed
24-block manifest, quality/economics/traffic/accounting gates, and v3's
outcome-blind whole-pair transport retry rule.  Its process-isolation scope is
the benchmark-owned process set: an unrelated Codex Desktop app-server may
appear or disappear, but only when relay/session provenance proves that it
did not participate in the arm.  Benchmark-owned or ambiguous process drift
still invalidates the arm.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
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
import long_horizon_fixed_n as fixed  # noqa: E402
import long_horizon_fixed_n_v3 as v3  # noqa: E402


PREREG = HERE / "preregistration.long_horizon_fixed_n.v4.json"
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
MINIMUM_ACTUAL_COMPACTION_PAIRS = v3.MINIMUM_ACTUAL_COMPACTION_PAIRS
V3_PREREG = HERE / "preregistration.long_horizon_fixed_n.v3.json"
V3_PREREG_SHA256 = "9a4e4fe1591c4b25c3adb15a4af3bc93c4d9a7868e046cbe61b60539ef63ee76"
RUNTIME_COMMIT = "a5fc26b"
RUNTIME_HEAD = "a5fc26b65aa4dfd5dc916d2af0c0fd1ae9354545"
PROTOCOL = "adaptive_itt_fixed_n_v4"

# These lists are copied intentionally into the v4 source so a retry-predicate
# change cannot be hidden behind an imported implementation.
V4_RETRY_ELIGIBLE_ONLY_WHEN = list(v3.V3_RETRY_ELIGIBLE_ONLY_WHEN)
V4_RETRY_TRIGGER_USES_ONLY = list(v3.V3_RETRY_TRIGGER_USES_ONLY)
V4_RETRY_TRIGGER_NEVER_USES = list(v3.V3_RETRY_TRIGGER_NEVER_USES)
V4_RETRY_SEMANTICS = list(v3.V3_RETRY_SEMANTICS)
ABSTENTION_REQUIRES = list(v3.ABSTENTION_REQUIRES)
COMPACTION_REQUIRES = list(v3.COMPACTION_REQUIRES)
SENSITIVE_GUARD_REQUIRES = list(v3.SENSITIVE_GUARD_REQUIRES)
QUALITY_REQUIRES = v3.QUALITY_REQUIRES

_AMBIENT_CODEX_DESKTOP = re.compile(
    r"^\s*\d+\s+/Applications/ChatGPT\.app/Contents/Resources/codex "
    r"app-server --listen stdio://\s*$"
)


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
        raise ValueError(f"fixed-N v4 registration {label} drifted")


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


def load_registration(
    registration_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load v4 and verify its pinned v3 manifest plus new isolation contract."""

    path = PREREG if registration_path is None else Path(registration_path)
    prereg = _load_json(path)
    source_lock = _load_json(SOURCE_LOCK)
    if not isinstance(prereg, dict):
        raise ValueError("fixed-N v4 registration must contain an object")
    _require(prereg.get("schema_version"), 4, "schema_version")
    _require(prereg.get("protocol"), PROTOCOL, "protocol")
    _require(prereg.get("registered_before_outcomes"), True, "registered_before_outcomes")
    _require(prereg.get("runtime_commit"), RUNTIME_COMMIT, "runtime_commit")
    _require(prereg.get("runtime_head"), RUNTIME_HEAD, "runtime_head")
    base_path = HERE / str(prereg.get("base_preregistration", V3_PREREG.name))
    if base_path != V3_PREREG:
        raise ValueError("fixed-N v4 base registration path is not the pinned v3 file")
    _require(prereg.get("base_preregistration_sha256"), V3_PREREG_SHA256, "base_preregistration_sha256")
    if _sha256(V3_PREREG) != V3_PREREG_SHA256:
        raise ValueError("v3 fixed-N registration hash does not match the sealed supersession")
    base = _load_json(V3_PREREG)
    if not isinstance(base, dict):
        raise ValueError("pinned v3 registration is not an object")
    for field in (
        "model", "policies", "conditions", "strata", "safe_task_selectors",
        "sensitive_task_selectors", "browsergym_tasks", "official_bfcl",
        "official_browsergym", "prices_nano_usd_per_token", "idle_mechanism", "blocks",
    ):
        # The sealed v3 manifest is the immutable source of the 24-block
        # schedule.  v4 may omit a duplicated field on disk, but the returned
        # registration is always expanded and checked byte-for-byte here.
        prereg.setdefault(field, base.get(field))
        _require(prereg.get(field), base.get(field), field)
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
        raise ValueError("fixed-N v4 bootstrap registration is missing")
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
        raise ValueError("fixed-N v4 completion policy must finish after economic outcomes")
    if completion.get("no_keepalive") is not True or completion.get("no_throwaway_messages") is not True:
        raise ValueError("fixed-N v4 cannot use keepalive traffic")
    _require(completion.get("halt_only_on"), ["unretryable provenance", "quality", "isolation", "accounting", "cleanup", "traffic", "source"], "completion_policy.halt_only_on")
    supersedes = prereg.get("supersedes")
    if not isinstance(supersedes, dict) or supersedes.get("fixed_n_v3_sha256") != V3_PREREG_SHA256:
        raise ValueError("fixed-N v4 must supersede the sealed v3 registration")
    _require(prereg.get("process_isolation_scope"), "benchmark_owned_matching_processes", "process_isolation_scope")
    _require(prereg.get("ambient_process_policy"), "ignore only unrelated Codex Desktop app-server lifecycle when relay/session provenance proves non-participation; fail closed for benchmark-owned or ambiguous drift", "ambient_process_policy")
    retry = prereg.get("retry_rule")
    if not isinstance(retry, dict):
        raise ValueError("fixed-N v4 retry rule is missing")
    _require(retry.get("unit"), "whole paired block", "retry_rule.unit")
    _require(retry.get("max_attempts"), MAX_PAIRED_ATTEMPTS, "retry_rule.max_attempts")
    _require(retry.get("eligible_only_when"), V4_RETRY_ELIGIBLE_ONLY_WHEN, "retry_rule.eligible_only_when")
    _require(retry.get("trigger_uses_only"), V4_RETRY_TRIGGER_USES_ONLY, "retry_rule.trigger_uses_only")
    _require(retry.get("trigger_never_uses"), V4_RETRY_TRIGGER_NEVER_USES, "retry_rule.trigger_never_uses")
    _require(retry.get("retry_semantics"), V4_RETRY_SEMANTICS, "retry_rule.retry_semantics")
    _require(retry.get("retain_all_attempts"), True, "retry_rule.retain_all_attempts")
    _require(retry.get("selection"), "first complete paired attempt only", "retry_rule.selection")
    _require(retry.get("exhaustion"), "halt fail-closed and preserve every attempt; no optional extension", "retry_rule.exhaustion")
    return prereg, source_lock


def build_schedule(prereg: dict[str, Any] | None = None, source_lock: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    if prereg is None or source_lock is None:
        prereg, source_lock = load_registration()
    schedule = fixed.build_schedule(prereg, source_lock)
    registration_hash = _sha256(PREREG)
    for block in schedule:
        for plan in block["plans"].values():
            plan["fixed_n_registration_sha256"] = registration_hash
            plan["fixed_n_protocol"] = PROTOCOL
        for attempt in block["attempts"]:
            for plan in attempt["plans"].values():
                plan["fixed_n_registration_sha256"] = registration_hash
                plan["fixed_n_protocol"] = PROTOCOL
    return schedule


# Analysis and proof logic is unchanged by v4 except for the registered
# process scope.  Re-exporting these pure functions prevents a second copy of
# the economics/quality gates from drifting.
_metrics = v3._metrics
_events = v3._events
_checkpoint_events = v3._checkpoint_events
_event_charge = v3._event_charge
_event_charge_is_zero = v3._event_charge_is_zero
_ledger_events = v3._ledger_events
_checkpoint_charge = v3._checkpoint_charge
_relay_has_compact_or_background_event = v3._relay_has_compact_or_background_event
_relay_has_incomplete_or_orphan_event = v3._relay_has_incomplete_or_orphan_event
_relay_has_forbidden_or_invalid_event = v3._relay_has_forbidden_or_invalid_event
_relay_metadata_has_incomplete_or_orphan = v3._relay_metadata_has_incomplete_or_orphan
_relay_metadata_has_compact_or_background = v3._relay_metadata_has_compact_or_background
_base_gates = v3._base_gates
_official_quality_vector = v3._official_quality_vector
_valid_abstention = v3._valid_abstention
_valid_compaction = v3._valid_compaction
_safe_mode = v3._safe_mode
_sensitive_guard = v3._sensitive_guard
_classify_bfcl = v3._classify_bfcl
_valid_arm = v3._valid_arm
_identity_gate = v3._identity_gate
pair_detail = v3.pair_detail
_has_official_outcome = v3._has_official_outcome
_explicit_failure_class = v3._explicit_failure_class
_relay_transport_failure = v3._relay_transport_failure
_arm_infrastructure_retry_eligible = v3._arm_infrastructure_retry_eligible
_fully_valid_completed_arm = v3._fully_valid_completed_arm
_arm_retry_detail = v3._arm_retry_detail
pair_retry_eligibility = v3.pair_retry_eligibility
_attempts = v3._attempts
_first_complete_attempt = v3._first_complete_attempt
_bootstrap_upper = v3._bootstrap_upper


def _ambient_process(line: Any) -> bool:
    return isinstance(line, str) and _AMBIENT_CODEX_DESKTOP.fullmatch(line) is not None


def _without_ambient_processes(lines: Any) -> list[str] | None:
    if not isinstance(lines, list):
        return None
    if any(not isinstance(line, str) for line in lines):
        return None
    return [line for line in lines if not _ambient_process(line)]


def _ambient_only_drift(raw: Any) -> bool:
    """Return true only when every raw process difference is ambient Desktop."""

    if not isinstance(raw, dict) or raw.get("complete") is True:
        return False
    before = _without_ambient_processes(raw.get("baseline"))
    after = _without_ambient_processes(raw.get("after"))
    if before is None or after is None:
        return False
    for line in raw.get("new_processes", []):
        if not _ambient_process(line):
            return False
    for line in raw.get("residual_processes", []):
        if not _ambient_process(line):
            return False
    for change in raw.get("changed_processes", []):
        if not isinstance(change, dict) or not _ambient_process(change.get("before")) or not _ambient_process(change.get("after")):
            return False
    for missing in raw.get("missing_processes", []):
        if not isinstance(missing, dict) or not _ambient_process(missing.get("before")):
            return False
    for issue in raw.get("ambiguous_processes", []):
        # A raw restart entry may mention only ambient process lines; malformed
        # or unavailable snapshots never qualify as an ambient lifecycle.
        if not isinstance(issue, dict):
            return False
        lines = [issue.get(key) for key in ("before", "after") if key in issue]
        if not lines or any(not _ambient_process(line) for line in lines):
            return False
    return bool(raw.get("new_processes") or raw.get("changed_processes") or raw.get("missing_processes"))


def _ambient_nonparticipation_proven(record: Any) -> bool:
    """Require relay/session provenance before ignoring Desktop app-server drift."""

    if not isinstance(record, dict):
        return False
    relay = record.get("relay_proof")
    adapter = record.get("adapter_result")
    if not isinstance(relay, dict) or not isinstance(adapter, dict):
        return False
    safe_relay = relay.get("safe_for_outcomes") is True and relay.get("unsafe_event_count") == 0
    transport_relay = _relay_transport_failure(record)[0]
    if not safe_relay and not transport_relay:
        return False
    if safe_relay and relay.get("provider_event_alignment") is not True:
        return False
    try:
        expected = int(relay.get("expected_provider_sessions"))
        observed = int(relay.get("observed_provider_sessions"))
    except (TypeError, ValueError):
        return False
    if expected <= 0 or observed != expected:
        return False
    ledger = relay.get("ledger")
    if not isinstance(ledger, dict) or ledger.get("cash_burst_session_identity_preserved") is not True:
        return False
    if transport_relay:
        # A failed driver may not persist adapter route/isolation metadata, but
        # the relay ledger still proves one cash-burst session and a terminal
        # upstream transport failure.  Do not weaken the clean-arm path below.
        if adapter.get("all_model_traffic_route") is not None and adapter.get("all_model_traffic_route") != "cash_burst":
            return False
        if adapter.get("model_traffic") is not None and adapter.get("model_traffic") is not True:
            return False
    else:
        if adapter.get("all_model_traffic_route") != "cash_burst" or adapter.get("model_traffic") is not True:
            return False
        if not isinstance(adapter.get("session_fingerprint"), str) or not adapter.get("session_fingerprint"):
            return False
    isolation = adapter.get("app_server_runtime_isolation")
    if transport_relay and isolation is None:
        return True
    if not isinstance(isolation, dict):
        return False
    if isolation.get("inherited_user_services") is not False:
        return False
    if isolation.get("plugins") != {} or isolation.get("mcp_servers") != {}:
        return False
    credentials = isolation.get("credential_handling")
    return isinstance(credentials, dict) and credentials.get("mutates_codex_home") is False


def _normalize_process_isolation(record: dict[str, Any]) -> bool:
    """Scope isolation to benchmark-owned processes with strict provenance.

    The raw broad snapshot remains in ``raw_process_isolation`` for audit.  No
    non-ambient process line, malformed entry, or unproven relay is ignored.
    """

    cleanup = record.get("cleanup")
    raw = cleanup.get("process_isolation") if isinstance(cleanup, dict) else None
    if not isinstance(raw, dict) or raw.get("complete") is True:
        return False
    if not _ambient_only_drift(raw) or not _ambient_nonparticipation_proven(record):
        return False
    before = _without_ambient_processes(raw.get("baseline"))
    after = _without_ambient_processes(raw.get("after"))
    if before is None or after is None:
        return False
    scoped = long_horizon.campaign.reconcile_process_snapshots(before, after)
    if scoped.get("complete") is not True:
        return False
    scoped["scope"] = "benchmark_owned_matching_processes"
    scoped["ambient_codex_desktop_ignored"] = sorted({line for line in [*raw.get("new_processes", []), *raw.get("residual_processes", [])] if _ambient_process(line)})
    scoped["raw_process_isolation"] = raw
    scoped["reason"] = "unrelated Codex Desktop app-server lifecycle ignored after relay/session non-participation proof"
    record["process_isolation"] = scoped
    if isinstance(cleanup, dict):
        cleanup["process_isolation"] = scoped
        snapshot_after = cleanup.get("process_snapshot_after", raw.get("after"))
        cleanup["complete"] = bool(
            cleanup.get("daemon", {}).get("stopped") is True
            and cleanup.get("relay", {}).get("stopped") is True
            and (not cleanup.get("uninstall") or cleanup.get("uninstall", {}).get("returncode") == 0)
            and cleanup.get("launchd_after", {}).get("returncode") != 0
            and not cleanup.get("processes_after")
            and long_horizon.campaign.process_snapshot_available(snapshot_after)
            and scoped.get("complete") is True
        )
    return bool(record.get("cleanup", {}).get("complete") is True)


def _recompute_gates(record: dict[str, Any], plan: dict[str, Any], *, browser: bool) -> None:
    if browser:
        record["fixed_n_guard_gates"] = fixed._browser_guard_gates(record, plan)
        record["status"] = "completed_official" if all(record["fixed_n_guard_gates"].values()) and isinstance(record.get("official_success"), bool) else "incomplete_proof_gate"
    else:
        record["proof_gates"] = long_horizon.proof_gates(record, plan)
        long_horizon._set_arm_status(record)


def _classify_bfcl_v4(record: dict[str, Any], plan: dict[str, Any]) -> None:
    _classify_bfcl(record, plan)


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
                _normalize_process_isolation(record)
                _recompute_gates(record, plan, browser=True)
                fixed._classify_browser(record, plan)
            else:
                record = dict(long_horizon.execute_arm(plan, output=attempt_root, prereg=prereg, process_baseline=process_baseline, registration_path=PREREG))
                _normalize_process_isolation(record)
                _recompute_gates(record, plan, browser=False)
                _classify_bfcl_v4(record, plan)
        except Exception as error:  # noqa: BLE001 - preserve failed attempt evidence
            record = v3._failure_arm(plan, error)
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


def _base_metadata(block: dict[str, Any], attempt: dict[str, Any]) -> dict[str, Any]:
    return {key: block[key] for key in ("block_id", "block_index", "stratum", "task_selectors", "arm_order", "seed_label", "seed_wired")} | {"attempt_index": attempt["attempt_index"], "attempt_id": attempt["attempt_id"], "registration_sha256": _sha256(PREREG), "protocol": PROTOCOL}


def _execute_block(block: dict[str, Any], *, output: Path, prereg: dict[str, Any], source_lock: dict[str, Any], process_baseline: list[str], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    block_root = output / "blocks" / block["block_id"]
    block_root.mkdir(parents=True, exist_ok=True)
    if existing is not None:
        wrapper = dict(existing)
        if wrapper.get("status") == "complete_pair":
            selected, errors = _first_complete_attempt(wrapper, block)
            if selected is None or errors:
                raise RuntimeError(f"sealed fixed-N v4 block proof is invalid: {block['block_id']}")
            return wrapper
        if wrapper.get("attempts"):
            raise RuntimeError(f"cannot resume an unsealed fixed-N v4 block: {block['block_id']}")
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
        if not pair_retry_eligibility(result).get("eligible"):
            wrapper["arms"] = result.get("arms", {})
            long_horizon.campaign.dump(block_root / "block.json", wrapper)
            return wrapper
    return wrapper


def _load_existing_block(path: Path, expected: dict[str, Any]) -> dict[str, Any]:
    value = _load_json(path)
    if not isinstance(value, dict) or value.get("block_id") != expected["block_id"] or value.get("registration_sha256") != _sha256(PREREG):
        raise ValueError(f"sealed block artifact does not match fixed-N v4 registration: {path}")
    return value


def analyze(records: Any, prereg: dict[str, Any] | None = None, *, source_lock: dict[str, Any] | None = None) -> dict[str, Any]:
    if prereg is None or source_lock is None:
        loaded, locked = load_registration()
        prereg = loaded if prereg is None else prereg
        source_lock = locked if source_lock is None else source_lock
    result = v3.analyze(records, prereg, source_lock=source_lock)
    result["schema_version"] = prereg["schema_version"]
    result["protocol"] = PROTOCOL
    return result


def dry_run() -> dict[str, Any]:
    prereg, source_lock = load_registration()
    runtime_head = read_runtime_head()
    schedule = build_schedule(prereg, source_lock)
    freshness = long_horizon.campaign.binary_freshness(REPO, BIN)
    processes = long_horizon.campaign.process_snapshot()
    return {
        "status": "registered_adaptive_itt_fixed_n_v4_dry_run",
        "provider_calls": 0,
        "schema_version": prereg["schema_version"],
        "protocol": PROTOCOL,
        "preregistration_sha256": _sha256(PREREG),
        "superseded_preregistration_sha256": _sha256(V3_PREREG),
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


def execute(run_id: str, *, resume: bool = False) -> dict[str, Any]:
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
        raise RuntimeError("matching fixed-N v4 campaign process already exists")
    output.mkdir(parents=True, exist_ok=True)
    run_meta_path = output / "run.json"
    if run_meta_path.exists():
        run_meta = _load_json(run_meta_path)
        if not isinstance(run_meta, dict) or run_meta.get("run_id") != run_id or run_meta.get("preregistration_sha256") != _sha256(PREREG) or run_meta.get("runtime_head") != runtime_head or run_meta.get("runtime_commit") != runtime_head:
            raise ValueError("existing run metadata does not match fixed-N v4 registration")
    else:
        long_horizon.campaign.dump(run_meta_path, {"run_id": run_id, "protocol": PROTOCOL, "runtime_commit": runtime_head, "registered_runtime_commit": RUNTIME_COMMIT, "runtime_head": runtime_head, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), "resume": bool(resume)})
    schedule = build_schedule(prereg, source_lock)
    blocks: list[dict[str, Any]] = []
    for block in schedule:
        block_path = output / "blocks" / block["block_id"] / "block.json"
        existing = _load_existing_block(block_path, block) if block_path.exists() else None
        result = _execute_block(block, output=output, prereg=prereg, source_lock=source_lock, process_baseline=process_baseline, existing=existing)
        blocks.append(result)
        partial = {"run_id": run_id, "protocol": PROTOCOL, "runtime_commit": runtime_head, "registered_runtime_commit": RUNTIME_COMMIT, "runtime_head": runtime_head, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), **analyze(blocks, prereg, source_lock=source_lock)}
        long_horizon.campaign.dump(output / "aggregate.partial.json", partial)
        if result.get("status") != "complete_pair":
            break
    aggregate = {"run_id": run_id, "protocol": PROTOCOL, "runtime_commit": runtime_head, "registered_runtime_commit": RUNTIME_COMMIT, "runtime_head": runtime_head, "preregistration_sha256": _sha256(PREREG), "source_lock_sha256": _sha256(SOURCE_LOCK), **analyze(blocks, prereg, source_lock=source_lock)}
    long_horizon.campaign.dump(output / "aggregate.json", aggregate)
    return aggregate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="run provider-backed fixed-N v4 trial")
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
