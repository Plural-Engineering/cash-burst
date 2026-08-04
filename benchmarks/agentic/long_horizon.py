#!/usr/bin/env python3
"""Preregistered two-arm BFCL 109/110/131 persistent-session campaign.

The default command is a read-only dry run. ``--execute`` is deliberately
explicit because it can spend provider credits and requires host Codex OAuth.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from collections.abc import Sequence
from typing import Any

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import run as campaign  # noqa: E402

PREREG_V1 = ROOT / "preregistration.long_horizon.json"
PREREG = ROOT / "preregistration.long_horizon.v2.json"
SOURCE_LOCK = ROOT / "official_sources.lock.json"
BIN = REPO / "target" / "debug" / "cash-burst"
TASKS = (
    "multi_turn_long_context/multi_turn_long_context_109",
    "multi_turn_long_context/multi_turn_long_context_110",
    "multi_turn_base/multi_turn_base_131",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_registration() -> tuple[dict[str, Any], dict[str, Any]]:
    prereg = json.loads(PREREG.read_text())
    superseded = json.loads(PREREG_V1.read_text())
    if prereg.get("supersedes") != PREREG_V1.name:
        raise ValueError("long-horizon registration must identify its superseded v1")
    if prereg.get("supersedes_sha256") != _sha256(PREREG_V1):
        raise ValueError("superseded long-horizon registration changed")
    # V2 changes only the bounded, driver-controlled idle protocol.  Keep the
    # outcome-exposed v1 immutable and prove that task order, trajectory shape,
    # quality/economics gates, and source identity remain unchanged.
    for field in (
        "primary_question",
        "model",
        "policies",
        "conditions",
        "repetitions",
        "seeds",
        "registered_trajectory_count",
        "task_selectors",
        "expected_turn_count",
        "expected_boundary_count",
        "official",
        "prices_nano_usd_per_token",
        "analysis",
    ):
        if prereg.get(field) != superseded.get(field):
            raise ValueError(f"v2 registration changed the registered {field} gate")
    source_lock = json.loads(SOURCE_LOCK.read_text())
    if prereg.get("registered_before_outcomes") is not True:
        raise ValueError("long-horizon campaign was not preregistered")
    if prereg.get("policies") != ["none", "adaptive"]:
        raise ValueError("long-horizon campaign must register none and adaptive")
    if prereg.get("task_selectors") != list(TASKS):
        raise ValueError("registered task order must be exactly 109, 110, 131")
    if prereg.get("expected_turn_count") != 20 or prereg.get("expected_boundary_count") != 19:
        raise ValueError("registered horizon must contain twenty turns and nineteen boundaries")
    if prereg.get("registered_trajectory_count") != 2:
        raise ValueError("long-horizon campaign must contain one matched pair")
    mechanism = prereg.get("idle_mechanism")
    if not isinstance(mechanism, dict):
        raise ValueError("long-horizon idle mechanism is missing")
    if mechanism.get("natural_provider_ttl_claimed") is not False:
        raise ValueError("driver-controlled TTL must not be described as provider TTL")
    ttl = mechanism.get("cash_burst_ttl_seconds")
    margin = mechanism.get("cash_burst_safety_margin_seconds")
    idle = mechanism.get("idle_seconds")
    settle = mechanism.get("background_settle_seconds")
    if not all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in (ttl, margin, idle, settle)
    ):
        raise ValueError("idle mechanism values must be numeric")
    if not (0 < margin < ttl < idle and 0 < settle <= 120):
        raise ValueError("idle mechanism must cross the local TTL with bounded settle")
    source = next(
        (item for item in source_lock.get("sources", []) if item.get("suite") == "bfcl_v4_multi_turn"),
        None,
    )
    if source is None:
        raise ValueError("BFCL source lock is missing")
    official = prereg["official"]
    if (source.get("url"), source.get("commit"), source.get("release")) != (
        official["repository"], official["revision"], official["release"]
    ):
        raise ValueError("BFCL source lock does not match the preregistration")
    registered = source.get("registered_tasks", {})
    if any(task not in registered for task in TASKS):
        raise ValueError("source lock is missing one or more registered BFCL tasks")
    return prereg, source_lock


def build_plan(
    prereg: dict[str, Any],
    policy: str,
    source_lock: dict[str, Any],
    *,
    task_selectors: Sequence[str] | None = None,
    seed: Any | None = None,
    trajectory_id: str | None = None,
) -> dict[str, Any]:
    """Build one long-horizon arm plan.

    The original V2 command remains byte-for-byte equivalent when the optional
    arguments are omitted.  Repeated campaigns use the optional task order and
    block-labelled seed to construct a deterministic matched pair without
    changing the existing adapter/artifact protocol.
    """

    selectors = tuple(TASKS if task_selectors is None else task_selectors)
    if not selectors:
        raise ValueError("long-horizon plan requires at least one task selector")
    if any(not isinstance(task, str) or not task for task in selectors):
        raise ValueError("long-horizon task selectors must be non-empty strings")
    bfcl_source = next(
        item for item in source_lock["sources"] if item.get("suite") == "bfcl_v4_multi_turn"
    )
    registered_tasks = bfcl_source["registered_tasks"]
    missing = [task for task in selectors if task not in registered_tasks]
    if missing:
        raise ValueError(f"source lock is missing task selectors: {missing}")
    plan = {
        "campaign_schema_version": prereg["schema_version"],
        "trajectory_id": trajectory_id
        or f"bfcl_v4_multi_turn_long_horizon.forced_cache_burst.{policy}",
        "suite": "bfcl_v4_multi_turn_long_horizon",
        "task_selector": selectors[0],
        "task_selectors": list(selectors),
        "task_category": "multi_turn_long_horizon",
        "official_scorer": prereg["official"]["scorer"],
        "revision": prereg["official"]["revision"],
        "release": prereg["official"]["release"],
        "condition": "forced_cache_burst",
        "policy": policy,
        "repeat": 0,
        "seed": prereg["seeds"][0] if seed is None else seed,
        "expected_turn_count": prereg["expected_turn_count"],
        "expected_boundary_count": prereg["expected_boundary_count"],
        "task_locks": {task: registered_tasks[task] for task in selectors},
    }
    return plan


def shared_identity(
    prereg: dict[str, Any],
    plan: dict[str, Any],
    *,
    registration_path: Path | None = None,
) -> dict[str, Any]:
    """Capture the immutable inputs that must match across the paired arms."""

    shared_plan = {
        key: value
        for key, value in plan.items()
        if key not in {"policy", "trajectory_id"}
    }
    configuration = {
        "model": prereg["model"],
        "condition": plan["condition"],
        "suite": plan["suite"],
        "task_selectors": plan["task_selectors"],
        "expected_turn_count": plan["expected_turn_count"],
        "expected_boundary_count": plan["expected_boundary_count"],
        "idle_mechanism": prereg["idle_mechanism"],
        "prices_nano_usd_per_token": prereg["prices_nano_usd_per_token"],
        "plan": shared_plan,
    }
    encoded = json.dumps(configuration, sort_keys=True, separators=(",", ":")).encode()
    registration = PREREG if registration_path is None else Path(registration_path)
    return {
        "binary_path": str(BIN.resolve()),
        "binary_sha256": _sha256(BIN),
        "binary_fresh": campaign.binary_freshness(REPO, BIN).get("fresh") is True,
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "preregistration_sha256": _sha256(registration),
        "configuration_sha256": hashlib.sha256(encoded).hexdigest(),
    }


def dry_run() -> dict[str, Any]:
    prereg, source_lock = load_registration()
    freshness = campaign.binary_freshness(REPO, BIN)
    processes = campaign.process_snapshot()
    plans = [build_plan(prereg, policy, source_lock) for policy in prereg["policies"]]
    return {
        "status": "registered_dry_run",
        "preregistration_sha256": _sha256(PREREG),
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "source_revision": next(
            item["commit"]
            for item in source_lock["sources"]
            if item.get("suite") == "bfcl_v4_multi_turn"
        ),
        "plans": plans,
        "binary_freshness": freshness,
        "matching_processes": campaign.exact_campaign_processes(processes),
        "process_snapshot_available": campaign.process_snapshot_available(processes),
        "runnable": bool(
            freshness.get("fresh")
            and campaign.process_snapshot_available(processes)
            and not campaign.exact_campaign_processes(processes)
        ),
        "blocker": None
        if freshness.get("fresh")
        else freshness.get("blocker", "binary freshness is not established"),
    }


def heartbeat_proof(artifacts: Path, expected_turns: int) -> dict[str, Any]:
    """Validate the flushed liveness stream without retaining model content."""

    path = artifacts / "progress.ndjson"
    try:
        events = [
            json.loads(line)
            for line in path.read_text().splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        return {
            "path": str(path),
            "complete": False,
            "error": f"{type(error).__name__}: {error}",
        }
    starts = [
        event for event in events if event.get("event") == "official_turn_started"
    ]
    completes = [
        event for event in events if event.get("event") == "official_turn_completed"
    ]
    provider_started = [
        event for event in events if event.get("event") == "provider_call_started"
    ]
    provider_finished = [
        event for event in events if event.get("event") == "provider_call_finished"
    ]
    started_turns = [event.get("global_turn") for event in starts]
    completed_turns = [event.get("global_turn") for event in completes]
    expected = list(range(expected_turns))
    complete = (
        started_turns == expected
        and completed_turns == expected
        and len(provider_started) == len(provider_finished)
        and len(provider_started) > 0
    )
    return {
        "path": str(path),
        "complete": complete,
        "event_count": len(events),
        "official_turn_started_count": len(starts),
        "official_turn_completed_count": len(completes),
        "provider_call_started_count": len(provider_started),
        "provider_call_finished_count": len(provider_finished),
        "provider_call_outstanding_count": sum(
            event.get("event") == "provider_call_outstanding" for event in events
        ),
        "global_turns": started_turns,
    }


def _is_success_status(value: Any) -> bool:
    """Return true only for an explicitly parseable 2xx upstream status.

    Relay ledgers deliberately leave the status unset when a request never
    reached the upstream.  Treating ``None`` (or an arbitrary string) as a
    successful status would turn an incomplete compaction into proof.
    """

    if value is None or isinstance(value, bool):
        return False
    try:
        status = int(value)
    except (TypeError, ValueError):
        return False
    return 200 <= status < 300


def _metric_int(event: dict[str, Any], *names: str) -> int | None:
    """Read a non-negative metric counter from either ledger schema."""

    for name in names:
        value = event.get(name)
        if value is None or isinstance(value, bool):
            continue
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            continue
        if parsed >= 0:
            return parsed
    return None


def compaction_proof(metrics: dict[str, Any], relay: dict[str, Any]) -> dict[str, Any]:
    """Derive provider-observed compaction proof from persisted ledgers only."""

    events = metrics.get("events", [])
    if not isinstance(events, list):
        events = []
    compactions = [
        event
        for event in events
        if isinstance(event, dict)
        and event.get("event_kind") == "checkpoint"
        and event.get("outcome") == "success"
    ]
    rewrites = []
    for event in events:
        if not isinstance(event, dict) or event.get("event_kind") != "request":
            continue
        forwarded = _metric_int(
            event, "forwarded_tokens", "estimated_forwarded_input_tokens"
        )
        uncompacted = _metric_int(
            event, "uncompacted_tokens", "estimated_uncompacted_input_tokens"
        )
        if forwarded is not None and uncompacted is not None:
            if forwarded > 0 and forwarded < uncompacted:
                rewrites.append(event)
    ledger_events = relay.get("ledger", {}).get("events", [])
    if not isinstance(ledger_events, list):
        ledger_events = []
    standalone_paths = [
        event.get("upstream_path")
        for event in ledger_events
        if isinstance(event, dict)
        and event.get("classification") == "background_checkpoint"
    ]
    provider_observed = bool(compactions) and any(
        isinstance(event, dict)
        and event.get("classification") == "background_checkpoint"
        and event.get("upstream_path") == "/responses/compact"
        and _is_success_status(event.get("upstream_status"))
        for event in ledger_events
    )
    return {
        "successful_checkpoint_count": len(compactions),
        "strictly_smaller_rewrite_count": len(rewrites),
        "standalone_checkpoint_paths": standalone_paths,
        "provider_observed_standalone_compaction": provider_observed,
        "later_rewrite_shrank": bool(rewrites),
    }


def proof_gates(record: dict[str, Any], plan: dict[str, Any]) -> dict[str, bool]:
    """Evaluate the registered gates from an already assembled arm record."""

    metrics = record.get("provider_metrics", {})
    adapter_result = record.get("adapter_result", {})
    task_scores = record.get("task_scores")
    compaction = record.get("compaction_proof", {})
    return {
        "official_tasks": isinstance(task_scores, list)
        and len(task_scores) == len(plan.get("task_selectors", TASKS))
        and all(
            isinstance(item, dict) and isinstance(item.get("official_success"), bool)
            for item in task_scores
        ),
        "source": record.get("source_proof", {}).get("matches") is True,
        "metrics": metrics.get("complete_for_accounting") is True,
        "traffic_counted": metrics.get("foreground_event_count", 0)
        == adapter_result.get("provider_turn_count", -1),
        "cleanup": record.get("cleanup", {}).get("complete") is True,
        "process_isolation": record.get("process_isolation", {}).get("complete") is True,
        "relay": record.get("relay_proof", {}).get("safe_for_outcomes") is True,
        "heartbeat": record.get("heartbeat_proof", {}).get("complete") is True,
        "no_early_exit": adapter_result.get("registered_turn_count")
        == plan.get("expected_turn_count", 20),
        "compaction": plan["policy"] == "none"
        or (
            compaction.get("provider_observed_standalone_compaction") is True
            and compaction.get("later_rewrite_shrank") is True
        ),
    }


def _set_arm_status(record: dict[str, Any]) -> None:
    if all(record.get("proof_gates", {}).values()):
        record["status"] = "completed_official"
    elif isinstance(record.get("official_success"), bool):
        record["status"] = "incomplete_proof_gate"


def _read_artifact_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"unable to read artifact {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"artifact {path} must contain a JSON object")
    return value


def execute_arm(
    plan: dict[str, Any],
    *,
    output: Path,
    prereg: dict[str, Any],
    process_baseline: list[str],
    registration_path: Path | None = None,
) -> dict[str, Any]:
    root = output / "isolated" / plan["policy"]
    artifacts = output / "raw" / plan["policy"]
    runtime = root / "official-runtime"
    record: dict[str, Any] = {**plan, "status": "incomplete_infrastructure"}
    record["identity"] = shared_identity(
        prereg, plan, registration_path=registration_path
    )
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
        record["source_proof"] = campaign.source_proof(plan, artifacts, result)
        record["heartbeat_proof"] = heartbeat_proof(
            artifacts, int(plan["expected_turn_count"])
        )
        record["status"] = "pending_proof_gates"
    except Exception as error:  # noqa: BLE001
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
        if "heartbeat_proof" not in record:
            record["heartbeat_proof"] = heartbeat_proof(
                artifacts, int(plan["expected_turn_count"])
            )
        record["compaction_proof"] = compaction_proof(metrics, record["relay_proof"])
        record["proof_gates"] = proof_gates(record, plan)
        _set_arm_status(record)
    return record


def build_aggregate(
    prereg: dict[str, Any],
    run_id: str,
    records: list[dict[str, Any]],
    *,
    finalization: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if len(records) != 2:
        raise ValueError("long-horizon aggregate requires exactly two policy records")
    baseline_record, adaptive_record = records
    identity_equal = (
        baseline_record.get("identity") == adaptive_record.get("identity")
        and baseline_record.get("identity", {}).get("binary_fresh") is True
    )
    baseline_scores = baseline_record.get("task_scores")
    adaptive_scores = adaptive_record.get("task_scores")
    def score_vector(scores: Any) -> list[dict[str, Any]] | None:
        if not isinstance(scores, list) or len(scores) != len(TASKS):
            return None
        vector: list[dict[str, Any]] = []
        for item in scores:
            if not isinstance(item, dict) or not isinstance(
                item.get("official_success"), bool
            ):
                return None
            # Keep the exact official scalar and task identity when available;
            # V2 artifacts only guaranteed the boolean, so retain that shape
            # as a backward-compatible fallback.
            vector.append(
                {
                    "task_selector": item.get("task_selector"),
                    "official_score": item.get(
                        "official_score", item.get("official_success")
                    ),
                    "official_success": item["official_success"],
                }
            )
        return vector

    baseline_vector = score_vector(baseline_scores)
    adaptive_vector = score_vector(adaptive_scores)
    scores_equal = bool(
        baseline_vector is not None
        and adaptive_vector is not None
        and baseline_vector == adaptive_vector
    )
    adaptive_metrics = adaptive_record.get("provider_metrics", {})
    baseline_metrics = baseline_record.get("provider_metrics", {})
    economics = {
        "adaptive_cost_lower": adaptive_metrics.get("charged_cost_nano_usd", 0)
        < baseline_metrics.get("charged_cost_nano_usd", 0),
        "adaptive_raw_tokens_lower": adaptive_metrics.get(
            "raw_total_input_plus_output_tokens", 0
        )
        < baseline_metrics.get("raw_total_input_plus_output_tokens", 0),
    }
    proof_complete = all(
        record.get("status") == "completed_official"
        and all(record.get("proof_gates", {}).values())
        for record in records
    )
    aggregate = {
        "schema_version": prereg["schema_version"],
        "run_id": run_id,
        "records": records,
        "quality_scores_equal": scores_equal,
        "quality_score_vector": {
            "none": baseline_vector,
            "adaptive": adaptive_vector,
        },
        "identity_gate": identity_equal,
        "proof_gates_complete": proof_complete,
        "economics": economics,
        "decision": "supported"
        if scores_equal and identity_equal and all(economics.values()) and proof_complete
        else "rejected_or_inconclusive",
    }
    if finalization is not None:
        aggregate["finalization"] = finalization
    return aggregate


def rebuild_arm_from_artifacts(
    plan: dict[str, Any],
    *,
    output: Path,
    prereg: dict[str, Any],
    registration_path: Path | None = None,
) -> dict[str, Any]:
    """Reconstruct one arm without starting a daemon, relay, or provider call."""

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
    record["identity"] = shared_identity(
        prereg, plan, registration_path=registration_path
    )
    record["adapter_result"] = result
    execution_path = artifacts / "driver-execution.json"
    record["adapter_execution"] = (
        _read_artifact_json(execution_path)
        if execution_path.is_file()
        else {"reconstructed": True, "artifact": None}
    )
    record["official_success"] = result.get("official_success")
    record["task_scores"] = result.get("task_scores")
    record["source_proof"] = campaign.source_proof(plan, artifacts, result)
    record["expected_provider_sessions"] = campaign.expected_provider_sessions(
        plan["suite"], artifacts, result
    )
    record["provider_metrics"] = metrics
    record["heartbeat_proof"] = heartbeat_proof(
        artifacts, int(plan["expected_turn_count"])
    )
    record["relay_proof"] = campaign.relay_proof(
        root / "relay-ledger.json",
        record["expected_provider_sessions"],
        metrics,
    )
    record["compaction_proof"] = compaction_proof(metrics, record["relay_proof"])
    # The interrupted process did not persist cleanup/process snapshots in the
    # result directory.  Keep these gates false rather than inferring them from
    # a post-hoc process listing.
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
    _set_arm_status(record)
    return record


def finalize(run_id: str) -> dict[str, Any]:
    """Seal an aggregate from a completed run's local artifacts only."""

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
    aggregate = build_aggregate(
        prereg,
        run_id,
        records,
        finalization={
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
        },
    )
    campaign.dump(aggregate_path, aggregate)
    return aggregate


def execute(run_id: str) -> dict[str, Any]:
    prereg, source_lock = load_registration()
    output = ROOT / "results" / run_id
    if output.exists():
        raise ValueError(f"refusing to overwrite {output}")
    freshness = campaign.binary_freshness(REPO, BIN)
    if not freshness.get("fresh"):
        raise RuntimeError(f"binary freshness preflight failed: {freshness.get('blocker')}")
    baseline = campaign.process_snapshot()
    if campaign.exact_campaign_processes(baseline):
        raise RuntimeError("matching campaign process already exists")
    output.mkdir(parents=True)
    records = []
    for policy in prereg["policies"]:
        records.append(
            execute_arm(
                build_plan(prereg, policy, source_lock),
                output=output,
                prereg=prereg,
                process_baseline=baseline,
            )
        )
    aggregate = build_aggregate(prereg, run_id, records)
    campaign.dump(output / "aggregate.json", aggregate)
    return aggregate


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--finalize", action="store_true")
    parser.add_argument("--run-id", default=f"long-horizon-{int(time.time())}")
    args = parser.parse_args()
    if args.execute and args.finalize:
        parser.error("--execute and --finalize are mutually exclusive")
    if args.finalize:
        print(json.dumps(finalize(args.run_id), indent=2, sort_keys=True))
        return 0
    if not args.execute:
        print(json.dumps(dry_run(), indent=2, sort_keys=True))
        return 0
    print(json.dumps(execute(args.run_id), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
