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


def _event(*, input_tokens: int, output_tokens: int, outcome: str, cache_read: int = 0) -> dict:
    event = {
        "provider": "OpenAiResponses",
        "model": "gpt-5.6-terra",
        "event_kind": "request",
        "outcome": outcome,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": 0,
        "counting_method": "provider_reported_usage",
    }
    event["charged_cost_nano_usd"] = campaign.event_cost_nano_usd(
        event,
        {
            "openai:gpt-5.6-terra": {
                "input": 2500,
                "output": 15000,
                "cache_read": 250,
                "cache_write": 3125,
                "input_includes_cache_subsets": True,
            }
        },
    )
    return event


def _record(policy: str, events: list[dict], relay_items: list[int]) -> dict:
    trajectory = f"bfcl_v4_multi_turn_long_context.r0.forced_cache_burst.{policy}"
    relay_events = [
        {
            "classification": "foreground_initial" if index == 0 else "foreground_resume_before_idle",
            "upstream_path": "/responses",
            "native_compaction_items_in_request": relay_items[index],
            "complete": True,
            "upstream_status": 200,
        }
        for index in range(len(events))
    ]
    ledger = {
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
        "raw_total_input_plus_output_tokens": sum(
            event["input_tokens"] + event["output_tokens"] for event in events
        ),
        "charged_cost_nano_usd": sum(event["charged_cost_nano_usd"] for event in events),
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
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
            _event(input_tokens=120, output_tokens=10, outcome="cache_hit"),
        ]
        adaptive_events = [
            _event(input_tokens=100, output_tokens=10, outcome="cache_hit", cache_read=50),
            _event(input_tokens=120, output_tokens=10, outcome="verified_cache_burst"),
            _event(input_tokens=60, output_tokens=10, outcome="native_compaction_observed"),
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


if __name__ == "__main__":
    unittest.main()
