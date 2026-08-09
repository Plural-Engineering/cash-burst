from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import native_foreground_validate as validator
import relay
import run as campaign

PRICES = {
    "openai:gpt-5.6-terra": {
        "input": 2500,
        "output": 15000,
        "cache_read": 250,
        "cache_write": 3125,
        "input_includes_cache_subsets": True,
        "source_version": "openai-gpt-5.6-2026-07-29",
    }
}


def _event(
    *,
    input_tokens: int,
    output_tokens: int,
    outcome: str,
    cache_read: int = 0,
    cache_write: int = 0,
) -> dict:
    event = {
        "provider": "OpenAiResponses",
        "model": "gpt-5.6-terra",
        "event_kind": "request",
        "outcome": outcome,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "counting_method": "provider_reported_usage",
    }
    event["charged_cost_nano_usd"] = campaign.event_cost_nano_usd(event, PRICES)
    event["charged_input_nano_usd"] = campaign.event_input_cost_nano_usd(event, PRICES)
    ordinary = campaign._event_uncached_input_tokens(event, PRICES)
    event["provider_reported"] = {
        "raw_input_tokens": input_tokens,
        "raw_output_tokens": output_tokens,
        "cached_input_tokens": cache_read,
        "cached_tokens": cache_read,
        "cache_write_tokens": cache_write,
    }
    event["ordinary_uncached_input_tokens"] = ordinary
    event["cached_tokens"] = cache_read
    event["cache_hit_ratio"] = cache_read / input_tokens if input_tokens else None
    event["cache_to_non_cache_ratio"] = cache_read / ordinary if ordinary else None
    event["normalized_cost_equivalent_input_nano_usd"] = event[
        "charged_input_nano_usd"
    ]
    event["normalized_api_price_equivalent_estimate_input_nano_usd"] = event[
        "charged_input_nano_usd"
    ]
    event["normalized_api_price_equivalent_estimate_output_nano_usd"] = (
        output_tokens * PRICES["openai:gpt-5.6-terra"]["output"]
    )
    event["normalized_api_price_equivalent_estimate_total_nano_usd"] = event[
        "charged_cost_nano_usd"
    ]
    event["checkpoint_cost_nano_usd"] = 0
    event["background_cost_nano_usd"] = 0
    event["legacy_compatibility_aliases"] = {
        "charged_input_nano_usd": event["charged_input_nano_usd"],
        "charged_cost_nano_usd": event["charged_cost_nano_usd"],
        "normalized_cost_equivalent_input_nano_usd": event[
            "normalized_cost_equivalent_input_nano_usd"
        ],
    }
    event["derived_accounting"] = {
        "ordinary_uncached_input_tokens": ordinary,
        "cache_hit_ratio": event["cache_hit_ratio"],
        "cache_to_non_cache_ratio": event["cache_to_non_cache_ratio"],
        "normalized_cost_equivalent_input_nano_usd": event[
            "normalized_cost_equivalent_input_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_input_nano_usd": event[
            "normalized_api_price_equivalent_estimate_input_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_output_nano_usd": event[
            "normalized_api_price_equivalent_estimate_output_nano_usd"
        ],
        "normalized_api_price_equivalent_estimate_total_nano_usd": event[
            "normalized_api_price_equivalent_estimate_total_nano_usd"
        ],
        "checkpoint_cost_nano_usd": 0,
        "background_cost_nano_usd": 0,
    }
    return event


def _record(policy: str, events: list[dict], relay_items: list[int]) -> dict:
    trajectory = f"bfcl_v4_multi_turn_long_context.r0.forced_cache_burst.{policy}"
    relay_events = [
        {
            "classification": (
                "foreground_initial"
                if index == 0
                else "foreground_resume_after_idle"
                if index == 1
                else "foreground_resume_before_idle"
            ),
            "upstream_path": "/responses",
            "boundary_sequence": 1 if index == 1 else None,
            "native_compaction_items_in_request": relay_items[index],
            "prompt_cache_key_phase": "A",
            "prompt_cache_key_rotated": False,
            "prompt_cache_key_rewritten": False,
            "prompt_cache_key_digest": "k" * 16,
            "prompt_content_digest": "c" * 64,
            "prompt_content_preserved": True,
            "control_marker_phase": "A" if index == 0 else "B",
            "control_marker_changed": index == 1,
            "control_marker_digest": "a" * 16 if index == 0 else "b" * 16,
            "control_marker_location": "instructions",
            "control_marker_byte_length": 128,
            "control_marker_token_length": 128,
            "control_marker_token_length_method": "fixed_ascii_codepoint_length",
            "task_payload_digest": "d" * 64,
            "tool_relationship_digest": "e" * 64,
            "cache_control_proof": {
                "available": True,
                "prompt_cache_key_present": True,
                "prompt_cache_key_digest": "k" * 16,
                "prompt_cache_options_mode": None,
                "prompt_cache_options_ttl": None,
                "prompt_cache_breakpoint_count": 0,
                "control_marker_digest": "a" * 16 if index == 0 else "b" * 16,
                "control_marker_location": "instructions",
                "control_marker_byte_length": 128,
                "control_marker_token_length": 128,
                "control_marker_token_length_method": "fixed_ascii_codepoint_length",
                "control_marker_present": True,
                "suffix_marker_field": None,
                "suffix_marker_present": False,
                "suffix_marker_after_breakpoint": False,
            },
            "complete": True,
            "upstream_status": 200,
        }
        for index in range(len(events))
    ]
    ledger = {
        "schema_version": 4,
        "upstream_origin": "https://chatgpt.com/backend-api/codex",
        "retained_request_bodies": False,
        "retained_response_bodies": False,
        "retained_headers": False,
        "events": relay_events,
    }
    metrics = {
        "available": True,
        "complete_for_accounting": True,
        "events": events,
        "estimate_semantics": "subscription_route_normalized_api_price_equivalent_estimate_not_provider_charged_dollars",
        "legacy_compatibility_aliases": {
            "charged_cost_nano_usd": sum(
                event["charged_cost_nano_usd"] for event in events
            ),
            "normalized_charged_input_nano_usd": sum(
                event["charged_input_nano_usd"] for event in events
            ),
            "normalized_cost_equivalent_input_nano_usd": sum(
                event["normalized_cost_equivalent_input_nano_usd"] for event in events
            ),
            "total_cost_with_overhead_nano_usd": sum(
                event["charged_cost_nano_usd"] for event in events
            ),
        },
        "pricing_table_nano_usd_per_token": PRICES,
        "raw_total_input_plus_output_tokens": sum(
            event["input_tokens"] + event["output_tokens"] for event in events
        ),
        "raw_input_tokens": sum(event["input_tokens"] for event in events),
        "raw_output_tokens": sum(event["output_tokens"] for event in events),
        "cached_input_tokens": sum(event["cache_read_tokens"] for event in events),
        "cached_tokens": sum(event["cache_read_tokens"] for event in events),
        "ordinary_uncached_input_tokens": sum(
            event["ordinary_uncached_input_tokens"] for event in events
        ),
        "uncached_input_tokens": sum(
            event["ordinary_uncached_input_tokens"] for event in events
        ),
        "charged_cost_nano_usd": sum(event["charged_cost_nano_usd"] for event in events),
        "normalized_charged_input_nano_usd": sum(
            event["charged_input_nano_usd"] for event in events
        ),
        "normalized_cost_equivalent_input_nano_usd": sum(
            event["normalized_cost_equivalent_input_nano_usd"] for event in events
        ),
        "normalized_api_price_equivalent_estimate_input_nano_usd": sum(
            event["normalized_api_price_equivalent_estimate_input_nano_usd"]
            for event in events
        ),
        "normalized_api_price_equivalent_estimate_output_nano_usd": sum(
            event["normalized_api_price_equivalent_estimate_output_nano_usd"]
            for event in events
        ),
        "normalized_api_price_equivalent_estimate_total_nano_usd": sum(
            event["normalized_api_price_equivalent_estimate_total_nano_usd"]
            for event in events
        ),
        "cache_read_tokens": sum(event["cache_read_tokens"] for event in events),
        "cache_write_tokens": sum(event["cache_write_tokens"] for event in events),
        "cache_hit_ratio": (
            sum(event["cache_read_tokens"] for event in events)
            / sum(event["input_tokens"] for event in events)
        ),
        "cache_to_non_cache_ratio": (
            sum(event["cache_read_tokens"] for event in events)
            / sum(event["ordinary_uncached_input_tokens"] for event in events)
        ),
        "checkpoint_cost_nano_usd": 0,
        "background_cost_nano_usd": 0,
        "total_cost_with_overhead_nano_usd": sum(
            event["charged_cost_nano_usd"] for event in events
        ),
        "cache_write_accounting": "not_exposed_or_zero",
        "foreground_event_count": len(events),
        "background_event_count": 0,
    }
    return {
        "trajectory_id": trajectory,
        "campaign_schema_version": 8,
        "suite": "bfcl_v4_multi_turn_long_context",
        "repeat": 0,
        "condition": "forced_cache_burst",
        "policy": policy,
        "revision": "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8",
        "task_selector": "multi_turn_long_context/multi_turn_long_context_109",
        "official_scorer": "bfcl_eval.eval_checker.multi_turn_eval.multi_turn_checker.multi_turn_checker",
        "task_category": "multi_turn_long_context",
        "long_context": True,
        "expected_boundary_count": 6,
        "status": "completed_official",
        "official_success": True,
        "official_score": 1.0,
        "source_proof": {"matches": True},
        "cleanup": {"complete": True},
        "process_isolation": {"complete": True},
        "residual_processes": [],
        "provider_metrics": metrics,
        "relay_proof": {
            "safe_for_outcomes": True,
            "provider_cache_burst_verified": True,
            "prompt_cache_key_rotation_verified": True,
            "prompt_cache_key_phase_stable": True,
            "prompt_cache_key_stable": True,
            "control_marker_phase_stable": True,
            "control_marker_flip_verified": True,
            "control_marker_lengths_equal": True,
            "provider_cache_write_accounting": "not_exposed_or_zero",
            "boundary_sequences": [1, 2, 3, 4, 5, 6],
            "ledger": ledger,
        },
        "adapter_result": {
            "official_score": 1.0,
            "all_model_traffic_route": "cash_burst",
            "boundary_signal_count": 6,
            "provider_turn_count": len(events),
        },
    }


class NativeForegroundTests(unittest.TestCase):
    def test_plan_is_pinned_to_chatgpt_oauth_route(self):
        plan = json.loads((HERE / "preregistration.native.json").read_text())
        lock = json.loads((HERE / "official_sources.lock.json").read_text())
        validator.verify_plan(plan, lock)
        altered = copy.deepcopy(plan)
        altered["route"]["platform_api_generalization"] = True
        with self.assertRaises(ValueError):
            validator.verify_plan(altered, lock)

    def test_relay_counts_opaque_item_without_retaining_it(self):
        opaque = {
            "type": "compaction",
            "encrypted_content": "opaque-secret-that-must-not-be-written",
        }
        body = json.dumps(
            {
                "model": "gpt-5.6-terra",
                "prompt_cache_key": "session",
                "instructions": "Follow the registered task.",
                "input": [opaque],
            }
        ).encode()
        result = relay.Classifier(idle_seconds=16, policy="adaptive").classify(body)
        self.assertEqual(result.native_compaction_items, 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.json"
            ledger = relay.Ledger(
                path,
                policy="adaptive",
                idle_seconds=16,
                upstream_origin="https://chatgpt.com",
            )
            ledger.begin(result, len(body))
            retained = path.read_text()
        self.assertIn("native_compaction_items_in_request", retained)
        self.assertNotIn("opaque-secret-that-must-not-be-written", retained)

    def test_validator_requires_observed_native_item_and_lower_suffix(self):
        plan = json.loads((HERE / "preregistration.native.json").read_text())
        none_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50, cache_write=0),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit", cache_read=10),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
        ]
        adaptive_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50, cache_write=0),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
            _event(input_tokens=60, output_tokens=10, outcome="native_compaction_observed", cache_read=10),
            _event(input_tokens=20, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=20, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=20, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=20, output_tokens=10, outcome="cache_hit"),
        ]
        records = [
            _record("none", none_events, [0, 0, 0, 0, 0, 0, 0]),
            _record("adaptive", adaptive_events, [0, 0, 0, 1, 0, 0, 0]),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "native_manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 9,
                        "mode": "smoke",
                        "plan_sha256": validator.campaign.sha256(validator.PLAN_PATH),
                    }
                )
            )
            (root / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in records)
            )
            result = validator.validate_run(root, plan)
        self.assertTrue(result["valid"], result)
        self.assertEqual(result["decision"], "SMOKE_PASS_NATIVE_FOREGROUND")
        adaptive_events[2]["outcome"] = "native_compaction_requested"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "native_manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 9,
                        "mode": "smoke",
                        "plan_sha256": validator.campaign.sha256(validator.PLAN_PATH),
                    }
                )
            )
            (root / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in records)
            )
            result = validator.validate_run(root, plan)
        self.assertFalse(result["valid"])
        self.assertTrue(any("requested-only" in error for error in result["errors"]))

    def test_zero_cost_local_economic_reject_is_not_a_provider_event(self):
        plan = json.loads((HERE / "preregistration.native.json").read_text())
        none_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
        ] + [
            _event(
                input_tokens=120,
                output_tokens=10,
                outcome="cache_hit",
                cache_read=10 if index == 0 else 0,
            )
            for index in range(5)
        ]
        adaptive_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
            _event(input_tokens=60, output_tokens=10, outcome="native_compaction_observed", cache_read=10),
        ] + [_event(input_tokens=20, output_tokens=10, outcome="cache_hit") for _ in range(4)]
        records = [
            _record("none", none_events, [0] * 7),
            _record("adaptive", adaptive_events, [0, 0, 0, 1, 0, 0, 0]),
        ]
        local = _event(input_tokens=0, output_tokens=0, outcome="economic_reject")
        local["event_kind"] = "checkpoint"
        local["counting_method"] = "usage_unavailable; background_operation"
        records[1]["provider_metrics"]["events"].append(local)
        records[1]["provider_metrics"]["foreground_event_count"] = len(adaptive_events) - 1
        records[1]["provider_metrics"]["background_event_count"] = 1
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "native_manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 9,
                        "mode": "smoke",
                        "plan_sha256": validator.campaign.sha256(validator.PLAN_PATH),
                    }
                )
            )
            (root / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in records)
            )
            result = validator.validate_run(root, plan)
        self.assertTrue(result["valid"], result)
        self.assertEqual(result["decision"], "SMOKE_PASS_NATIVE_FOREGROUND")

        # A nonzero checkpoint row is a provider/background event and must
        # remain fail-closed even if its outcome is economic_reject.
        bad = copy.deepcopy(local)
        bad["input_tokens"] = 1
        records[1]["provider_metrics"]["events"][-1] = bad
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "native_manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 9,
                        "mode": "smoke",
                        "plan_sha256": validator.campaign.sha256(validator.PLAN_PATH),
                    }
                )
            )
            (root / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in records)
            )
            result = validator.validate_run(root, plan)
        self.assertFalse(result["valid"])
        self.assertTrue(
            any("background/checkpoint provider event is forbidden" in error for error in result["errors"])
        )

    def test_schema9_uses_estimate_labels_and_nested_legacy_aliases(self):
        plan = json.loads((HERE / "preregistration.native.json").read_text())
        none_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
        ] + [
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit", cache_read=10)
            if index == 0
            else _event(input_tokens=120, output_tokens=10, outcome="cache_hit")
            for index in range(5)
        ]
        adaptive_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
            _event(input_tokens=60, output_tokens=10, outcome="native_compaction_observed", cache_read=10),
        ] + [_event(input_tokens=20, output_tokens=10, outcome="cache_hit") for _ in range(4)]
        records = [
            _record("none", none_events, [0] * 7),
            _record("adaptive", adaptive_events, [0, 0, 0, 1, 0, 0, 0]),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "native_manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 9,
                        "mode": "smoke",
                        "plan_sha256": validator.campaign.sha256(validator.PLAN_PATH),
                    }
                )
            )
            (root / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in records)
            )
            result = validator.validate_run(root, plan)
        self.assertTrue(result["valid"], result)
        self.assertIn("normalized API price-equivalent estimate", result["economic_meaning"])
        self.assertIn("legacy_compatibility_aliases", result["aggregate"])
        self.assertNotIn("charged_cost_nano_usd", result["aggregate"])
        self.assertNotIn("total_cost_with_overhead_nano_usd", result["aggregate"])
        self.assertIn(
            "charged_cost_nano_usd_none",
            result["aggregate"]["legacy_compatibility_aliases"],
        )

    def test_cache_ratio_reconciliation_is_fail_closed(self):
        plan = json.loads((HERE / "preregistration.native.json").read_text())
        none_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
        ] + [
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit", cache_read=10)
            if index == 0
            else _event(input_tokens=120, output_tokens=10, outcome="cache_hit")
            for index in range(5)
        ]
        adaptive_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
            _event(input_tokens=60, output_tokens=10, outcome="native_compaction_observed", cache_read=10),
        ] + [_event(input_tokens=20, output_tokens=10, outcome="cache_hit") for _ in range(4)]
        records = [
            _record("none", none_events, [0] * 7),
            _record("adaptive", adaptive_events, [0, 0, 0, 1, 0, 0, 0]),
        ]
        records[0]["provider_metrics"]["events"][0]["cache_hit_ratio"] = 0.99
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "native_manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 9,
                        "mode": "smoke",
                        "plan_sha256": validator.campaign.sha256(validator.PLAN_PATH),
                    }
                )
            )
            (root / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in records)
            )
            result = validator.validate_run(root, plan)
        self.assertFalse(result["valid"])
        self.assertTrue(any("cache-read to raw-input ratio drift" in error for error in result["errors"]))


if __name__ == "__main__":
    unittest.main()
