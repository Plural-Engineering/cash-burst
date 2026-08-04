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
    prereg: dict[str, Any], policy: str, source_lock: dict[str, Any]
) -> dict[str, Any]:
    bfcl_source = next(
        item for item in source_lock["sources"] if item.get("suite") == "bfcl_v4_multi_turn"
    )
    registered_tasks = bfcl_source["registered_tasks"]
    return {
        "campaign_schema_version": prereg["schema_version"],
        "trajectory_id": f"bfcl_v4_multi_turn_long_horizon.forced_cache_burst.{policy}",
        "suite": "bfcl_v4_multi_turn_long_horizon",
        "task_selector": TASKS[0],
        "task_selectors": list(TASKS),
        "task_category": "multi_turn_long_horizon",
        "official_scorer": prereg["official"]["scorer"],
        "revision": prereg["official"]["revision"],
        "release": prereg["official"]["release"],
        "condition": "forced_cache_burst",
        "policy": policy,
        "repeat": 0,
        "seed": prereg["seeds"][0],
        "expected_turn_count": prereg["expected_turn_count"],
        "expected_boundary_count": prereg["expected_boundary_count"],
        "task_locks": {task: registered_tasks[task] for task in TASKS},
    }


def shared_identity(prereg: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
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
    return {
        "binary_path": str(BIN.resolve()),
        "binary_sha256": _sha256(BIN),
        "binary_fresh": campaign.binary_freshness(REPO, BIN).get("fresh") is True,
        "source_lock_sha256": _sha256(SOURCE_LOCK),
        "preregistration_sha256": _sha256(PREREG),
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


def execute_arm(
    plan: dict[str, Any],
    *,
    output: Path,
    prereg: dict[str, Any],
    process_baseline: list[str],
) -> dict[str, Any]:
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
        events = metrics.get("events", [])
        compactions = [
            event for event in events
            if event.get("event_kind") == "checkpoint" and event.get("outcome") == "success"
        ]
        rewrites = [
            event for event in events
            if event.get("event_kind") == "request"
            and int(event.get("forwarded_tokens", 0)) > 0
            and int(event.get("forwarded_tokens", 0)) < int(event.get("uncompacted_tokens", 0))
        ]
        record["compaction_proof"] = {
            "successful_checkpoint_count": len(compactions),
            "strictly_smaller_rewrite_count": len(rewrites),
            "standalone_checkpoint_paths": [
                event.get("upstream_path")
                for event in record["relay_proof"].get("ledger", {}).get("events", [])
                if event.get("classification") == "background_checkpoint"
            ],
            "provider_observed_standalone_compaction": bool(compactions)
            and any(
                event.get("classification") == "background_checkpoint"
                and event.get("upstream_path") == "/responses/compact"
                and 200 <= int(event.get("upstream_status", 0)) < 300
                for event in record["relay_proof"].get("ledger", {}).get("events", [])
            ),
            "later_rewrite_shrank": bool(rewrites),
        }
        record["proof_gates"] = {
            "official_tasks": isinstance(record.get("task_scores"), list)
            and len(record["task_scores"]) == len(TASKS)
            and all(isinstance(item.get("official_success"), bool) for item in record["task_scores"]),
            "source": record.get("source_proof", {}).get("matches") is True,
            "metrics": metrics.get("complete_for_accounting") is True,
            "traffic_counted": metrics.get("foreground_event_count", 0)
            == int(record.get("adapter_result", {}).get("provider_turn_count", -1)),
            "cleanup": record.get("cleanup", {}).get("complete") is True,
            "process_isolation": record.get("process_isolation", {}).get("complete") is True,
            "relay": record.get("relay_proof", {}).get("safe_for_outcomes") is True,
            "heartbeat": record.get("heartbeat_proof", {}).get("complete") is True,
            "no_early_exit": record.get("adapter_result", {}).get("registered_turn_count") == 20,
            "compaction": plan["policy"] == "none"
            or record["compaction_proof"]["provider_observed_standalone_compaction"]
            and record["compaction_proof"]["later_rewrite_shrank"],
        }
        if all(record["proof_gates"].values()):
            record["status"] = "completed_official"
        elif isinstance(record.get("official_success"), bool):
            record["status"] = "incomplete_proof_gate"
    return record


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
    baseline_record, adaptive_record = records
    identity_equal = (
        baseline_record.get("identity") == adaptive_record.get("identity")
        and baseline_record.get("identity", {}).get("binary_fresh") is True
    )
    scores_equal = (
        baseline_record.get("task_scores")
        and adaptive_record.get("task_scores")
        and [item.get("official_success") for item in baseline_record["task_scores"]]
        == [item.get("official_success") for item in adaptive_record["task_scores"]]
    )
    adaptive_metrics = adaptive_record.get("provider_metrics", {})
    baseline_metrics = baseline_record.get("provider_metrics", {})
    economics = {
        "adaptive_cost_lower": adaptive_metrics.get("charged_cost_nano_usd", 0)
        < baseline_metrics.get("charged_cost_nano_usd", 0),
        "adaptive_raw_tokens_lower": adaptive_metrics.get("raw_total_input_plus_output_tokens", 0)
        < baseline_metrics.get("raw_total_input_plus_output_tokens", 0),
    }
    aggregate = {
        "schema_version": prereg["schema_version"],
        "run_id": run_id,
        "records": records,
        "quality_scores_equal": bool(scores_equal),
        "identity_gate": identity_equal,
        "proof_gates_complete": all(
            record.get("status") == "completed_official"
            and all(record.get("proof_gates", {}).values())
            for record in records
        ),
        "economics": economics,
        "decision": "supported"
        if scores_equal
        and identity_equal
        and all(economics.values())
        and all(
            record.get("status") == "completed_official"
            and all(record.get("proof_gates", {}).values())
            for record in records
        )
        else "rejected_or_inconclusive",
    }
    campaign.dump(output / "aggregate.json", aggregate)
    return aggregate


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--run-id", default=f"long-horizon-{int(time.time())}")
    args = parser.parse_args()
    if not args.execute:
        print(json.dumps(dry_run(), indent=2, sort_keys=True))
        return 0
    print(json.dumps(execute(args.run_id), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
