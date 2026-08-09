#!/usr/bin/env python3
"""Fail-closed validator for the schema-9 native-foreground pilot.

The validator intentionally consumes only provider counters, the unchanged
official BFCL scorer result, and privacy-safe relay structure.  It never turns
the local byte/token estimates in Cash Burst metrics into an outcome.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run as campaign

PLAN_PATH = HERE / "preregistration.native.json"
SOURCE_LOCK_PATH = HERE / "official_sources.lock.json"
NATIVE_SCHEMA_VERSION = 9
SUITE = "bfcl_v4_multi_turn_long_context"
CONDITION = "forced_cache_burst"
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


def _is_local_economic_reject(event: Any) -> bool:
    """Allow only zero-cost local admission telemetry, never a provider call."""
    if not isinstance(event, dict):
        return False
    if event.get("event_kind") != "checkpoint" or event.get("outcome") != "economic_reject":
        return False
    if any(
        event.get(field) != 0
        for field in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "ordinary_uncached_input_tokens",
            "checkpoint_cost_nano_usd",
            "background_cost_nano_usd",
            "normalized_api_price_equivalent_estimate_input_nano_usd",
            "normalized_api_price_equivalent_estimate_output_nano_usd",
            "normalized_api_price_equivalent_estimate_total_nano_usd",
        )
    ):
        return False
    counting_method = str(event.get("counting_method", ""))
    return "usage_unavailable" in counting_method and "background_operation" in counting_method


def _expected_ids(repeats: list[int]) -> list[str]:
    return [
        f"{SUITE}.r{repeat}.{CONDITION}.{policy}"
        for repeat in repeats
        for policy in POLICIES
    ]


def verify_plan(plan: dict[str, Any], source_lock: dict[str, Any]) -> None:
    if plan.get("schema_version") != NATIVE_SCHEMA_VERSION:
        raise ValueError("native foreground plan must use schema 9")
    if plan.get("registered_before_outcomes") is not True:
        raise ValueError("native foreground plan was not preregistered")
    if plan.get("policies") != list(POLICIES):
        raise ValueError("native foreground policy pair drifted")
    if plan.get("condition") != CONDITION:
        raise ValueError("native foreground condition drifted")
    route = plan.get("route", {})
    expected_route = {
        "label": "codex_app_server -> cash_burst -> chatgpt_oauth_responses",
        "upstream_origin": "https://chatgpt.com/backend-api/codex",
        "wire_api": "responses",
        "request_path": "/responses",
        "platform_api_generalization": False,
    }
    for key, value in expected_route.items():
        if route.get(key) != value:
            raise ValueError(f"route {key} is not the exact registered ChatGPT OAuth route")
    native = plan.get("native_foreground_gates", {})
    for key in (
        "observed_outcome_required",
        "requested_only_rejected",
        "background_requests_forbidden",
    ):
        if native.get(key) is not True:
            raise ValueError(f"native gate {key} is not fail-closed")
    if native.get("max_successful_native_compactions_per_trajectory") != 1:
        raise ValueError("native compaction cap must be one per trajectory")
    if native.get("forbidden_paths") != ["/responses/compact"]:
        raise ValueError("native background path gate drifted")
    cache = plan.get("cache_controls", {})
    if cache.get("profile") != "chatgpt_oauth_key_only":
        raise ValueError("native cache-control route profile drifted")
    if cache.get("model") != "gpt-5.6-terra":
        raise ValueError("native cache-control model drifted")
    if cache.get("prompt_cache_options") is not None or cache.get("breakpoint") is not None:
        raise ValueError("ChatGPT OAuth cache controls must omit API-only fields")
    if cache.get("route_probe") != {
        "prompt_cache_key": "accepted",
        "prompt_cache_options": "rejected",
        "prompt_cache_breakpoint": "rejected",
    }:
        raise ValueError("ChatGPT OAuth cache-control probe is missing")
    comparison = plan.get("comparison_gates", {})
    for key in (
        "provider_cache_accounting",
        "pre_burst_reuse",
        "post_burst_rewrite",
        "normalized_api_price_equivalent_estimate",
        "cache_ratio_reporting",
        "economic_cost_gate",
    ):
        if not comparison.get(key):
            raise ValueError(f"native comparison gate {key} is missing")
    suite = plan.get("suite", {})
    source = next(
        (
            item
            for item in source_lock.get("sources", [])
            if item.get("suite") == suite.get("source_suite")
        ),
        None,
    )
    if source is None:
        raise ValueError("BFCL source lock entry is missing")
    if (source.get("url"), source.get("commit"), source.get("release")) != (
        suite.get("official_repository"),
        suite.get("revision"),
        suite.get("release"),
    ):
        raise ValueError("BFCL source revision/release drifted")
    task = source.get("registered_tasks", {}).get(suite.get("task_selector"))
    if not isinstance(task, dict):
        raise ValueError("exact BFCL task is absent from source lock")
    checks = {
        "category": suite.get("task_category"),
        "dataset": suite.get("dataset"),
        "ground_truth": suite.get("ground_truth"),
        "task_canonical_sha256": suite.get("task_canonical_sha256"),
        "ground_truth_canonical_sha256": suite.get("ground_truth_canonical_sha256"),
        "function_docs": suite.get("function_docs"),
        "long_context": suite.get("long_context"),
        "turn_count": suite.get("expected_turn_count"),
        "ground_truth_call_count": suite.get("ground_truth_call_count"),
        "expected_boundary_count": suite.get("expected_boundary_count"),
        "official_scorer": suite.get("official_scorer"),
        "executor_semantics": suite.get("executor_semantics"),
    }
    for key, expected in checks.items():
        if task.get(key) != expected:
            raise ValueError(f"BFCL source lock {key} drifted")
    if source.get("wheel", {}).get("sha256") != suite.get("wheel_sha256"):
        raise ValueError("BFCL wheel pin drifted")
    if plan.get("smoke", {}).get("trajectory_count") != 2:
        raise ValueError("smoke must contain exactly one none/adaptive pair")
    if plan.get("extension", {}).get("trajectory_count") != 6:
        raise ValueError("extension must contain exactly three paired repeats")


def _event_cost(event: dict[str, Any], plan: dict[str, Any]) -> int:
    return campaign.event_cost_nano_usd(
        event, plan["prices_nano_usd_per_token"]
    )


def _event_input_cost(event: dict[str, Any], plan: dict[str, Any]) -> int:
    return campaign.event_input_cost_nano_usd(
        event, plan["prices_nano_usd_per_token"]
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    if numerator < 0 or denominator < 0:
        raise ValueError("ratio counters must be non-negative")
    return numerator / denominator if denominator else None


def _same_ratio(actual: Any, expected: float | None) -> bool:
    if actual is None or expected is None:
        return actual is None and expected is None
    try:
        return abs(float(actual) - expected) <= 1e-12
    except (TypeError, ValueError):
        return False


def _legacy_aliases(value: dict[str, Any]) -> dict[str, Any]:
    """Read compatibility aliases without making them canonical accounting."""
    nested = value.get("legacy_compatibility_aliases")
    aliases = dict(nested) if isinstance(nested, dict) else {}
    for name in (
        "charged_input_nano_usd",
        "charged_cost_nano_usd",
        "normalized_charged_input_nano_usd",
        "normalized_cost_equivalent_input_nano_usd",
        "total_cost_with_overhead_nano_usd",
    ):
        if name not in aliases and name in value:
            aliases[name] = value[name]
    return aliases


def _legacy_value(value: dict[str, Any], name: str, default: Any = None) -> Any:
    return _legacy_aliases(value).get(name, default)


def _metric_summary(metrics: dict[str, Any]) -> dict[str, Any]:
    """Expose provider-reported bins and derived economics with provenance."""
    provider = {
        "raw_input_tokens": metrics.get("raw_input_tokens"),
        "raw_output_tokens": metrics.get("raw_output_tokens"),
        "cached_input_tokens": metrics.get("cached_input_tokens"),
        "cached_tokens": metrics.get("cached_tokens"),
        "cache_write_tokens": metrics.get("cache_write_tokens"),
    }
    derived = {
        "ordinary_uncached_input_tokens": metrics.get("ordinary_uncached_input_tokens"),
        "cache_hit_ratio": metrics.get("cache_hit_ratio"),
        "cache_to_non_cache_ratio": metrics.get("cache_to_non_cache_ratio"),
        "normalized_api_price_equivalent_estimate_input_nano_usd": metrics.get(
            "normalized_api_price_equivalent_estimate_input_nano_usd"
        ),
        "normalized_api_price_equivalent_estimate_output_nano_usd": metrics.get(
            "normalized_api_price_equivalent_estimate_output_nano_usd"
        ),
        "normalized_api_price_equivalent_estimate_total_nano_usd": metrics.get(
            "normalized_api_price_equivalent_estimate_total_nano_usd"
        ),
        "checkpoint_cost_nano_usd": metrics.get("checkpoint_cost_nano_usd"),
        "background_cost_nano_usd": metrics.get("background_cost_nano_usd"),
        "estimate_semantics": metrics.get("estimate_semantics"),
    }
    aliases = _legacy_aliases(metrics)
    return {
        "pricing_table_nano_usd_per_token": metrics.get(
            "pricing_table_nano_usd_per_token"
        ),
        "provider_reported": provider,
        "derived": derived,
        **provider,
        **derived,
        "raw_total_input_plus_output_tokens": metrics.get(
            "raw_total_input_plus_output_tokens"
        ),
        "legacy_compatibility_aliases": aliases,
    }


def _validate_metrics(
    record: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> list[dict[str, Any]]:
    trajectory = str(record.get("trajectory_id"))
    metrics = record.get("provider_metrics", {})
    if metrics.get("available") is not True:
        _error(errors, trajectory, "provider metrics unavailable")
        return []
    if metrics.get("complete_for_accounting") is not True:
        _error(errors, trajectory, "provider accounting is incomplete")
    events = metrics.get("events")
    if not isinstance(events, list) or not events:
        _error(errors, trajectory, "provider event ledger is empty")
        return []
    required_metrics = {
        "raw_input_tokens",
        "raw_output_tokens",
        "cached_input_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "ordinary_uncached_input_tokens",
        "cache_hit_ratio",
        "cache_to_non_cache_ratio",
        "normalized_api_price_equivalent_estimate_input_nano_usd",
        "normalized_api_price_equivalent_estimate_output_nano_usd",
        "normalized_api_price_equivalent_estimate_total_nano_usd",
        "checkpoint_cost_nano_usd",
        "background_cost_nano_usd",
        "estimate_semantics",
        "pricing_table_nano_usd_per_token",
    }
    missing_metrics = sorted(required_metrics - metrics.keys())
    if missing_metrics:
        _error(errors, trajectory, f"provider metrics omit accounting fields: {', '.join(missing_metrics)}")
    if metrics.get("pricing_table_nano_usd_per_token") != plan["prices_nano_usd_per_token"]:
        _error(errors, trajectory, "provider pricing table is not the registered authoritative table")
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
        "cached_tokens",
        "cache_hit_ratio",
        "cache_to_non_cache_ratio",
        "normalized_api_price_equivalent_estimate_input_nano_usd",
        "normalized_api_price_equivalent_estimate_output_nano_usd",
        "normalized_api_price_equivalent_estimate_total_nano_usd",
        "checkpoint_cost_nano_usd",
        "background_cost_nano_usd",
    }
    raw_total = 0
    raw_input_total = 0
    raw_output_total = 0
    charged_total = 0
    charged_input_total = 0
    estimate_output_total = 0
    cache_read_total = 0
    cache_write_total = 0
    ordinary_uncached_total = 0
    checkpoint_total = 0
    background_total = 0
    provider_events: list[dict[str, Any]] = []
    local_rejects: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        if not isinstance(event, dict) or not required <= event.keys():
            _error(errors, trajectory, f"provider event {index} lacks registered counters")
            continue
        if _is_local_economic_reject(event):
            local_rejects.append(event)
            continue
        if event.get("event_kind") != "request":
            _error(errors, trajectory, "background/checkpoint provider event is forbidden")
            continue
        provider_events.append(event)
        if event.get("outcome") == "native_compaction_requested":
            _error(errors, trajectory, "native requested-only outcome is not admissible")
        try:
            values = [
                int(event[name])
                for name in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                )
            ]
            if any(value < 0 for value in values):
                raise ValueError("negative provider counter")
            provider_reported = event["provider_reported"]
            if not isinstance(provider_reported, dict):
                raise ValueError("provider-reported provenance is missing")
            if {
                "raw_input_tokens": provider_reported.get("raw_input_tokens"),
                "raw_output_tokens": provider_reported.get("raw_output_tokens"),
                "cached_input_tokens": provider_reported.get("cached_input_tokens"),
                "cached_tokens": provider_reported.get("cached_tokens"),
                "cache_write_tokens": provider_reported.get("cache_write_tokens"),
            } != {
                "raw_input_tokens": values[0],
                "raw_output_tokens": values[1],
                "cached_input_tokens": values[2],
                "cached_tokens": values[2],
                "cache_write_tokens": values[3],
            }:
                raise ValueError("provider-reported bins drift from event counters")
            ordinary_uncached = int(event["ordinary_uncached_input_tokens"])
            if int(event["cached_tokens"]) != values[2]:
                raise ValueError("cached-token alias drift")
            expected_uncached = campaign._event_uncached_input_tokens(
                event, plan["prices_nano_usd_per_token"]
            )
            if ordinary_uncached != expected_uncached:
                raise ValueError("derived ordinary uncached input drift")
            if not _same_ratio(
                event["cache_hit_ratio"], _ratio(values[2], values[0])
            ):
                raise ValueError("cache-read to raw-input ratio drift")
            if not _same_ratio(
                event["cache_to_non_cache_ratio"],
                _ratio(values[2], ordinary_uncached),
            ):
                raise ValueError("cache-read to ordinary-input ratio drift")
            derived = event["derived_accounting"]
            if not isinstance(derived, dict):
                raise ValueError("derived accounting provenance is missing")
            if derived.get("ordinary_uncached_input_tokens") != ordinary_uncached:
                raise ValueError("derived provenance ordinary input drift")
            if not _same_ratio(derived.get("cache_hit_ratio"), event["cache_hit_ratio"]):
                raise ValueError("derived provenance cache-hit ratio drift")
            if not _same_ratio(
                derived.get("cache_to_non_cache_ratio"), event["cache_to_non_cache_ratio"]
            ):
                raise ValueError("derived provenance cache ratio drift")
            checkpoint_cost = int(event["checkpoint_cost_nano_usd"])
            background_cost = int(event["background_cost_nano_usd"])
            if checkpoint_cost < 0 or background_cost < 0:
                raise ValueError("checkpoint/background cost must be non-negative")
            expected_input_cost = _event_input_cost(event, plan)
            expected_cost = _event_cost(event, plan)
            expected_background = expected_cost if event["event_kind"] != "request" else 0
            if background_cost != expected_background:
                raise ValueError("background estimate does not reconcile to provider usage")
            expected_output_estimate = int(event["output_tokens"]) * int(
                campaign._event_price(event, plan["prices_nano_usd_per_token"])["output"]
            )
            if event["normalized_api_price_equivalent_estimate_input_nano_usd"] != expected_input_cost:
                raise ValueError("normalized API price-equivalent input estimate drift")
            if event["normalized_api_price_equivalent_estimate_output_nano_usd"] != expected_output_estimate:
                raise ValueError("normalized API price-equivalent output estimate drift")
            if event["normalized_api_price_equivalent_estimate_total_nano_usd"] != int(
                expected_cost
            ) + checkpoint_cost:
                raise ValueError("normalized API price-equivalent total estimate drift")
            if derived.get(
                "normalized_api_price_equivalent_estimate_input_nano_usd"
            ) != event["normalized_api_price_equivalent_estimate_input_nano_usd"]:
                raise ValueError("derived API price-equivalent input provenance drift")
            if derived.get(
                "normalized_api_price_equivalent_estimate_output_nano_usd"
            ) != event["normalized_api_price_equivalent_estimate_output_nano_usd"]:
                raise ValueError("derived API price-equivalent output provenance drift")
            if derived.get(
                "normalized_api_price_equivalent_estimate_total_nano_usd"
            ) != event["normalized_api_price_equivalent_estimate_total_nano_usd"]:
                raise ValueError("derived API price-equivalent total provenance drift")
            if derived.get("checkpoint_cost_nano_usd") != checkpoint_cost:
                raise ValueError("derived checkpoint cost provenance drift")
            if derived.get("background_cost_nano_usd") != background_cost:
                raise ValueError("derived background cost provenance drift")
            raw_total += values[0] + values[1]
            raw_input_total += values[0]
            raw_output_total += values[1]
            aliases = _legacy_aliases(event)
            if aliases.get("charged_input_nano_usd") is not None and int(
                aliases["charged_input_nano_usd"]
            ) != expected_input_cost:
                raise ValueError("legacy charged-input alias drift")
            if aliases.get("charged_cost_nano_usd") is not None and int(
                aliases["charged_cost_nano_usd"]
            ) != expected_cost:
                raise ValueError("legacy charged-cost alias drift")
            charged_total += expected_cost
            charged_input_total += expected_input_cost
            estimate_output_total += expected_output_estimate
            cache_read_total += values[2]
            cache_write_total += values[3]
            ordinary_uncached_total += ordinary_uncached
            checkpoint_total += checkpoint_cost
            background_total += background_cost
        except (TypeError, ValueError, KeyError) as exc:
            _error(errors, trajectory, f"provider event {index} accounting invalid: {exc}")
    if raw_total != metrics.get("raw_total_input_plus_output_tokens"):
        _error(errors, trajectory, "raw provider token total drift")
    metric_aliases = _legacy_aliases(metrics)
    if metric_aliases.get("charged_cost_nano_usd") is not None and charged_total != int(
        metric_aliases["charged_cost_nano_usd"]
    ):
        _error(errors, trajectory, "legacy charged-cost total drift")
    if metric_aliases.get("normalized_charged_input_nano_usd") is not None and charged_input_total != int(
        metric_aliases["normalized_charged_input_nano_usd"]
    ):
        _error(errors, trajectory, "legacy normalized charged-input total drift")
    if raw_input_total != metrics.get("raw_input_tokens"):
        _error(errors, trajectory, "raw provider input total drift")
    if raw_output_total != metrics.get("raw_output_tokens"):
        _error(errors, trajectory, "raw provider output total drift")
    if cache_read_total != metrics.get("cached_input_tokens"):
        _error(errors, trajectory, "cached-input total drift")
    if cache_read_total != metrics.get("cached_tokens"):
        _error(errors, trajectory, "cached-token total drift")
    if cache_read_total != metrics.get("cache_read_tokens"):
        _error(errors, trajectory, "provider cache-read total drift")
    if cache_write_total != metrics.get("cache_write_tokens"):
        _error(errors, trajectory, "provider cache-write total drift")
    if ordinary_uncached_total != metrics.get("ordinary_uncached_input_tokens"):
        _error(errors, trajectory, "ordinary uncached input total drift")
    if ordinary_uncached_total != metrics.get("uncached_input_tokens"):
        _error(errors, trajectory, "legacy uncached input total drift")
    if not _same_ratio(
        metrics.get("cache_hit_ratio"), _ratio(cache_read_total, raw_input_total)
    ):
        _error(errors, trajectory, "aggregate cache-hit ratio drift")
    if not _same_ratio(
        metrics.get("cache_to_non_cache_ratio"),
        _ratio(cache_read_total, ordinary_uncached_total),
    ):
        _error(errors, trajectory, "aggregate cache-to-non-cache ratio drift")
    if charged_input_total != metrics.get(
        "normalized_api_price_equivalent_estimate_input_nano_usd"
    ):
        _error(errors, trajectory, "normalized API price-equivalent input estimate total drift")
    if estimate_output_total != metrics.get(
        "normalized_api_price_equivalent_estimate_output_nano_usd"
    ):
        _error(errors, trajectory, "normalized API price-equivalent output estimate total drift")
    if checkpoint_total != metrics.get("checkpoint_cost_nano_usd"):
        _error(errors, trajectory, "checkpoint-cost total drift")
    if background_total != metrics.get("background_cost_nano_usd"):
        _error(errors, trajectory, "background-cost total drift")
    expected_total_with_overhead = charged_total + checkpoint_total
    if metric_aliases.get("total_cost_with_overhead_nano_usd") is not None and expected_total_with_overhead != int(
        metric_aliases["total_cost_with_overhead_nano_usd"]
    ):
        _error(errors, trajectory, "legacy total-with-overhead estimate drift")
    if expected_total_with_overhead != metrics.get(
        "normalized_api_price_equivalent_estimate_total_nano_usd"
    ):
        _error(errors, trajectory, "normalized API price-equivalent total estimate drift")
    if metrics.get("estimate_semantics") != ESTIMATE_SEMANTICS:
        _error(errors, trajectory, "provider estimate semantics are not explicitly labeled")
    if metrics.get("foreground_event_count") != len(provider_events):
        _error(errors, trajectory, "foreground event count drift")
    if metrics.get("background_event_count") != len(local_rejects):
        _error(errors, trajectory, "background event count drift")
    for event in provider_events:
        if "provider_reported_usage" not in str(event.get("counting_method", "")):
            _error(errors, trajectory, "event is not explicitly provider-usage accounted")
    return provider_events


def _validate_relay(
    record: dict[str, Any], events: list[dict[str, Any]], plan: dict[str, Any], errors: list[str]
) -> dict[str, Any] | None:
    trajectory = str(record.get("trajectory_id"))
    proof = record.get("relay_proof", {})
    if proof.get("safe_for_outcomes") is not True:
        _error(errors, trajectory, "relay proof is not safe for outcomes")
    if proof.get("provider_cache_burst_verified") is not True:
        _error(errors, trajectory, "provider-reported cache burst was not verified")
    if proof.get("boundary_sequences") != [1, 2, 3, 4, 5, 6]:
        _error(errors, trajectory, "authenticated idle boundary sequence drifted")
    ledger = proof.get("ledger")
    if not isinstance(ledger, dict):
        _error(errors, trajectory, "relay ledger is missing")
        return None
    if ledger.get("upstream_origin") != plan["route"]["upstream_origin"]:
        _error(errors, trajectory, "relay upstream is not ChatGPT OAuth")
    if any(
        ledger.get(field) is not False
        for field in ("retained_request_bodies", "retained_response_bodies", "retained_headers")
    ):
        _error(errors, trajectory, "relay privacy invariant is missing")
    relay_events = ledger.get("events")
    if not isinstance(relay_events, list) or len(relay_events) != len(events):
        _error(errors, trajectory, "relay/provider event alignment is incomplete")
        return ledger
    oauth_marker_fault = plan["cache_controls"].get("profile") == "chatgpt_oauth_key_only"
    marker_flip_indexes: list[int] = []
    marker_phase_digests: dict[str, str] = {}
    marker_phase_lengths: dict[str, tuple[int, int]] = {}
    key_digests: set[str] = set()
    saw_marker_phase_b = False
    for index, event in enumerate(relay_events):
        if event.get("upstream_path") != "/responses":
            _error(errors, trajectory, f"relay event {index} used /responses/compact or another path")
        if not str(event.get("classification", "")).startswith("foreground_"):
            _error(errors, trajectory, f"relay event {index} is background traffic")
        if event.get("complete") is not True or event.get("upstream_status", 0) not in range(200, 300):
            _error(errors, trajectory, f"relay event {index} is incomplete or unsuccessful")
        if oauth_marker_fault:
            phase = event.get("control_marker_phase")
            marker_digest = event.get("control_marker_digest")
            key_digest = event.get("prompt_cache_key_digest")
            if not isinstance(key_digest, str):
                _error(errors, trajectory, f"relay event {index} lacks stable prompt cache key proof")
            else:
                key_digests.add(key_digest)
            if phase not in {"A", "B"} or not isinstance(marker_digest, str):
                _error(errors, trajectory, f"relay event {index} lacks marker phase proof")
            else:
                if phase == "B":
                    saw_marker_phase_b = True
                elif saw_marker_phase_b:
                    _error(errors, trajectory, f"relay event {index} reverted to marker phase A")
                prior_digest = marker_phase_digests.setdefault(phase, marker_digest)
                if prior_digest != marker_digest:
                    _error(errors, trajectory, f"relay event {index} changed marker within phase {phase}")
                try:
                    lengths = (
                        int(event["control_marker_byte_length"]),
                        int(event["control_marker_token_length"]),
                    )
                except (KeyError, TypeError, ValueError):
                    _error(errors, trajectory, f"relay event {index} lacks marker length proof")
                else:
                    prior_lengths = marker_phase_lengths.setdefault(phase, lengths)
                    if prior_lengths != lengths:
                        _error(errors, trajectory, f"relay event {index} changed marker length within phase {phase}")
            if event.get("prompt_content_preserved") is not True:
                _error(errors, trajectory, f"relay event {index} did not prove prompt content preservation")
            if event.get("prompt_cache_key_rotated") is True:
                _error(errors, trajectory, f"relay event {index} rotated the stable prompt cache key")
            if event.get("control_marker_changed") is True:
                marker_flip_indexes.append(index)
            if not isinstance(event.get("task_payload_digest"), str) or not isinstance(
                event.get("tool_relationship_digest"), str
            ):
                _error(errors, trajectory, f"relay event {index} lacks task/tool relationship proof")
        count = event.get("native_compaction_items_in_request", 0)
        if not isinstance(count, int) or count < 0:
            _error(errors, trajectory, f"relay event {index} native item count is invalid")
        cache = event.get("cache_control_proof")
        if not isinstance(cache, dict) or cache.get("available") is not True:
            _error(errors, trajectory, f"relay event {index} cache-control proof is missing")
            continue
        if cache.get("prompt_cache_key_present") is not True:
            _error(errors, trajectory, f"relay event {index} has no provider cache key")
        if oauth_marker_fault and cache.get("prompt_cache_key_digest") != event.get(
            "prompt_cache_key_digest"
        ):
            _error(errors, trajectory, f"relay event {index} cache-key digest proof drifted")
        if oauth_marker_fault:
            if cache.get("prompt_cache_options_mode") is not None:
                _error(errors, trajectory, f"relay event {index} sent OAuth-unsupported cache options")
            if cache.get("prompt_cache_options_ttl") is not None:
                _error(errors, trajectory, f"relay event {index} sent an OAuth-unsupported TTL")
            if cache.get("prompt_cache_breakpoint_count") != 0:
                _error(errors, trajectory, f"relay event {index} sent an OAuth-unsupported breakpoint")
            if cache.get("control_marker_present") is not True:
                _error(errors, trajectory, f"relay event {index} lacks the inert prefix marker")
            if cache.get("control_marker_location") not in {
                "instructions", "developer", "input.developer", "messages.developer"
            }:
                _error(errors, trajectory, f"relay event {index} marker is not in the earliest safe prefix")
            if cache.get("suffix_marker_present") is not False:
                _error(errors, trajectory, f"relay event {index} retained a suffix marker")
            if cache.get("control_marker_byte_length") != event.get("control_marker_byte_length"):
                _error(errors, trajectory, f"relay event {index} marker byte proof drifted")
            if cache.get("control_marker_token_length") != event.get("control_marker_token_length"):
                _error(errors, trajectory, f"relay event {index} marker token-length proof drifted")
        else:
            if cache.get("prompt_cache_options_mode") != "explicit":
                _error(errors, trajectory, f"relay event {index} is not explicit-cache controlled")
            if cache.get("prompt_cache_options_ttl") != "30m":
                _error(errors, trajectory, f"relay event {index} is not on the registered 30m TTL")
            if not isinstance(cache.get("prompt_cache_breakpoint_count"), int) or cache.get(
                "prompt_cache_breakpoint_count", 0
            ) < 1:
                _error(errors, trajectory, f"relay event {index} has no explicit cache breakpoint")
            if cache.get("control_marker_present") is not True:
                _error(errors, trajectory, f"relay event {index} lacks the inert marker")
    if oauth_marker_fault:
        after_idle_indexes = [
            index
            for index, event in enumerate(relay_events)
            if event.get("classification") == "foreground_resume_after_idle"
        ]
        if len(marker_flip_indexes) != 1:
            _error(errors, trajectory, "OAuth marker did not flip exactly once")
        elif not after_idle_indexes or marker_flip_indexes[0] != after_idle_indexes[0]:
            _error(errors, trajectory, "OAuth marker flip was not the first post-boundary foreground request")
        if len(marker_phase_digests) != 2 or marker_phase_digests.get("A") == marker_phase_digests.get("B"):
            _error(errors, trajectory, "OAuth marker phases are not distinct and stable")
        if marker_phase_lengths.get("A") != marker_phase_lengths.get("B"):
            _error(errors, trajectory, "OAuth marker phases do not have equal byte/token lengths")
        if len(key_digests) != 1:
            _error(errors, trajectory, "OAuth prompt cache key was not stable")
        if proof.get("control_marker_flip_verified") is not True:
            _error(errors, trajectory, "relay did not verify OAuth marker flip")
    return ledger


def _validate_record(
    record: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    trajectory = str(record.get("trajectory_id"))
    suite = plan["suite"]
    expected = {
        "suite": SUITE,
        "condition": CONDITION,
        "task_category": suite["task_category"],
        "long_context": True,
        "task_selector": suite["task_selector"],
        "official_scorer": suite["official_scorer"],
        "expected_boundary_count": 6,
        "revision": suite["revision"],
    }
    for key, value in expected.items():
        if record.get(key) != value:
            _error(errors, trajectory, f"registered {key} drifted")
    if record.get("status") != "completed_official":
        _error(errors, trajectory, "official trajectory did not complete all existing gates")
    if record.get("official_success") is not True:
        _error(errors, trajectory, "official BFCL success is not true")
    if record.get("source_proof", {}).get("matches") is not True:
        _error(errors, trajectory, "pinned official source proof is missing")
    if record.get("cleanup", {}).get("complete") is not True:
        _error(errors, trajectory, "owned process cleanup is incomplete")
    if record.get("process_isolation", {}).get("complete") is not True:
        _error(errors, trajectory, "process isolation proof is incomplete")
    if record.get("residual_processes"):
        _error(errors, trajectory, "benchmark process remained after cleanup")
    result = record.get("adapter_result", {})
    if result.get("all_model_traffic_route") != "cash_burst":
        _error(errors, trajectory, "traffic did not route through Cash Burst")
    if result.get("boundary_signal_count") != 6:
        _error(errors, trajectory, "BFCL driver did not emit six authenticated boundaries")
    events = _validate_metrics(record, plan, errors)
    expected_turns = int(plan["suite"]["expected_turn_count"])
    if not isinstance(result.get("provider_turn_count"), int) or result["provider_turn_count"] < expected_turns:
        _error(errors, trajectory, "BFCL provider turn count is below the registered task turns")
    if len(events) < expected_turns:
        _error(errors, trajectory, "provider ledger has fewer requests than the registered task turns")
    ledger = _validate_relay(record, events, plan, errors)
    policy = record.get("policy")
    if policy not in POLICIES:
        _error(errors, trajectory, "unknown policy")
    native_indexes = [
        index
        for index, event in enumerate(events)
        if event.get("outcome") == "native_compaction_observed"
    ]
    burst_indexes = [
        index
        for index, event in enumerate(events)
        if event.get("outcome") == "verified_cache_burst"
        or "verified_cache_burst" in str(event.get("counting_method", ""))
    ]
    cache_reads = sum(_counter(event.get("cache_read_tokens")) for event in events)
    cache_writes = sum(_counter(event.get("cache_write_tokens")) for event in events)
    if cache_reads <= 0:
        _error(errors, trajectory, "provider never reported a reusable cache read")
    oauth_marker_fault = plan["cache_controls"].get("profile") == "chatgpt_oauth_key_only"
    if cache_writes <= 0 and not oauth_marker_fault:
        _error(errors, trajectory, "provider never reported a cache write")
    if oauth_marker_fault and cache_writes == 0:
        record.setdefault("provider_metrics", {})[
            "cache_write_accounting"
        ] = "not_exposed_or_zero"
    elif oauth_marker_fault:
        record.setdefault("provider_metrics", {})[
            "cache_write_accounting"
        ] = "provider_reported_positive"
    if oauth_marker_fault and ledger is not None:
        relay_events = ledger.get("events", [])
        marker_flip_indexes = [
            index
            for index, event in enumerate(relay_events)
            if event.get("control_marker_changed") is True
        ]
        if len(marker_flip_indexes) == 1 and marker_flip_indexes[0] < len(events):
            marker_index = marker_flip_indexes[0]
            burst_event = events[marker_index]
            prior_reads = [
                _counter(event.get("cache_read_tokens"))
                for event in events[:marker_index]
            ]
            if _counter(burst_event.get("cache_read_tokens")) != 0:
                _error(errors, trajectory, "provider did not report a zero-read burst at OAuth marker flip")
            if not prior_reads or max(prior_reads) <= 0:
                _error(errors, trajectory, "OAuth marker flip lacks pre-burst provider cache reuse")
            prior_ratio = next(
                (
                    event.get("cache_hit_ratio")
                    for event in reversed(events[:marker_index])
                    if event.get("cache_hit_ratio") is not None
                ),
                None,
            )
            burst_ratio = burst_event.get("cache_hit_ratio")
            try:
                ratio_collapsed = (
                    prior_ratio is not None
                    and burst_ratio is not None
                    and float(burst_ratio) < float(prior_ratio)
                )
            except (TypeError, ValueError):
                ratio_collapsed = False
            if not ratio_collapsed:
                _error(errors, trajectory, "OAuth marker flip did not strictly collapse cache-hit ratio")
            if not any(
                _counter(event.get("cache_read_tokens")) > 0
                for event in events[marker_index + 1 :]
            ):
                _error(errors, trajectory, "OAuth marker phase B did not prove subsequent cache reuse")
        elif len(marker_flip_indexes) != 1:
            _error(errors, trajectory, "OAuth marker did not flip exactly once")
    if policy == "none":
        if native_indexes:
            _error(errors, trajectory, "none policy observed native compaction")
        if len(burst_indexes) != 1:
            _error(errors, trajectory, "none policy did not expose the registered cache burst")
        elif not any(
            _counter(event.get("cache_read_tokens")) > 0
            for event in events[: burst_indexes[0]]
        ):
            _error(errors, trajectory, "none policy lacks pre-burst cache reuse")
    if policy == "adaptive":
        if len(native_indexes) != 1:
            _error(errors, trajectory, "adaptive requires exactly one observed native compaction")
        if len(burst_indexes) != 1 or (native_indexes and burst_indexes[0] >= native_indexes[0]):
            _error(errors, trajectory, "native compaction was not armed after a verified burst")
        elif not any(
            _counter(event.get("cache_read_tokens")) > 0
            for event in events[: burst_indexes[0]]
        ):
            _error(errors, trajectory, "adaptive lacks pre-burst cache reuse")
        if ledger is not None and native_indexes:
            relay_events = ledger.get("events", [])
            round_trips = [
                index
                for index, event in enumerate(relay_events)
                if index > native_indexes[0]
                and isinstance(event.get("native_compaction_items_in_request"), int)
                and event["native_compaction_items_in_request"] > 0
            ]
            if not round_trips:
                _error(errors, trajectory, "opaque native compaction item was not round-tripped")
    return events, ledger


def _pair(
    baseline: dict[str, Any], adaptive: dict[str, Any], plan: dict[str, Any], errors: list[str]
) -> dict[str, Any]:
    key = f"{baseline.get('suite')}.r{baseline.get('repeat')}.{baseline.get('condition')}"
    if baseline.get("official_success") != adaptive.get("official_success"):
        _error(errors, key, "official success differs between none and adaptive")
    if baseline.get("official_score") != adaptive.get("official_score"):
        _error(errors, key, "exact official score differs between none and adaptive")
    base_events = [
        event
        for event in baseline.get("provider_metrics", {}).get("events", [])
        if not _is_local_economic_reject(event)
    ]
    adaptive_events = [
        event
        for event in adaptive.get("provider_metrics", {}).get("events", [])
        if not _is_local_economic_reject(event)
    ]
    if len(base_events) != len(adaptive_events):
        _error(errors, key, "provider request counts differ")
    native_index = next(
        (index for index, event in enumerate(adaptive_events) if event.get("outcome") == "native_compaction_observed"),
        None,
    )
    subsequent_adaptive = (
        sum(_counter(event.get("input_tokens")) for event in adaptive_events[native_index + 1 :])
        if native_index is not None
        else 0
    )
    subsequent_none = (
        sum(_counter(event.get("input_tokens")) for event in base_events[native_index + 1 :])
        if native_index is not None
        else 0
    )
    if native_index is None or subsequent_adaptive >= subsequent_none:
        _error(errors, key, "adaptive subsequent provider input is not lower than matched none")
    adaptive_proof = adaptive.get("relay_proof", {})
    adaptive_ledger = (
        adaptive_proof.get("ledger", {})
        if isinstance(adaptive_proof, dict)
        else {}
    )
    relay_events = (
        adaptive_ledger.get("events", [])
        if isinstance(adaptive_ledger, dict)
        else []
    )
    rewrite_index = next(
        (
            index
            for index, event in enumerate(relay_events)
            if native_index is not None
            and index > native_index
            and isinstance(event, dict)
            and _counter(event.get("native_compaction_items_in_request")) > 0
        ),
        None,
    )
    if rewrite_index is None:
        _error(errors, key, "adaptive has no post-compaction rewritten foreground context")
    elif rewrite_index >= len(base_events) or rewrite_index >= len(adaptive_events) or _counter(
        adaptive_events[rewrite_index].get("input_tokens")
    ) >= _counter(base_events[rewrite_index].get("input_tokens")):
        _error(errors, key, "adaptive rewritten foreground context is not strictly smaller")
    base_metrics = baseline.get("provider_metrics", {})
    adaptive_metrics = adaptive.get("provider_metrics", {})
    base_raw = _counter(base_metrics.get("raw_total_input_plus_output_tokens"))
    adaptive_raw = _counter(adaptive_metrics.get("raw_total_input_plus_output_tokens"))
    base_input_cost = _counter(
        base_metrics.get("normalized_api_price_equivalent_estimate_input_nano_usd")
    )
    adaptive_input_cost = _counter(
        adaptive_metrics.get("normalized_api_price_equivalent_estimate_input_nano_usd")
    )
    base_cost = _counter(_legacy_value(base_metrics, "charged_cost_nano_usd"))
    adaptive_cost = _counter(_legacy_value(adaptive_metrics, "charged_cost_nano_usd"))
    base_total_cost = _counter(
        base_metrics.get("normalized_api_price_equivalent_estimate_total_nano_usd")
    )
    adaptive_total_cost = _counter(
        adaptive_metrics.get("normalized_api_price_equivalent_estimate_total_nano_usd")
    )
    if adaptive_raw >= base_raw:
        _error(errors, key, "adaptive total raw provider tokens are not lower")
    if adaptive_input_cost >= base_input_cost:
        _error(errors, key, "adaptive normalized API price-equivalent input estimate is not lower")
    if adaptive_total_cost >= base_total_cost:
        _error(errors, key, "adaptive normalized API price-equivalent estimate after overhead is not lower")
    base_summary = _metric_summary(base_metrics)
    adaptive_summary = _metric_summary(adaptive_metrics)
    net_cost_delta = adaptive_total_cost - base_total_cost
    net_cost_delta_percent = (
        (net_cost_delta / base_total_cost) * 100 if base_total_cost else None
    )
    legacy_aliases = {
        "charged_cost_nano_usd_none": base_cost,
        "charged_cost_nano_usd_adaptive": adaptive_cost,
        "total_cost_with_overhead_nano_usd_none": base_total_cost,
        "total_cost_with_overhead_nano_usd_adaptive": adaptive_total_cost,
        "normalized_input_cost_nano_usd_none": base_input_cost,
        "normalized_input_cost_nano_usd_adaptive": adaptive_input_cost,
        "net_cost_delta_nano_usd": net_cost_delta,
        "net_cost_delta_percent": net_cost_delta_percent,
        "charged_cost_saving_nano_usd": base_cost - adaptive_cost,
        "total_cost_saving_nano_usd": base_total_cost - adaptive_total_cost,
    }
    return {
        "key": key,
        "official_score_parity": baseline.get("official_score") == adaptive.get("official_score"),
        "native_event_index": native_index,
        "post_compaction_rewrite_index": rewrite_index,
        "subsequent_input_tokens_none": subsequent_none,
        "subsequent_input_tokens_adaptive": subsequent_adaptive,
        "raw_tokens_none": base_raw,
        "raw_tokens_adaptive": adaptive_raw,
        "normalized_api_price_equivalent_estimate_total_nano_usd_none": base_total_cost,
        "normalized_api_price_equivalent_estimate_total_nano_usd_adaptive": adaptive_total_cost,
        "arm_metrics": {"none": base_summary, "adaptive": adaptive_summary},
        "raw_input_tokens_none": base_summary["raw_input_tokens"],
        "raw_input_tokens_adaptive": adaptive_summary["raw_input_tokens"],
        "raw_output_tokens_none": base_summary["raw_output_tokens"],
        "raw_output_tokens_adaptive": adaptive_summary["raw_output_tokens"],
        "cached_input_tokens_none": base_summary["cached_input_tokens"],
        "cached_input_tokens_adaptive": adaptive_summary["cached_input_tokens"],
        "cached_tokens_none": base_summary["cached_tokens"],
        "cached_tokens_adaptive": adaptive_summary["cached_tokens"],
        "cache_write_tokens_none": base_summary["cache_write_tokens"],
        "cache_write_tokens_adaptive": adaptive_summary["cache_write_tokens"],
        "ordinary_uncached_input_tokens_none": base_summary[
            "ordinary_uncached_input_tokens"
        ],
        "ordinary_uncached_input_tokens_adaptive": adaptive_summary[
            "ordinary_uncached_input_tokens"
        ],
        "cache_hit_ratio_none": base_summary["cache_hit_ratio"],
        "cache_hit_ratio_adaptive": adaptive_summary["cache_hit_ratio"],
        "cache_to_non_cache_ratio_none": base_summary["cache_to_non_cache_ratio"],
        "cache_to_non_cache_ratio_adaptive": adaptive_summary[
            "cache_to_non_cache_ratio"
        ],
        "checkpoint_cost_nano_usd_none": base_summary["checkpoint_cost_nano_usd"],
        "checkpoint_cost_nano_usd_adaptive": adaptive_summary[
            "checkpoint_cost_nano_usd"
        ],
        "background_cost_nano_usd_none": base_summary["background_cost_nano_usd"],
        "background_cost_nano_usd_adaptive": adaptive_summary[
            "background_cost_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_input_nano_usd_none": base_summary[
            "normalized_api_price_equivalent_estimate_input_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_input_nano_usd_adaptive": adaptive_summary[
            "normalized_api_price_equivalent_estimate_input_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_output_nano_usd_none": base_summary[
            "normalized_api_price_equivalent_estimate_output_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_output_nano_usd_adaptive": adaptive_summary[
            "normalized_api_price_equivalent_estimate_output_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_total_nano_usd_none": base_summary[
            "normalized_api_price_equivalent_estimate_total_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_total_nano_usd_adaptive": adaptive_summary[
            "normalized_api_price_equivalent_estimate_total_nano_usd"
        ],
        # By convention delta is adaptive minus none; negative means estimate savings.
        "net_normalized_api_price_equivalent_estimate_delta_nano_usd": net_cost_delta,
        "net_normalized_api_price_equivalent_estimate_delta_percent": net_cost_delta_percent,
        "raw_token_saving": base_raw - adaptive_raw,
        "normalized_api_price_equivalent_estimate_saving_nano_usd": base_total_cost
        - adaptive_total_cost,
        "normalized_api_price_equivalent_estimate_input_saving_nano_usd": base_input_cost
        - adaptive_input_cost,
        "legacy_compatibility_aliases": legacy_aliases,
    }


def _aggregate_comparisons(comparisons: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum provider bins across pairs, then derive weighted cache ratios."""
    aggregate: dict[str, Any] = {}
    arms: dict[str, dict[str, Any]] = {}
    for arm in ("none", "adaptive"):
        summaries = [item.get("arm_metrics", {}).get(arm, {}) for item in comparisons]
        raw_input = sum(_counter(summary.get("raw_input_tokens")) for summary in summaries)
        raw_output = sum(_counter(summary.get("raw_output_tokens")) for summary in summaries)
        cached = sum(_counter(summary.get("cached_input_tokens")) for summary in summaries)
        cache_write = sum(_counter(summary.get("cache_write_tokens")) for summary in summaries)
        ordinary = sum(
            _counter(summary.get("ordinary_uncached_input_tokens"))
            for summary in summaries
        )
        charged = sum(
            _counter(_legacy_value(summary, "charged_cost_nano_usd"))
            for summary in summaries
        )
        normalized = sum(
            _counter(
                summary.get(
                    "normalized_api_price_equivalent_estimate_input_nano_usd"
                )
            )
            for summary in summaries
        )
        normalized_output = sum(
            _counter(
                summary.get(
                    "normalized_api_price_equivalent_estimate_output_nano_usd"
                )
            )
            for summary in summaries
        )
        checkpoint = sum(
            _counter(summary.get("checkpoint_cost_nano_usd")) for summary in summaries
        )
        background = sum(
            _counter(summary.get("background_cost_nano_usd")) for summary in summaries
        )
        total_cost = sum(
            _counter(
                summary.get(
                    "normalized_api_price_equivalent_estimate_total_nano_usd"
                )
            )
            for summary in summaries
        )
        raw_total = sum(
            _counter(summary.get("raw_total_input_plus_output_tokens"))
            for summary in summaries
        )
        pricing_table = (
            summaries[0].get("pricing_table_nano_usd_per_token")
            if summaries
            else None
        )
        arms[arm] = {
            "pricing_table_nano_usd_per_token": pricing_table,
            "provider_reported": {
                "raw_input_tokens": raw_input,
                "raw_output_tokens": raw_output,
                "cached_input_tokens": cached,
                "cached_tokens": cached,
                "cache_write_tokens": cache_write,
            },
            "derived": {
                "ordinary_uncached_input_tokens": ordinary,
                "cache_hit_ratio": _ratio(cached, raw_input),
                "cache_to_non_cache_ratio": _ratio(cached, ordinary),
                "normalized_api_price_equivalent_estimate_input_nano_usd": normalized,
                "normalized_api_price_equivalent_estimate_output_nano_usd": normalized_output,
                "normalized_api_price_equivalent_estimate_total_nano_usd": total_cost,
                "checkpoint_cost_nano_usd": checkpoint,
                "background_cost_nano_usd": background,
            },
            "raw_input_tokens": raw_input,
            "raw_output_tokens": raw_output,
            "cached_input_tokens": cached,
            "cached_tokens": cached,
            "cache_write_tokens": cache_write,
            "ordinary_uncached_input_tokens": ordinary,
            "cache_hit_ratio": _ratio(cached, raw_input),
            "cache_to_non_cache_ratio": _ratio(cached, ordinary),
            "normalized_api_price_equivalent_estimate_input_nano_usd": normalized,
            "normalized_api_price_equivalent_estimate_output_nano_usd": normalized_output,
            "normalized_api_price_equivalent_estimate_total_nano_usd": total_cost,
            "checkpoint_cost_nano_usd": checkpoint,
            "background_cost_nano_usd": background,
            "raw_total_input_plus_output_tokens": raw_total,
            "estimate_semantics": ESTIMATE_SEMANTICS,
            "legacy_compatibility_aliases": {
                "charged_cost_nano_usd": charged,
                "normalized_cost_equivalent_input_nano_usd": normalized,
                "total_cost_with_overhead_nano_usd": total_cost,
            },
        }
    none = arms["none"]
    adaptive = arms["adaptive"]
    net_delta = (
        _counter(adaptive["normalized_api_price_equivalent_estimate_total_nano_usd"])
        - _counter(none["normalized_api_price_equivalent_estimate_total_nano_usd"])
    )
    none_total = _counter(none["normalized_api_price_equivalent_estimate_total_nano_usd"])
    aggregate.update(
        {
            "arm_metrics": arms,
            "pricing_table_nano_usd_per_token": arms["none"].get(
                "pricing_table_nano_usd_per_token"
            ),
            "provider_reported": {
                "none": none["provider_reported"],
                "adaptive": adaptive["provider_reported"],
            },
            "derived": {
                "none": none["derived"],
                "adaptive": adaptive["derived"],
            },
            "normalized_api_price_equivalent_estimate_delta_nano_usd": net_delta,
            "normalized_api_price_equivalent_estimate_delta_percent": (
                (net_delta / none_total) * 100 if none_total else None
            ),
            "legacy_compatibility_aliases": {
                "charged_cost_nano_usd_none": none["legacy_compatibility_aliases"][
                    "charged_cost_nano_usd"
                ],
                "charged_cost_nano_usd_adaptive": adaptive["legacy_compatibility_aliases"][
                    "charged_cost_nano_usd"
                ],
                "total_cost_with_overhead_nano_usd_none": none[
                    "legacy_compatibility_aliases"
                ]["total_cost_with_overhead_nano_usd"],
                "total_cost_with_overhead_nano_usd_adaptive": adaptive[
                    "legacy_compatibility_aliases"
                ]["total_cost_with_overhead_nano_usd"],
                "net_cost_delta_nano_usd": net_delta,
                "net_cost_delta_percent": (net_delta / none_total) * 100 if none_total else None,
            },
            "economic_meaning": (
                "Cached tokens remain part of provider-reported raw input. "
                "Savings require adaptive normalized API price-equivalent estimate "
                "total to be lower after "
                "ordinary uncached input, cache-read/cache-write rate equivalents, and "
                "checkpoint/background overhead. Cache ratios alone are not savings."
            ),
        }
    )
    for arm in ("none", "adaptive"):
        for field in (
            "pricing_table_nano_usd_per_token",
            "raw_input_tokens",
            "raw_output_tokens",
            "cached_input_tokens",
            "cached_tokens",
            "cache_write_tokens",
            "ordinary_uncached_input_tokens",
            "cache_hit_ratio",
            "cache_to_non_cache_ratio",
            "normalized_api_price_equivalent_estimate_input_nano_usd",
            "normalized_api_price_equivalent_estimate_output_nano_usd",
            "normalized_api_price_equivalent_estimate_total_nano_usd",
            "checkpoint_cost_nano_usd",
            "background_cost_nano_usd",
            "raw_total_input_plus_output_tokens",
        ):
            aggregate[f"{field}_{arm}"] = arms[arm][field]
    return aggregate


def validate_run(run_root: Path, plan: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    manifest_path = run_root / "native_manifest.json"
    if not manifest_path.is_file():
        errors.append("native manifest is missing")
        return {"valid": False, "errors": errors}
    manifest = _load(manifest_path)
    if manifest.get("schema_version") != NATIVE_SCHEMA_VERSION:
        errors.append("native manifest schema drifted")
    if manifest.get("plan_sha256") != campaign.sha256(PLAN_PATH):
        errors.append("native plan hash does not match manifest")
    records_path = run_root / "trajectories.jsonl"
    if not records_path.is_file():
        errors.append("trajectory ledger is missing")
        return {"valid": False, "errors": errors}
    records = [json.loads(line) for line in records_path.read_text().splitlines() if line]
    mode = manifest.get("mode")
    expected_repeats = [0] if mode == "smoke" else [0, 1, 2] if mode == "extension" else []
    if len(records) != len(expected_repeats) * 2:
        errors.append("trajectory count does not match smoke/extension preregistration")
    expected_ids = _expected_ids(expected_repeats)
    if [record.get("trajectory_id") for record in records] != expected_ids:
        errors.append("trajectory order or membership differs from preregistered plan")
    by_pair: dict[tuple[int, str], dict[str, Any]] = {}
    for record in records:
        events, _ledger = _validate_record(record, plan, errors)
        by_pair[(int(record.get("repeat", -1)), str(record.get("policy")))] = record
        if record.get("official_score") != record.get("adapter_result", {}).get("official_score"):
            _error(errors, str(record.get("trajectory_id")), "official score is not the adapter score")
        if events and any(
            int(event.get("normalized_api_price_equivalent_estimate_total_nano_usd", 0)) <= 0
            for event in events
        ):
            _error(
                errors,
                str(record.get("trajectory_id")),
                "provider event has no positive normalized API price-equivalent estimate",
            )
    comparisons = []
    for repeat in expected_repeats:
        baseline = by_pair.get((repeat, "none"))
        adaptive = by_pair.get((repeat, "adaptive"))
        if baseline is None or adaptive is None:
            errors.append(f"repeat {repeat}: none/adaptive pair is incomplete")
            continue
        comparisons.append(_pair(baseline, adaptive, plan, errors))
    aggregate = _aggregate_comparisons(comparisons)
    decision = "INCONCLUSIVE"
    if mode == "smoke" and len(comparisons) == 1 and not errors:
        decision = "SMOKE_PASS_NATIVE_FOREGROUND"
    elif mode == "extension" and len(comparisons) == 3 and not errors:
        lower_pairs = sum(
            item["normalized_api_price_equivalent_estimate_saving_nano_usd"] > 0
            and item["raw_token_saving"] > 0
            and item["normalized_api_price_equivalent_estimate_input_saving_nano_usd"] > 0
            for item in comparisons
        )
        aggregate_raw_none = aggregate["raw_total_input_plus_output_tokens_none"]
        aggregate_raw_adaptive = aggregate["raw_total_input_plus_output_tokens_adaptive"]
        aggregate_input_none = aggregate[
            "normalized_api_price_equivalent_estimate_input_nano_usd_none"
        ]
        aggregate_input_adaptive = aggregate[
            "normalized_api_price_equivalent_estimate_input_nano_usd_adaptive"
        ]
        aggregate_total_none = aggregate[
            "normalized_api_price_equivalent_estimate_total_nano_usd_none"
        ]
        aggregate_total_adaptive = aggregate[
            "normalized_api_price_equivalent_estimate_total_nano_usd_adaptive"
        ]
        if (
            lower_pairs >= 2
            and aggregate_raw_adaptive < aggregate_raw_none
            and aggregate_input_adaptive < aggregate_input_none
            and aggregate_total_adaptive < aggregate_total_none
        ):
            decision = "SUPPORTED_FOR_REGISTERED_NATIVE_FOREGROUND_PILOT"
        else:
            decision = "NOT_SUPPORTED_FOR_REGISTERED_NATIVE_FOREGROUND_PILOT"
    return {
        "valid": not errors,
        "schema_version": NATIVE_SCHEMA_VERSION,
        "mode": mode,
        "route": plan["route"]["label"],
        "trajectory_count": len(records),
        "comparisons": comparisons,
        "aggregate": aggregate,
        "economic_meaning": aggregate["economic_meaning"],
        "decision": decision,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_root", type=Path)
    args = parser.parse_args(argv)
    try:
        plan = _load(PLAN_PATH)
        verify_plan(plan, _load(SOURCE_LOCK_PATH))
        result = validate_run(args.run_root.resolve(), plan)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        result = {"valid": False, "errors": [str(error)]}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("valid") is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
