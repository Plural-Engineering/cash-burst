#!/usr/bin/env python3
"""Preregistered BrowserGym MiniWoB++ persistent-session cache-burst lane."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import run as campaign  # noqa: E402
from adapters.browsergym.protocol import (  # noqa: E402
    BROWSERGYM_COMMIT,
    LONG_HORIZON_BOUNDARY_COUNT,
    LONG_HORIZON_SEED,
    LONG_HORIZON_TASK_HTML_PATH,
    LONG_HORIZON_TASK_HTML_SHA256,
    LONG_HORIZON_TASK_STEPS,
    LONG_HORIZON_TASKS,
    LONG_HORIZON_TOTAL_STEPS,
    MINIWOB_COMMIT,
)

PREREG = ROOT / "preregistration.browsergym.long_horizon.json"
SOURCE_LOCK = ROOT / "official_sources.lock.json"
BIN = REPO / "target" / "debug" / "cash-burst"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_registration() -> tuple[dict[str, Any], dict[str, Any]]:
    prereg = json.loads(PREREG.read_text())
    source_lock = json.loads(SOURCE_LOCK.read_text())
    if prereg.get("schema_version") != 1:
        raise ValueError("BrowserGym long-horizon schema mismatch")
    if prereg.get("registered_before_outcomes") is not True:
        raise ValueError("BrowserGym campaign was not preregistered")
    if prereg.get("policies") != ["none", "adaptive"]:
        raise ValueError("BrowserGym campaign must register none and adaptive")
    if prereg.get("conditions") != ["forced_cache_burst"]:
        raise ValueError("BrowserGym campaign condition drifted")
    if prereg.get("repetitions") != 1 or prereg.get("seeds") != [42]:
        raise ValueError("BrowserGym campaign repetition or seed drifted")
    if prereg.get("registered_trajectory_count") != 2:
        raise ValueError("BrowserGym campaign must contain one matched pair")
    if prereg.get("tasks") != [*LONG_HORIZON_TASKS]:
        raise ValueError("BrowserGym task order drifted")
    if prereg.get("task_steps") != LONG_HORIZON_TASK_STEPS:
        raise ValueError("BrowserGym task action counts drifted")
    if prereg.get("expected_action_turn_count") != LONG_HORIZON_TOTAL_STEPS:
        raise ValueError("BrowserGym action count must be exactly 17")
    if prereg.get("expected_boundary_count") != LONG_HORIZON_BOUNDARY_COUNT:
        raise ValueError("BrowserGym boundary count must be exactly 16")
    official = prereg.get("official", {})
    source = next(
        (item for item in source_lock.get("sources", []) if item.get("suite") == "browsergym_miniwob"),
        None,
    )
    if not isinstance(source, dict):
        raise ValueError("BrowserGym source lock is missing")
    if (source.get("url"), source.get("commit"), source.get("release")) != (
        official.get("browsergym_repository"),
        official.get("browsergym_revision"),
        official.get("browsergym_release"),
    ):
        raise ValueError("BrowserGym source lock does not match preregistration")
    secondary = source.get("secondary_sources", [])
    miniwob = next((item for item in secondary if item.get("name") == "miniwob-plusplus"), None)
    if not isinstance(miniwob, dict) or miniwob.get("commit") != MINIWOB_COMMIT:
        raise ValueError("MiniWoB++ source lock does not match preregistration")
    registered_long = source.get("long_horizon")
    if not isinstance(registered_long, dict):
        raise ValueError("BrowserGym source lock lacks long-horizon payload pins")
    prereg_fields = {
        "registered_action_turn_count": "expected_action_turn_count",
        "registered_boundary_count": "expected_boundary_count",
    }
    for field in ("tasks", "seed", "registered_action_turn_count", "registered_boundary_count", "task_steps"):
        if registered_long.get(field) != prereg.get(prereg_fields.get(field, field)):
            raise ValueError(f"BrowserGym source lock {field} drifted")
    payloads = prereg.get("task_payloads", {})
    locked_payloads = registered_long.get("task_html", {})
    if set(payloads) != set(LONG_HORIZON_TASKS) or set(locked_payloads) != set(LONG_HORIZON_TASKS):
        raise ValueError("BrowserGym task payload registration is incomplete")
    for task in LONG_HORIZON_TASKS:
        expected = payloads[task]
        locked = locked_payloads[task]
        if expected != locked or expected.get("path") != LONG_HORIZON_TASK_HTML_PATH[task] or expected.get("sha256") != LONG_HORIZON_TASK_HTML_SHA256[task]:
            raise ValueError(f"BrowserGym task payload hash lock drifted for {task}")
    return prereg, source_lock


def build_plan(prereg: dict[str, Any], policy: str, source_lock: dict[str, Any]) -> dict[str, Any]:
    if policy not in prereg["policies"]:
        raise ValueError(f"unsupported BrowserGym policy: {policy}")
    return {
        "campaign_schema_version": prereg["schema_version"],
        "trajectory_id": f"browsergym_miniwob_long_horizon.r0.forced_cache_burst.{policy}",
        "suite": "browsergym_miniwob_long_horizon",
        "task_selector": LONG_HORIZON_TASKS[0],
        "task_selectors": [*LONG_HORIZON_TASKS],
        "tasks": [*LONG_HORIZON_TASKS],
        "task_steps": dict(LONG_HORIZON_TASK_STEPS),
        "task_payloads": json.loads(json.dumps(prereg["task_payloads"])),
        "condition": "forced_cache_burst",
        "policy": policy,
        "repeat": 0,
        "seed": LONG_HORIZON_SEED,
        "revision": BROWSERGYM_COMMIT,
        "secondary_revision": MINIWOB_COMMIT,
        "release": prereg["official"]["browsergym_release"],
        "official_scorer": prereg["official"]["scorer"],
        "expected_turn_count": LONG_HORIZON_TOTAL_STEPS,
        "expected_boundary_count": LONG_HORIZON_BOUNDARY_COUNT,
    }


def shared_identity(prereg: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    shared = {
        key: value
        for key, value in plan.items()
        if key not in {"policy", "trajectory_id"}
    }
    config = {
        "model": prereg["model"],
        "condition": plan["condition"],
        "suite": plan["suite"],
        "tasks": plan["tasks"],
        "task_steps": plan["task_steps"],
        "seed": plan["seed"],
        "expected_turn_count": plan["expected_turn_count"],
        "expected_boundary_count": plan["expected_boundary_count"],
        "idle_mechanism": prereg["idle_mechanism"],
        "prices_nano_usd_per_token": prereg["prices_nano_usd_per_token"],
        "plan": shared,
    }
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    freshness = campaign.binary_freshness(REPO, BIN)
    return {
        "binary_path": str(BIN.resolve()),
        "binary_sha256": _sha256(BIN) if BIN.is_file() else None,
        "binary_fresh": freshness.get("fresh") is True,
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "preregistration_sha256": _sha256(PREREG),
        "configuration_sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _progress_proof(artifacts: Path) -> dict[str, Any]:
    path = artifacts / "progress.ndjson"
    try:
        events = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        return {"path": str(path), "complete": False, "error": str(error)}
    starts = [item for item in events if item.get("event") == "official_turn_started"]
    completes = [item for item in events if item.get("event") == "official_turn_completed"]
    provider_started = [item for item in events if item.get("event") == "provider_call_started"]
    provider_finished = [item for item in events if item.get("event") == "provider_call_finished"]
    expected = list(range(LONG_HORIZON_TOTAL_STEPS))
    starts_global = [item.get("global_turn") for item in starts]
    completes_global = [item.get("global_turn") for item in completes]
    complete = (
        starts_global == expected
        and completes_global == expected
        and len(provider_started) == LONG_HORIZON_TOTAL_STEPS
        and len(provider_finished) == LONG_HORIZON_TOTAL_STEPS
        and all(item.get("outcome") == "success" for item in provider_finished)
    )
    return {
        "path": str(path),
        "complete": complete,
        "event_count": len(events),
        "official_turn_started_count": len(starts),
        "official_turn_completed_count": len(completes),
        "provider_call_started_count": len(provider_started),
        "provider_call_finished_count": len(provider_finished),
        "global_turns": starts_global,
    }


def _is_success_status(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        status = int(value)
    except (TypeError, ValueError):
        return False
    return 200 <= status < 300


def compaction_proof(metrics: dict[str, Any], relay: dict[str, Any]) -> dict[str, Any]:
    events = metrics.get("events", []) if isinstance(metrics.get("events", []), list) else []
    compactions = [
        event for event in events
        if isinstance(event, dict)
        and event.get("event_kind") == "checkpoint"
        and event.get("outcome") == "success"
    ]
    compaction_indices = {
        index
        for index, event in enumerate(events)
        if isinstance(event, dict)
        and event.get("event_kind") == "checkpoint"
        and event.get("outcome") == "success"
    }
    rewrites = []
    for index, event in enumerate(events):
        if not isinstance(event, dict) or event.get("event_kind") != "request":
            continue
        forwarded = event.get("forwarded_tokens", event.get("estimated_forwarded_input_tokens"))
        uncompacted = event.get("uncompacted_tokens", event.get("estimated_uncompacted_input_tokens"))
        try:
            if (
                int(forwarded) > 0
                and int(uncompacted) > int(forwarded)
                and any(compaction_index < index for compaction_index in compaction_indices)
            ):
                rewrites.append(event)
        except (TypeError, ValueError):
            continue
    ledger_events = relay.get("ledger", {}).get("events", [])
    if not isinstance(ledger_events, list):
        ledger_events = []
    standalone = [
        item for item in ledger_events
        if isinstance(item, dict) and item.get("classification") == "background_checkpoint"
    ]
    provider_observed = bool(compactions) and any(
        _is_success_status(item.get("upstream_status"))
        and item.get("upstream_path") == "/responses/compact"
        for item in standalone
    )
    return {
        "successful_checkpoint_count": len(compactions),
        "strictly_smaller_rewrite_count": len(rewrites),
        "provider_observed_standalone_compaction": provider_observed,
        "later_rewrite_shrank": bool(rewrites),
        "standalone_checkpoint_paths": [item.get("upstream_path") for item in standalone],
    }


def source_proof(plan: dict[str, Any], artifacts: Path, result: dict[str, Any]) -> dict[str, Any]:
    try:
        provenance = json.loads((artifacts / "provenance.json").read_text())
        records = provenance.get("task_records")
        expected_tasks = plan["tasks"]
        task_scores = result.get("task_scores")
        matches = (
            provenance.get("browsergym", {}).get("commit") == plan["revision"]
            and provenance.get("browsergym", {}).get("dirty") is False
            and provenance.get("miniwob", {}).get("commit") == plan["secondary_revision"]
            and provenance.get("miniwob", {}).get("dirty") is False
            and provenance.get("tasks") == expected_tasks
            and provenance.get("seed") == plan["seed"]
            and provenance.get("registered_action_turn_count") == plan["expected_turn_count"]
            and provenance.get("registered_boundary_count") == plan["expected_boundary_count"]
            and isinstance(records, list)
            and len(records) == len(expected_tasks)
            and all(
                item.get("task") == task
                and item.get("html_path") == LONG_HORIZON_TASK_HTML_PATH[task]
                and item.get("html_sha256") == LONG_HORIZON_TASK_HTML_SHA256[task]
                and item.get("expected_steps") == LONG_HORIZON_TASK_STEPS[task]
                for item, task in zip(records, expected_tasks, strict=True)
            )
            and isinstance(task_scores, list)
            and len(task_scores) == len(expected_tasks)
            and [item.get("task") for item in task_scores] == expected_tasks
            and all(
                item.get("official_success") is True
                and item.get("official_reward") == 1.0
                and item.get("steps") == LONG_HORIZON_TASK_STEPS[item.get("task")]
                for item in task_scores
            )
        )
        return {
            "expected_revision": plan["revision"],
            "resolved_revision": provenance.get("browsergym", {}).get("commit"),
            "secondary_revision": provenance.get("miniwob", {}).get("commit"),
            "task_scores": task_scores,
            "matches": matches,
        }
    except (OSError, json.JSONDecodeError, TypeError, KeyError) as error:
        return {"expected_revision": plan["revision"], "matches": False, "error": str(error)}


def proof_gates(record: dict[str, Any], plan: dict[str, Any]) -> dict[str, bool]:
    result = record.get("adapter_result", {})
    metrics = record.get("provider_metrics", {})
    tasks = result.get("task_scores")
    compaction = record.get("compaction_proof", {})
    return {
        "official_tasks": isinstance(tasks, list)
        and len(tasks) == len(plan["tasks"])
        and [item.get("task") for item in tasks] == plan["tasks"]
        and all(
            item.get("official_success") is True
            and item.get("official_reward") == 1.0
            and item.get("steps") == plan["task_steps"].get(item.get("task"))
            for item in tasks
        ),
        "source": record.get("source_proof", {}).get("matches") is True,
        "metrics": metrics.get("complete_for_accounting") is True,
        "traffic_counted": (
            metrics.get("foreground_event_count") == LONG_HORIZON_TOTAL_STEPS
            and result.get("provider_turn_count") == LONG_HORIZON_TOTAL_STEPS
            and result.get("synthetic_turn_count") == 0
        ),
        "boundary_count": (
            result.get("boundary_signal_count") == LONG_HORIZON_BOUNDARY_COUNT
            and record.get("relay_proof", {}).get("boundary_signal_count")
            == LONG_HORIZON_BOUNDARY_COUNT
        ),
        "heartbeat": record.get("heartbeat_proof", {}).get("complete") is True,
        "cleanup": record.get("cleanup", {}).get("complete") is True,
        "process_isolation": record.get("process_isolation", {}).get("complete") is True,
        "relay": record.get("relay_proof", {}).get("safe_for_outcomes") is True,
        "compaction": plan["policy"] == "none"
        or (
            compaction.get("provider_observed_standalone_compaction") is True
            and compaction.get("later_rewrite_shrank") is True
        ),
    }


def execute_arm(plan: dict[str, Any], *, output: Path, prereg: dict[str, Any], process_baseline: list[str]) -> dict[str, Any]:
    root = output / "isolated" / plan["policy"]
    artifacts = output / "raw" / plan["policy"]
    runtime = root / "official-runtime"
    record: dict[str, Any] = {**plan, "status": "incomplete_infrastructure"}
    record["identity"] = shared_identity(prereg, plan)
    lifecycle, provision = campaign.provision(
        root,
        policy=plan["policy"],
        condition=plan["condition"],
        preregistration=prereg,
        process_baseline=process_baseline,
    )
    record["lifecycle"] = provision
    try:
        if not provision.get("endpoint"):
            record["blocker"] = provision.get("blocker", "provisioning failed")
            return record
        result, execution = campaign.run_adapter(
            plan,
            endpoint=provision["endpoint"],
            artifact_dir=artifacts,
            runtime_dir=runtime,
            preregistration=prereg,
            control_url=lifecycle.control_url,
            control_secret=lifecycle.control_secret,
        )
        record["adapter_result"] = result
        record["adapter_execution"] = execution
        record["official_success"] = result.get("official_success")
        record["task_scores"] = result.get("task_scores")
        record["source_proof"] = source_proof(plan, artifacts, result)
        record["heartbeat_proof"] = _progress_proof(artifacts)
    except Exception as error:  # noqa: BLE001 - fail closed at arm boundary
        record["blocker"] = f"{type(error).__name__}: {campaign.scrub(str(error))}"
    finally:
        record["process_stop"] = {
            "daemon": campaign.terminate_owned(lifecycle.daemon),
            "relay": campaign.terminate_owned(lifecycle.relay),
        }
        lifecycle.daemon = None
        lifecycle.relay = None
        metrics = campaign.provider_metrics(root / "state" / "metrics.sqlite", prereg)
        record["provider_metrics"] = metrics
        if artifacts.exists():
            campaign.dump(artifacts / "provider-events.json", metrics)
        record["relay_proof"] = campaign.relay_proof(
            root / "relay-ledger.json", 1, metrics
        )
        record["cleanup"] = campaign.cleanup(lifecycle, process_baseline=process_baseline)
        record["process_isolation"] = record["cleanup"].get("process_isolation", {})
        if "source_proof" not in record:
            record["source_proof"] = {"matches": False, "error": "adapter did not produce provenance"}
        if "heartbeat_proof" not in record:
            record["heartbeat_proof"] = _progress_proof(artifacts)
        record["compaction_proof"] = compaction_proof(metrics, record["relay_proof"])
        record["proof_gates"] = proof_gates(record, plan)
        record["status"] = "completed_official" if all(record["proof_gates"].values()) else "incomplete_proof_gate"
    return record


def build_aggregate(
    prereg: dict[str, Any], run_id: str, records: list[dict[str, Any]]
) -> dict[str, Any]:
    if len(records) != 2:
        raise ValueError("BrowserGym aggregate requires exactly two policy records")
    if prereg.get("policies") != ["none", "adaptive"]:
        raise ValueError("BrowserGym aggregate requires the registered none/adaptive pair")
    by_policy: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict) or record.get("policy") not in prereg["policies"]:
            raise ValueError("BrowserGym aggregate contains an unknown policy record")
        policy = record["policy"]
        if policy in by_policy:
            raise ValueError(f"BrowserGym aggregate contains duplicate {policy} record")
        by_policy[policy] = record
    if set(by_policy) != set(prereg["policies"]):
        raise ValueError("BrowserGym aggregate is missing one registered policy record")
    baseline = by_policy["none"]
    adaptive = by_policy["adaptive"]

    def score_vector(record: dict[str, Any]) -> list[dict[str, Any]] | None:
        scores = record.get("task_scores")
        tasks = prereg.get("tasks")
        task_steps = prereg.get("task_steps")
        if (
            not isinstance(scores, list)
            or not isinstance(tasks, list)
            or not isinstance(task_steps, dict)
        ):
            return None
        if len(scores) != len(tasks):
            return None
        vector: list[dict[str, Any]] = []
        for expected_task, item in zip(tasks, scores, strict=True):
            if not isinstance(expected_task, str) or not isinstance(item, dict):
                return None
            vector.append(
                {
                    "task": item.get("task"),
                    "official_reward": item.get("official_reward"),
                    "steps": item.get("steps"),
                    "official_success": item.get("official_success"),
                }
            )
        return vector

    baseline_vector = score_vector(baseline)
    adaptive_vector = score_vector(adaptive)

    def valid_official_vector(vector: list[dict[str, Any]] | None) -> bool:
        tasks = prereg.get("tasks")
        task_steps = prereg.get("task_steps")
        if (
            vector is None
            or not isinstance(tasks, list)
            or not isinstance(task_steps, dict)
        ):
            return False
        return all(
            item.get("task") == task
            and item.get("official_success") is True
            and isinstance(item.get("official_reward"), (int, float))
            and not isinstance(item.get("official_reward"), bool)
            and item.get("official_reward") == 1.0
            and isinstance(item.get("steps"), int)
            and not isinstance(item.get("steps"), bool)
            and item.get("steps") == task_steps.get(task)
            for item, task in zip(vector, tasks, strict=True)
        )

    quality_equal = bool(
        valid_official_vector(baseline_vector)
        and valid_official_vector(adaptive_vector)
        and baseline_vector == adaptive_vector
    )
    baseline_identity = baseline.get("identity")
    adaptive_identity = adaptive.get("identity")
    identity_equal = bool(
        isinstance(baseline_identity, dict)
        and isinstance(adaptive_identity, dict)
        and baseline_identity == adaptive_identity
        and baseline_identity.get("binary_fresh") is True
    )
    base_metrics = baseline.get("provider_metrics")
    adaptive_metrics = adaptive.get("provider_metrics")
    if not isinstance(base_metrics, dict):
        base_metrics = {}
    if not isinstance(adaptive_metrics, dict):
        adaptive_metrics = {}

    def metric(metrics: dict[str, Any], key: str) -> int | float | None:
        value = metrics.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            return None
        return value

    baseline_cost = metric(base_metrics, "charged_cost_nano_usd")
    adaptive_cost = metric(adaptive_metrics, "charged_cost_nano_usd")
    baseline_tokens = metric(base_metrics, "raw_total_input_plus_output_tokens")
    adaptive_tokens = metric(adaptive_metrics, "raw_total_input_plus_output_tokens")
    economics = {
        "adaptive_cost_lower": adaptive_cost is not None
        and baseline_cost is not None
        and adaptive_cost < baseline_cost,
        "adaptive_raw_tokens_lower": adaptive_tokens is not None
        and baseline_tokens is not None
        and adaptive_tokens < baseline_tokens,
    }
    required_gates = {
        "official_tasks",
        "source",
        "metrics",
        "traffic_counted",
        "boundary_count",
        "heartbeat",
        "cleanup",
        "process_isolation",
        "relay",
        "compaction",
    }

    def proof_complete(record: dict[str, Any]) -> bool:
        gates = record.get("proof_gates")
        return bool(
            record.get("status") == "completed_official"
            and isinstance(gates, dict)
            and required_gates.issubset(gates)
            and all(value is True for value in gates.values())
        )

    proof_gates_complete = proof_complete(baseline) and proof_complete(adaptive)
    provider_accounting = {
        "none": {
            "raw_input_plus_output_tokens": baseline_tokens,
            "charged_cost_nano_usd": baseline_cost,
            "foreground_event_count": base_metrics.get("foreground_event_count"),
            "background_event_count": base_metrics.get("background_event_count"),
        },
        "adaptive": {
            "raw_input_plus_output_tokens": adaptive_tokens,
            "charged_cost_nano_usd": adaptive_cost,
            "foreground_event_count": adaptive_metrics.get("foreground_event_count"),
            "background_event_count": adaptive_metrics.get("background_event_count"),
        },
    }
    aggregate = {
        "schema_version": prereg["schema_version"],
        "run_id": run_id,
        "tasks": list(prereg.get("tasks", LONG_HORIZON_TASKS)),
        "registered_action_turn_count": prereg.get(
            "expected_action_turn_count", LONG_HORIZON_TOTAL_STEPS
        ),
        "registered_boundary_count": prereg.get(
            "expected_boundary_count", LONG_HORIZON_BOUNDARY_COUNT
        ),
        "records": [baseline, adaptive],
        "identity": {
            "none": baseline_identity,
            "adaptive": adaptive_identity,
            "equal": identity_equal,
        },
        "quality_scores_equal": quality_equal,
        "quality_score_vector": {
            "none": baseline_vector,
            "adaptive": adaptive_vector,
        },
        "identity_gate": identity_equal,
        "proof_gates_complete": proof_gates_complete,
        "proof_gates": {
            "none": baseline.get("proof_gates"),
            "adaptive": adaptive.get("proof_gates"),
        },
        "provider_accounting": provider_accounting,
        "economics": economics,
        "decision": "supported"
        if quality_equal and identity_equal and proof_gates_complete and all(economics.values())
        else "rejected_or_inconclusive",
    }
    return aggregate


def _read_artifact_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"unable to read artifact {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"artifact {path} must contain a JSON object")
    return value


def rebuild_arm_from_artifacts(
    plan: dict[str, Any], *, output: Path, prereg: dict[str, Any]
) -> dict[str, Any]:
    """Reconstruct an arm without starting a daemon, relay, or provider call."""

    root = output / "isolated" / plan["policy"]
    artifacts = output / "raw" / plan["policy"]
    required = (
        artifacts / "adapter_result.json",
        artifacts / "provider-events.json",
        artifacts / "provenance.json",
        artifacts / "progress.ndjson",
        root / "relay-ledger.json",
    )
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise ValueError(
            f"cannot finalize {plan['policy']}; required artifacts are missing: {missing}"
        )
    result = _read_artifact_json(artifacts / "adapter_result.json")
    metrics = _read_artifact_json(artifacts / "provider-events.json")
    record: dict[str, Any] = {**plan, "status": "incomplete_artifact_reconstruction"}
    record["identity"] = shared_identity(prereg, plan)
    record["adapter_result"] = result
    execution_path = artifacts / "driver-execution.json"
    record["adapter_execution"] = (
        _read_artifact_json(execution_path)
        if execution_path.is_file()
        else {"reconstructed": True, "artifact": None}
    )
    record["official_success"] = result.get("official_success")
    record["task_scores"] = result.get("task_scores")
    record["source_proof"] = source_proof(plan, artifacts, result)
    record["provider_metrics"] = metrics
    record["heartbeat_proof"] = _progress_proof(artifacts)
    record["relay_proof"] = campaign.relay_proof(root / "relay-ledger.json", 1, metrics)
    record["compaction_proof"] = compaction_proof(metrics, record["relay_proof"])
    # The interrupted process did not persist cleanup/process snapshots. Keep
    # both gates false instead of inferring them from a post-hoc process list.
    record["cleanup"] = {
        "available": False,
        "complete": False,
        "reason": "cleanup evidence was not persisted by the interrupted run",
    }
    record["process_isolation"] = {
        "available": False,
        "complete": False,
        "reason": "process isolation evidence was not persisted by the interrupted run",
    }
    record["artifact_reconstruction"] = {
        "network_calls": 0,
        "reexecuted": False,
    }
    record["proof_gates"] = proof_gates(record, plan)
    record["status"] = "completed_official" if all(record["proof_gates"].values()) else "incomplete_proof_gate"
    return record


def finalize(run_id: str) -> dict[str, Any]:
    """Seal an aggregate from persisted artifacts only."""

    prereg, source_lock = load_registration()
    output = ROOT / "results" / run_id
    if not output.is_dir():
        raise ValueError(f"run artifacts do not exist: {output}")
    aggregate_path = output / "aggregate.json"
    if aggregate_path.exists():
        raise ValueError(f"refusing to overwrite sealed aggregate {aggregate_path}")
    plans = [build_plan(prereg, policy, source_lock) for policy in prereg["policies"]]
    records = [
        rebuild_arm_from_artifacts(plan, output=output, prereg=prereg)
        for plan in plans
    ]
    aggregate = build_aggregate(prereg, run_id, records)
    aggregate["finalization"] = {
        "mode": "artifact_rebuild",
        "network_calls": 0,
        "reexecuted_arms": False,
        "sealed_from": [
            "adapter_result.json",
            "provider-events.json",
            "provenance.json",
            "progress.ndjson",
            "relay-ledger.json",
        ],
    }
    campaign.dump(aggregate_path, aggregate)
    return aggregate


def dry_run() -> dict[str, Any]:
    prereg, source_lock = load_registration()
    plans = [build_plan(prereg, policy, source_lock) for policy in prereg["policies"]]
    processes = campaign.process_snapshot()
    freshness = campaign.binary_freshness(REPO, BIN)
    return {
        "status": "registered_dry_run",
        "preregistration_sha256": _sha256(PREREG),
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "plans": plans,
        "binary_freshness": freshness,
        "matching_processes": campaign.exact_campaign_processes(processes),
        "process_snapshot_available": campaign.process_snapshot_available(processes),
        "runnable": bool(freshness.get("fresh") and campaign.process_snapshot_available(processes) and not campaign.exact_campaign_processes(processes)),
    }


def execute(run_id: str) -> dict[str, Any]:
    prereg, source_lock = load_registration()
    output = ROOT / "results" / run_id
    if output.exists():
        raise ValueError(f"refusing to overwrite {output}")
    freshness = campaign.binary_freshness(REPO, BIN)
    if freshness.get("fresh") is not True:
        raise RuntimeError(f"binary freshness preflight failed: {freshness.get('blocker')}")
    baseline = campaign.process_snapshot()
    if campaign.exact_campaign_processes(baseline):
        raise RuntimeError("matching campaign process already exists")
    output.mkdir(parents=True)
    records = [
        execute_arm(
            build_plan(prereg, policy, source_lock),
            output=output,
            prereg=prereg,
            process_baseline=baseline,
        )
        for policy in prereg["policies"]
    ]
    aggregate = build_aggregate(prereg, run_id, records)
    campaign.dump(output / "aggregate.json", aggregate)
    return aggregate


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--finalize", action="store_true")
    parser.add_argument("--run-id", default=f"browsergym-long-horizon-{int(time.time())}")
    args = parser.parse_args()
    if args.execute and args.finalize:
        parser.error("--execute and --finalize are mutually exclusive")
    result = finalize(args.run_id) if args.finalize else execute(args.run_id) if args.execute else dry_run()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
