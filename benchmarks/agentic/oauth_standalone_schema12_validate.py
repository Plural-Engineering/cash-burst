#!/usr/bin/env python3
"""Fail-closed validator for the schema-12 OAuth natural-expiry probe."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run as campaign

PLAN_PATH = HERE / "preregistration.oauth.schema12.json"
SOURCE_LOCK_PATH = HERE / "official_sources.lock.json"
SCHEMA = 12
SUITE = "bfcl_v4_multi_turn_long_horizon"
CONDITION = "natural_expiry_probe"
POLICIES = ("none", "adaptive")
ESTIMATE_SEMANTICS = (
    "subscription_route_normalized_api_price_equivalent_estimate_not_provider_charged_dollars"
)


def _load(path: Path) -> Any:
    return json.loads(path.read_text())


def _error(errors: list[str], trajectory: str, message: str) -> None:
    errors.append(f"{trajectory}: {message}")


def _counter(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed >= 0 else 0


def _is_local_reject(event: Any) -> bool:
    if not isinstance(event, dict):
        return False
    if event.get("event_kind") != "checkpoint" or event.get("outcome") != "economic_reject":
        return False
    return all(event.get(field) == 0 for field in (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "checkpoint_cost_micro_usd",
    )) and "usage_unavailable" in str(event.get("counting_method", ""))


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _same(actual: Any, expected: Any) -> bool:
    if actual is None or expected is None:
        return actual is None and expected is None
    try:
        return abs(float(actual) - float(expected)) <= 1e-12
    except (TypeError, ValueError):
        return False


def _ceil_micro_usd(nano_usd: int) -> int:
    if nano_usd < 0:
        raise ValueError("provider cost must be non-negative")
    return (nano_usd + 999) // 1000


def expected_trajectory_ids(plan: dict[str, Any], mode: str) -> set[str]:
    """Return the exact registered membership for a smoke pair or extension."""
    repeats = [0] if mode == "smoke" else [0, 1, 2] if mode == "extension" else []
    suite = plan["suites"][0]["name"]
    return {
        f"{suite}.r{repeat}.natural_expiry_probe.{policy}"
        for repeat in repeats
        for policy in POLICIES
    }


def _validate_metrics(
    record: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    trajectory = str(record.get("trajectory_id"))
    metrics = record.get("provider_metrics", {})
    if metrics.get("available") is not True or metrics.get("complete_for_accounting") is not True:
        _error(errors, trajectory, "provider accounting is unavailable or incomplete")
        return [], []
    events = metrics.get("events")
    if not isinstance(events, list) or not events:
        _error(errors, trajectory, "provider event ledger is empty")
        return [], []
    if metrics.get("pricing_table_nano_usd_per_token") != plan["prices_nano_usd_per_token"]:
        _error(errors, trajectory, "provider pricing table drifted")
    if metrics.get("estimate_semantics") != ESTIMATE_SEMANTICS:
        _error(errors, trajectory, "subscription estimate semantics are not explicit")
    strict_schema14 = SCHEMA >= 14
    provider_events: list[dict[str, Any]] = []
    local_rejects: list[dict[str, Any]] = []
    sums = {
        "raw": 0,
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "ordinary": 0,
        "cost": 0,
        "checkpoint": 0,
        "background": 0,
    }
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            _error(errors, trajectory, f"event {index} is not an object")
            continue
        if _is_local_reject(event):
            local_rejects.append(event)
            continue
        required = {
            "provider",
            "model",
            "event_kind",
            "outcome",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "provider_reported",
            "derived_accounting",
            "ordinary_uncached_input_tokens",
            "cache_hit_ratio",
            "cache_to_non_cache_ratio",
            "normalized_api_price_equivalent_estimate_input_nano_usd",
            "normalized_api_price_equivalent_estimate_output_nano_usd",
            "normalized_api_price_equivalent_estimate_total_nano_usd",
            "checkpoint_cost_nano_usd",
            "background_cost_nano_usd",
        }
        if strict_schema14:
            required.add("checkpoint_ledger_reconciliation")
        if not required <= event.keys():
            _error(errors, trajectory, f"event {index} lacks accounting provenance")
            continue
        if event.get("provider") != "OpenAiResponses" or event.get("model") != "gpt-5.6-terra":
            _error(errors, trajectory, f"event {index} provider/model drifted")
        if event.get("event_kind") not in {"request", "checkpoint"} or not (
            event.get("event_kind") == "checkpoint"
            and event.get("outcome") == "success"
            or event.get("event_kind") == "request"
            and event.get("outcome") in {"success", "cache_hit", "verified_cache_burst"}
        ):
            _error(errors, trajectory, f"event {index} is not a successful provider event")
        try:
            input_tokens = int(event["input_tokens"])
            output_tokens = int(event["output_tokens"])
            cache_read = int(event["cache_read_tokens"])
            cache_write = int(event["cache_write_tokens"])
            ordinary = campaign._event_uncached_input_tokens(event, plan["prices_nano_usd_per_token"])
            input_cost = campaign.event_input_cost_nano_usd(event, plan["prices_nano_usd_per_token"])
            provider_cost = campaign.event_cost_nano_usd(event, plan["prices_nano_usd_per_token"])
            checkpoint_cost = int(event["checkpoint_cost_nano_usd"])
            background_cost = int(event["background_cost_nano_usd"])
            if min(input_tokens, output_tokens, cache_read, cache_write, checkpoint_cost, background_cost) < 0:
                raise ValueError("negative accounting counter")
            expected_provider_reported = {
                "raw_input_tokens": input_tokens,
                "raw_output_tokens": output_tokens,
                "cached_input_tokens": cache_read,
                "cached_tokens": cache_read,
                "cache_write_tokens": cache_write,
            }
            if strict_schema14:
                prices = campaign._event_price(
                    event, plan["prices_nano_usd_per_token"]
                )
                expected_provider_reported.update(
                    {
                        "pricing_profile_version": str(
                            event.get("pricing_profile_version", "")
                        ),
                        "pricing_source_version": prices.get("source_version"),
                        "pricing_source_url": prices.get("source_url"),
                        "cache_write_source_url": prices.get(
                            "cache_write_source_url"
                        ),
                    }
                )
                counting_method = str(event.get("counting_method", ""))
                if (
                    not event.get("provider_reported")
                    or expected_provider_reported["pricing_profile_version"]
                    in {"", "unknown", "legacy"}
                    or "provider_reported" not in counting_method
                    or "usage_unavailable" in counting_method
                    or "pricing_unavailable" in counting_method
                    or "local_estimate" in counting_method
                    or "conservative_local" in counting_method
                ):
                    raise ValueError(
                        "provider-reported usage/pricing provenance is unavailable"
                    )
            if event["provider_reported"] != expected_provider_reported:
                raise ValueError("provider-reported bins/provenance drift")
            if int(event["ordinary_uncached_input_tokens"]) != ordinary:
                raise ValueError("ordinary uncached input drift")
            if not _same(event["cache_hit_ratio"], _ratio(cache_read, input_tokens)):
                raise ValueError("cache-hit ratio drift")
            if not _same(event["cache_to_non_cache_ratio"], _ratio(cache_read, ordinary)):
                raise ValueError("cache-to-non-cache ratio drift")
            expected_output = output_tokens * int(campaign._event_price(event, plan["prices_nano_usd_per_token"])["output"])
            if event["normalized_api_price_equivalent_estimate_input_nano_usd"] != input_cost:
                raise ValueError("normalized input estimate drift")
            if event["normalized_api_price_equivalent_estimate_output_nano_usd"] != expected_output:
                raise ValueError("normalized output estimate drift")
            expected_total = provider_cost
            if not strict_schema14:
                # Schema 12/13 records predate the canonical component split;
                # accept their additive legacy total while accepting corrected
                # provider totals emitted by the shared campaign code.
                legacy_total = provider_cost + checkpoint_cost
                if event["normalized_api_price_equivalent_estimate_total_nano_usd"] not in {
                    expected_total,
                    legacy_total,
                }:
                    raise ValueError("normalized total estimate drift")
            elif event["normalized_api_price_equivalent_estimate_total_nano_usd"] != expected_total:
                raise ValueError("normalized total estimate drift")
            if strict_schema14:
                expected_checkpoint_micro = (
                    _ceil_micro_usd(provider_cost)
                    if event.get("event_kind") == "checkpoint"
                    else 0
                )
                reconciliation = event["checkpoint_ledger_reconciliation"]
                if not isinstance(reconciliation, dict):
                    raise ValueError("checkpoint ledger reconciliation is missing")
                if reconciliation.get("applicable") != (
                    event.get("event_kind") == "checkpoint"
                ):
                    raise ValueError("checkpoint ledger applicability drift")
                if reconciliation.get("provider_bins_cost_nano_usd") != provider_cost:
                    raise ValueError("checkpoint provider-bin cost drift")
                if reconciliation.get("expected_checkpoint_cost_micro_usd") != expected_checkpoint_micro:
                    raise ValueError("checkpoint ledger expected rounding drift")
                if reconciliation.get("checkpoint_cost_micro_usd") != checkpoint_cost // 1000:
                    raise ValueError("checkpoint ledger micro component drift")
                if reconciliation.get("checkpoint_cost_nano_usd") != checkpoint_cost:
                    raise ValueError("checkpoint ledger nano component drift")
                if reconciliation.get("rounding") != "ceil_exact_provider_bins_nano_usd_to_micro_usd":
                    raise ValueError("checkpoint ledger rounding provenance drift")
                if checkpoint_cost != expected_checkpoint_micro * 1000:
                    raise ValueError("checkpoint ledger does not reconcile to provider bins")
            derived = event["derived_accounting"]
            if not isinstance(derived, dict) or derived.get("ordinary_uncached_input_tokens") != ordinary:
                raise ValueError("derived accounting provenance drift")
            sums["raw"] += input_tokens + output_tokens
            sums["input"] += input_tokens
            sums["output"] += output_tokens
            sums["cache_read"] += cache_read
            sums["cache_write"] += cache_write
            sums["ordinary"] += ordinary
            sums["cost"] += provider_cost
            sums["checkpoint"] += checkpoint_cost
            sums["background"] += background_cost
            provider_events.append(event)
        except (TypeError, ValueError, KeyError) as exc:
            _error(errors, trajectory, f"event {index} accounting invalid: {exc}")
    for key, field in (
        ("raw", "raw_total_input_plus_output_tokens"),
        ("input", "raw_input_tokens"),
        ("output", "raw_output_tokens"),
        ("cache_read", "cached_input_tokens"),
        ("cache_read", "cached_tokens"),
        ("cache_read", "cache_read_tokens"),
        ("cache_write", "cache_write_tokens"),
        ("ordinary", "ordinary_uncached_input_tokens"),
    ):
        if sums[key] != metrics.get(field):
            _error(errors, trajectory, f"aggregate {field} drifted")
    if not _same(metrics.get("cache_hit_ratio"), _ratio(sums["cache_read"], sums["input"])):
        _error(errors, trajectory, "aggregate cache-hit ratio drifted")
    if not _same(metrics.get("cache_to_non_cache_ratio"), _ratio(sums["cache_read"], sums["ordinary"])):
        _error(errors, trajectory, "aggregate cache-to-non-cache ratio drifted")
    if sums["input"] and metrics.get("foreground_event_count") != sum(e.get("event_kind") == "request" for e in events):
        _error(errors, trajectory, "foreground event count drifted")
    expected_input_total = sum(
        int(e["normalized_api_price_equivalent_estimate_input_nano_usd"])
        for e in events
        if isinstance(e, dict)
    )
    expected_output_total = sum(
        int(e["normalized_api_price_equivalent_estimate_output_nano_usd"])
        for e in events
        if isinstance(e, dict)
    )
    if metrics.get("normalized_api_price_equivalent_estimate_input_nano_usd") != expected_input_total:
        _error(errors, trajectory, "aggregate normalized input estimate drifted")
    if metrics.get("normalized_api_price_equivalent_estimate_output_nano_usd") != expected_output_total:
        _error(errors, trajectory, "aggregate normalized output estimate drifted")
    if metrics.get("checkpoint_cost_nano_usd") != sums["checkpoint"]:
        _error(errors, trajectory, "aggregate checkpoint cost drifted")
    if metrics.get("background_cost_nano_usd") != sums["background"]:
        _error(errors, trajectory, "aggregate background cost drifted")
    expected_aggregate_total = sums["cost"]
    if not strict_schema14 and metrics.get(
        "normalized_api_price_equivalent_estimate_total_nano_usd"
    ) == sums["cost"] + sums["checkpoint"]:
        expected_aggregate_total = sums["cost"] + sums["checkpoint"]
    if metrics.get("normalized_api_price_equivalent_estimate_total_nano_usd") != expected_aggregate_total:
        _error(errors, trajectory, "aggregate normalized total estimate drifted")
    return provider_events, local_rejects


def _validate_record(
    record: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    trajectory = str(record.get("trajectory_id"))
    expected_turns = int(plan.get("expected_turn_count", 20))
    expected_boundaries = int(plan.get("expected_boundary_count", 19))
    for field, expected in {
        "campaign_schema_version": SCHEMA,
        "suite": SUITE,
        "condition": CONDITION,
        "expected_turn_count": expected_turns,
        "expected_boundary_count": expected_boundaries,
        "revision": plan["revision"],
    }.items():
        if record.get(field) != expected:
            _error(errors, trajectory, f"registered {field} drifted")
    if record.get("status") != "completed_official":
        _error(errors, trajectory, "trajectory did not complete fail-closed gates")
    if record.get("official_success") is not True:
        _error(errors, trajectory, "aggregate BFCL success is not true")
    if record.get("source_proof", {}).get("matches") is not True:
        _error(errors, trajectory, "official source proof is missing")
    if record.get("cleanup", {}).get("complete") is not True or record.get("process_isolation", {}).get("complete") is not True:
        _error(errors, trajectory, "cleanup/process isolation proof is incomplete")
    if record.get("residual_processes"):
        _error(errors, trajectory, "benchmark process remained after cleanup")
    result = record.get("adapter_result", {})
    if result.get("all_model_traffic_route") != "cash_burst" or result.get("persistent_thread") is not True:
        _error(errors, trajectory, "traffic did not use one persistent Cash Burst session")
    if result.get("registered_turn_count") != expected_turns or result.get("registered_boundary_count") != expected_boundaries or result.get("boundary_signal_count") != expected_boundaries:
        _error(errors, trajectory, "BFCL driver did not complete the registered horizon")
    registered_waits = plan.get("idle_mechanism", {}).get("boundary_wait_seconds")
    if result.get("registered_boundary_wait_seconds") != [float(wait) for wait in registered_waits]:
        _error(errors, trajectory, "BFCL driver did not report the registered boundary waits")
    scores = result.get("task_scores")
    if not isinstance(scores, list) or [item.get("task_selector") for item in scores] != plan["task_selectors"]:
        _error(errors, trajectory, "task score vector is missing or reordered")
    elif not all(item.get("official_success") is True for item in scores):
        _error(errors, trajectory, "one official BFCL task did not score true")
    provider_events, local_rejects = _validate_metrics(record, plan, errors)
    if sum(event.get("event_kind") == "request" for event in provider_events) < expected_turns:
        _error(errors, trajectory, f"provider foreground request count is below {expected_turns} turns")
    checkpoints = [event for event in provider_events if event.get("event_kind") == "checkpoint"]
    if record.get("policy") == "none" and checkpoints:
        _error(errors, trajectory, "none sent a standalone checkpoint")
    if record.get("policy") == "adaptive" and len(checkpoints) != 1:
        _error(errors, trajectory, "adaptive did not expose exactly one standalone checkpoint")
    if any(event.get("outcome") == "native_compaction_observed" for event in provider_events):
        _error(errors, trajectory, "native context_management outcome is forbidden in schema 12")
    proof = record.get("relay_proof")
    if not isinstance(proof, dict) or proof.get("safe_for_outcomes") is not True:
        _error(errors, trajectory, "relay proof is not safe for outcomes")
        return provider_events, local_rejects, None
    if proof.get("stable_prompt_proof") is not True:
        _error(errors, trajectory, "stable prompt/key lineage proof is incomplete")
    ledger = proof.get("ledger")
    if not isinstance(ledger, dict):
        _error(errors, trajectory, "relay ledger is missing")
        return provider_events, local_rejects, None
    if ledger.get("marker_phase_mode") != "stable" or ledger.get(
        "boundary_signals"
    ) != [{"sequence": i} for i in range(1, expected_boundaries + 1)]:
        _error(errors, trajectory, "stable authenticated boundary control drifted")
    if any(
        ledger.get(field) is not False
        for field in ("retained_request_bodies", "retained_response_bodies", "retained_headers")
    ):
        _error(errors, trajectory, "relay privacy invariant is missing")
    relay_events = ledger.get("events")
    if not isinstance(relay_events, list):
        _error(errors, trajectory, "relay event ledger is missing")
        return provider_events, local_rejects, ledger
    accounted = [
        event
        for event in record.get("provider_metrics", {}).get("events", [])
        if not _is_local_reject(event)
    ]
    if len(relay_events) != len(accounted):
        _error(errors, trajectory, "relay/provider event alignment is incomplete")
    phases: set[str] = set()
    phase_digests: set[str] = set()
    phase_lengths: set[tuple[int, int]] = set()
    keys: set[str] = set()
    resumes: dict[int, tuple[int, dict[str, Any], dict[str, Any]]] = {}
    checkpoint_indexes: list[int] = []
    for index, (relay_event, provider_event) in enumerate(zip(relay_events, accounted)):
        classification = str(relay_event.get("classification", ""))
        expected_path = (
            "/responses/compact"
            if provider_event.get("event_kind") == "checkpoint"
            else "/responses"
        )
        if (
            relay_event.get("upstream_path") != expected_path
            or relay_event.get("complete") is not True
            or int(relay_event.get("upstream_status", 0)) not in range(200, 300)
        ):
            _error(errors, trajectory, f"relay event {index} path/status drifted")
        if expected_path == "/responses/compact":
            checkpoint_indexes.append(index)
        phase = relay_event.get("control_marker_phase")
        digest = relay_event.get("control_marker_digest")
        key = relay_event.get("prompt_cache_key_digest")
        if not isinstance(phase, str) or not isinstance(digest, str) or not isinstance(key, str):
            _error(errors, trajectory, f"relay event {index} lacks phase/key proof")
            continue
        phases.add(phase)
        phase_digests.add(digest)
        keys.add(key)
        try:
            phase_lengths.add(
                (
                    int(relay_event.get("control_marker_byte_length", -1)),
                    int(relay_event.get("control_marker_token_length", -1)),
                )
            )
        except (TypeError, ValueError):
            _error(errors, trajectory, f"relay event {index} marker lengths are invalid")
        if relay_event.get("control_marker_changed") is True:
            _error(errors, trajectory, f"relay event {index} rotated the stable marker")
        if relay_event.get("prompt_content_preserved") is not True or relay_event.get(
            "prompt_cache_key_rotated"
        ) is True:
            _error(errors, trajectory, f"relay event {index} changed prompt/key semantics")
        cache = relay_event.get("cache_control_proof", {})
        if (
            cache.get("prompt_cache_options_mode") is not None
            or cache.get("prompt_cache_options_ttl") is not None
            or cache.get("prompt_cache_breakpoint_count") != 0
        ):
            _error(errors, trajectory, f"relay event {index} sent OAuth-unsupported controls")
        if cache.get("control_marker_present") is not True or cache.get(
            "suffix_marker_present"
        ) is not False:
            _error(errors, trajectory, f"relay event {index} lacks inert prefix proof")
        if classification == "foreground_resume_after_idle":
            sequence = relay_event.get("boundary_sequence")
            if not isinstance(sequence, int) or sequence not in range(1, expected_boundaries + 1):
                _error(errors, trajectory, f"relay event {index} has invalid boundary sequence")
            else:
                resumes[sequence] = (index, relay_event, provider_event)
    if len(keys) != 1:
        _error(errors, trajectory, "prompt cache key was not stable")
    if len(keys) != 1 or len(phases) != 1 or len(phase_digests) != 1 or len(phase_lengths) != 1:
        _error(errors, trajectory, "marker/key lineage was not stable")
    if any(event.get("control_marker_changed") is True for event in relay_events):
        _error(errors, trajectory, "stable probe contains a marker rotation")
    if len(checkpoint_indexes) > 1:
        _error(errors, trajectory, "more than one standalone checkpoint was observed")

    waits = plan.get("idle_mechanism", {}).get("boundary_wait_seconds", [])
    observed_waits = record.get("adapter_result", {}).get("observed_idle_seconds", [])
    if not isinstance(observed_waits, list) or len(observed_waits) != expected_turns:
        _error(errors, trajectory, "driver idle observations are incomplete")
    else:
        for sequence, expected_wait in enumerate(waits, start=1):
            try:
                observed = float(observed_waits[sequence])
            except (IndexError, TypeError, ValueError):
                _error(errors, trajectory, f"boundary {sequence} idle observation is invalid")
                continue
            if observed + 0.25 < float(expected_wait):
                _error(errors, trajectory, f"boundary {sequence} did not meet registered wait")
    required_reuses = plan.get("natural_expiry_protocol", {}).get(
        "required_post_idle_cache_hit_reuses", 2
    )
    for sequence in plan.get("natural_expiry_protocol", {}).get(
        "warm_reuse_boundary_sequences", [1, 2]
    ):
        item = resumes.get(sequence)
        if item is None or int(item[2].get("cache_read_tokens", 0)) <= 0:
            _error(errors, trajectory, f"boundary {sequence} lacks a positive cache-hit reuse")
    if len(
        [
            sequence
            for sequence in plan.get("natural_expiry_protocol", {}).get(
                "warm_reuse_boundary_sequences", [1, 2]
            )
            if sequence in resumes and int(resumes[sequence][2].get("cache_read_tokens", 0)) > 0
        ]
    ) < required_reuses:
        _error(errors, trajectory, "required post-idle cache-hit reuse count was not met")
    expiry_sequence = plan.get("natural_expiry_protocol", {}).get(
        "natural_expiry_boundary_sequence", 3
    )
    expiry = resumes.get(expiry_sequence)
    if expiry is None or int(expiry[2].get("cache_read_tokens", -1)) != 0:
        _error(errors, trajectory, "empirical natural-expiry resume did not report zero cache reads")
    elif not any(
        int(item[2].get("cache_read_tokens", 0)) > 0
        for sequence, item in resumes.items()
        if sequence < expiry_sequence
    ):
        _error(errors, trajectory, "post-expiry zero-read resume lacks a prior positive hit")

    compact_sequence = plan.get("natural_expiry_protocol", {}).get(
        "compaction_boundary_sequence", 4
    )
    compact_item = resumes.get(compact_sequence)
    if record.get("policy") == "adaptive":
        if len(checkpoint_indexes) != 1:
            _error(errors, trajectory, "adaptive did not expose exactly one standalone compaction")
        else:
            checkpoint_index = checkpoint_indexes[0]
            if expiry is None or checkpoint_index <= expiry[0]:
                _error(
                    errors,
                    trajectory,
                    "adaptive checkpoint was issued before the natural-expiry miss",
                )
            next_resume = resumes.get(compact_sequence + 1)
            if next_resume is not None and checkpoint_index >= next_resume[0]:
                _error(
                    errors,
                    trajectory,
                    "adaptive checkpoint was issued after the registered compaction window",
                )
            if compact_item is None:
                _error(errors, trajectory, "adaptive compaction boundary resume is missing")
        if checkpoint_indexes and not any(
            int(event.get("native_compaction_items_in_request", 0)) > 0
            for event in relay_events[checkpoint_indexes[0] + 1 :]
        ):
            _error(errors, trajectory, "standalone compaction item was not round-tripped")
    elif checkpoint_indexes:
        _error(errors, trajectory, "none sent a standalone checkpoint")
    suffix_floor = int(
        plan.get("natural_expiry_protocol", {}).get("minimum_suffix_turns", 4)
    )
    if checkpoint_indexes:
        suffix_foregrounds = sum(
            event.get("classification", "").startswith("foreground_")
            for event in relay_events[checkpoint_indexes[0] + 1 :]
        )
        if suffix_foregrounds < suffix_floor:
            _error(errors, trajectory, "checkpoint suffix is shorter than the registered floor")
    return provider_events, local_rejects, ledger


def _pair(none: dict[str, Any], adaptive: dict[str, Any], plan: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    key = f"r{none.get('repeat')}"
    if none.get("official_success") != adaptive.get("official_success") or none.get("official_score") != adaptive.get("official_score"):
        _error(errors, key, "aggregate official score differs")
    none_scores = none.get("adapter_result", {}).get("task_scores")
    adaptive_scores = adaptive.get("adapter_result", {}).get("task_scores")
    if none_scores != adaptive_scores:
        _error(errors, key, "exact official task score vector differs")
    base_events = [e for e in none.get("provider_metrics", {}).get("events", []) if not _is_local_reject(e)]
    adaptive_events = [e for e in adaptive.get("provider_metrics", {}).get("events", []) if not _is_local_reject(e)]
    checkpoint_index = next((i for i, e in enumerate(adaptive_events) if e.get("event_kind") == "checkpoint"), None)
    if checkpoint_index is not None:
        base_suffix = base_events[checkpoint_index:]
        adaptive_suffix = adaptive_events[checkpoint_index + 1:]
        if adaptive_suffix and base_suffix and int(adaptive_suffix[0].get("input_tokens", 0)) >= int(base_suffix[0].get("input_tokens", 0)):
            _error(errors, key, "first post-compaction foreground input is not strictly smaller")
    base_metrics = none.get("provider_metrics", {})
    adaptive_metrics = adaptive.get("provider_metrics", {})
    base_raw = _counter(base_metrics.get("raw_total_input_plus_output_tokens"))
    adaptive_raw = _counter(adaptive_metrics.get("raw_total_input_plus_output_tokens"))
    base_input = _counter(base_metrics.get("normalized_api_price_equivalent_estimate_input_nano_usd"))
    adaptive_input = _counter(adaptive_metrics.get("normalized_api_price_equivalent_estimate_input_nano_usd"))
    base_total = _counter(base_metrics.get("normalized_api_price_equivalent_estimate_total_nano_usd"))
    adaptive_total = _counter(adaptive_metrics.get("normalized_api_price_equivalent_estimate_total_nano_usd"))
    if adaptive_raw >= base_raw:
        _error(errors, key, "adaptive raw provider tokens are not lower")
    if adaptive_input >= base_input:
        _error(errors, key, "adaptive normalized input estimate is not lower")
    if adaptive_total >= base_total:
        _error(errors, key, "adaptive normalized total estimate after checkpoint overhead is not lower")
    return {
        "repeat": none.get("repeat"),
        "official_score_parity": none_scores == adaptive_scores,
        "raw_tokens_none": base_raw,
        "raw_tokens_adaptive": adaptive_raw,
        "normalized_input_estimate_none": base_input,
        "normalized_input_estimate_adaptive": adaptive_input,
        "normalized_total_estimate_none": base_total,
        "normalized_total_estimate_adaptive": adaptive_total,
        "cache_hit_ratio_none": base_metrics.get("cache_hit_ratio"),
        "cache_hit_ratio_adaptive": adaptive_metrics.get("cache_hit_ratio"),
        "cache_to_non_cache_ratio_none": base_metrics.get("cache_to_non_cache_ratio"),
        "cache_to_non_cache_ratio_adaptive": adaptive_metrics.get("cache_to_non_cache_ratio"),
        "checkpoint_cost_none": base_metrics.get("checkpoint_cost_nano_usd"),
        "checkpoint_cost_adaptive": adaptive_metrics.get("checkpoint_cost_nano_usd"),
        "net_total_estimate_delta": adaptive_total - base_total,
        "net_total_estimate_delta_percent": (adaptive_total - base_total) * 100 / base_total if base_total else None,
    }


def validate_run(root: Path) -> dict[str, Any]:
    errors: list[str] = []
    plan = _load(PLAN_PATH)
    campaign.verify_registration(plan, _load(SOURCE_LOCK_PATH))
    manifest_path = root / "oauth_manifest.json"
    if not manifest_path.is_file():
        return {"valid": False, "schema_version": SCHEMA, "errors": ["OAuth manifest is missing"]}
    manifest = _load(manifest_path)
    if manifest.get("schema_version") != SCHEMA or manifest.get("plan_sha256") != campaign.sha256(PLAN_PATH):
        errors.append("OAuth manifest schema or plan hash drifted")
    records_path = root / "trajectories.jsonl"
    if not records_path.is_file():
        return {"valid": False, "schema_version": SCHEMA, "errors": errors + ["trajectory ledger is missing"]}
    records = [
        json.loads(line)
        for line in records_path.read_text().splitlines()
        if line
    ]
    plan_for_record = {
        **plan["suites"][0],
        "prices_nano_usd_per_token": plan["prices_nano_usd_per_token"],
        "idle_mechanism": plan["idle_mechanism"],
        "natural_expiry_protocol": plan["natural_expiry_protocol"],
    }
    mode = manifest.get("mode")
    repeats = [0] if mode == "smoke" else [0, 1, 2] if mode == "extension" else []
    expected = expected_trajectory_ids(plan, mode)
    if {record.get("trajectory_id") for record in records} != expected or len(records) != len(expected):
        errors.append("trajectory membership does not match the registered smoke/extension")
    by_pair: dict[tuple[int, str], dict[str, Any]] = {}
    for record in records:
        _validate_record(record, plan_for_record, errors)
        by_pair[(int(record.get("repeat", -1)), str(record.get("policy")))] = record
    comparisons = []
    for repeat in repeats:
        none = by_pair.get((repeat, "none"))
        adaptive = by_pair.get((repeat, "adaptive"))
        if none is None or adaptive is None:
            errors.append(f"repeat {repeat}: none/adaptive pair is incomplete")
            continue
        comparisons.append(_pair(none, adaptive, plan_for_record, errors))
    aggregate = {
        "raw_tokens_none": sum(item["raw_tokens_none"] for item in comparisons),
        "raw_tokens_adaptive": sum(item["raw_tokens_adaptive"] for item in comparisons),
        "normalized_total_estimate_none": sum(item["normalized_total_estimate_none"] for item in comparisons),
        "normalized_total_estimate_adaptive": sum(item["normalized_total_estimate_adaptive"] for item in comparisons),
    }
    valid = not errors
    if mode == "smoke" and valid and len(comparisons) == 1:
        decision = "SMOKE_PASS_OAUTH_STANDALONE"
    elif mode == "extension" and valid and len(comparisons) == 3 and aggregate["normalized_total_estimate_adaptive"] < aggregate["normalized_total_estimate_none"] and sum(item["normalized_total_estimate_adaptive"] < item["normalized_total_estimate_none"] for item in comparisons) >= 2:
        decision = "SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT"
    elif mode == "extension" and valid:
        decision = "NOT_SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT"
    else:
        decision = "INCONCLUSIVE"
    return {
        "valid": valid,
        "schema_version": SCHEMA,
        "mode": mode,
        "decision": decision,
        "trajectory_count": len(records),
        "comparisons": comparisons,
        "aggregate": aggregate,
        "economic_meaning": "Raw provider tokens include cache reads. Normalized API-price-equivalent totals are subscription-route estimates, not provider-charged dollars, and include standalone checkpoint overhead.",
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    global PLAN_PATH, SCHEMA, SUITE
    parser = argparse.ArgumentParser()
    parser.add_argument("run_root", type=Path)
    parser.add_argument("--plan", type=Path, default=PLAN_PATH)
    args = parser.parse_args(argv)
    try:
        PLAN_PATH = args.plan.resolve()
        registered = _load(PLAN_PATH)
        SCHEMA = int(registered["schema_version"])
        SUITE = str(registered["suites"][0]["name"])
        result = validate_run(args.run_root.resolve())
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        result = {"valid": False, "schema_version": SCHEMA, "errors": [str(error)]}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("valid") is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
