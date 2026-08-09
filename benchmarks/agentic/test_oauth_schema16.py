from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import oauth_standalone_schema16_campaign as campaign_cli
import oauth_standalone_schema16_validate as implementation
import relay
import run as campaign
import test_oauth_schema15 as schema15_fixtures


PLAN = json.loads((HERE / "preregistration.oauth.schema16.json").read_text())
SOURCE_LOCK = json.loads((HERE / "official_sources.lock.json").read_text())
SUITE = PLAN["suites"][0]


def no_marker_record(repeat: int, policy: str, *, savings: bool = True) -> dict:
    """Adapt the established accounting fixture without reusing any outcomes."""

    record = json.loads(
        json.dumps(schema15_fixtures.synthetic_record(repeat, policy, savings=savings))
    )
    record["campaign_schema_version"] = 16
    ledger = record["relay_proof"]["ledger"]
    ledger.update(
        {
            "marker_phase_mode": "none",
            "no_marker_passthrough": True,
            "control_marker_semantics": "no_marker_byte_preserving_passthrough",
            "rewrite_field": None,
            "control_marker_location": None,
            "control_marker_phase": "none",
            "control_marker_token_length_method": None,
        }
    )
    record["relay_proof"].update(
        {
            "stable_prompt_proof": True,
            "control_marker_absent_verified": True,
            "no_marker_passthrough_verified": True,
            "prompt_cache_key_stable": True,
        }
    )
    for index, event in enumerate(ledger["events"]):
        event.update(
            {
                "control_marker_applied": False,
                "rewritten": False,
                "request_semantics_preserved": True,
                "prompt_cache_key_rewritten": False,
                "control_marker_phase": "none",
                "control_marker_changed": False,
                "control_marker_digest": None,
                "control_marker_location": None,
                "control_marker_byte_length": None,
                "control_marker_token_length": None,
                "control_marker_token_length_method": None,
                "request_bytes": 100 + index,
                "forwarded_request_bytes": 100 + index,
                "task_payload_digest": f"task-{index}",
                "tool_relationship_digest": f"tools-{index}",
            }
        )
        event["cache_control_proof"] = {
            "available": True,
            "prompt_cache_key_present": True,
            "prompt_cache_key_digest": event["prompt_cache_key_digest"],
            "prompt_cache_options_mode": None,
            "prompt_cache_options_ttl": None,
            "prompt_cache_breakpoint_count": 0,
            "control_marker_present": False,
            "control_marker_digest": None,
            "control_marker_location": None,
            "control_marker_byte_length": None,
            "control_marker_token_length": None,
            "control_marker_token_length_method": None,
            "suffix_marker_present": False,
        }
    return record


def validate_records(records: list[dict], mode: str) -> dict:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "oauth_manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 16,
                    "mode": mode,
                    "plan_sha256": campaign.sha256(
                        HERE / "preregistration.oauth.schema16.json"
                    ),
                }
            )
        )
        (root / "trajectories.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records)
        )
        implementation.PLAN_PATH = HERE / "preregistration.oauth.schema16.json"
        implementation.SCHEMA = 16
        implementation.SUITE = SUITE["name"]
        return implementation.validate_run(root)


def request_body(key: str = "stable-key") -> bytes:
    return json.dumps(
        {
            "model": "gpt-5.6-terra",
            "prompt_cache_key": key,
            "instructions": "Preserve these original instructions.",
            "input": [{"role": "user", "content": "Call the registered tool."}],
            "tools": [{"type": "function", "name": "registered_tool"}],
        },
        separators=(",", ":"),
    ).encode()


class Schema16NoMarkerTests(unittest.TestCase):
    def test_registration_is_immutable_no_marker_temporal_successor(self):
        campaign.verify_registration(PLAN, SOURCE_LOCK)
        self.assertEqual(PLAN["schema_version"], 16)
        self.assertFalse(PLAN["supersedes"]["outcomes_reused"])
        self.assertEqual(PLAN["controlled_cache_burst"]["marker_phase_mode"], "none")
        self.assertEqual(PLAN["idle_mechanism"]["boundary_wait_seconds"], [3610, 20, 20, 20, 20, 20])
        self.assertEqual(PLAN["model"], "gpt-5.6-terra")
        self.assertEqual(PLAN["standalone_compaction"]["request_path"], "/responses/compact")
        invalid = json.loads(json.dumps(PLAN))
        invalid["controlled_cache_burst"]["marker_phase_mode"] = "stable"
        with self.assertRaisesRegex(ValueError, "no-marker relay"):
            campaign.verify_registration(invalid, SOURCE_LOCK)

    def test_no_marker_classifier_forwards_exact_bytes_and_rejects_marker(self):
        classifier = relay.Classifier(
            idle_seconds=3600, policy="adaptive", marker_phase_mode="none"
        )
        body = request_body()
        initial = classifier.classify(body, now=100)
        self.assertEqual(initial.forwarded_body, body)
        self.assertFalse(initial.rewritten)
        self.assertFalse(initial.control_marker_applied)
        self.assertTrue(initial.request_semantics_preserved)
        self.assertEqual(initial.control_marker_phase, "none")
        self.assertIsNone(initial.control_marker_digest)
        self.assertFalse(relay.cache_control_proof(initial.forwarded_body)["control_marker_present"])
        classifier.complete(initial, now=100)
        compact_body = request_body()
        checkpoint = classifier.classify(
            compact_body, now=3705, background_checkpoint=True
        )
        self.assertEqual(checkpoint.forwarded_body, compact_body)
        self.assertFalse(checkpoint.control_marker_applied)
        self.assertEqual(checkpoint.control_marker_phase, "none")
        classifier.signal_idle_boundary(1)
        resumed_body = request_body()
        resumed = classifier.classify(resumed_body, now=3710)
        self.assertEqual(resumed.forwarded_body, resumed_body)
        self.assertFalse(resumed.rewritten)
        marked = relay.apply_control_marker(body, "a" * 48)
        with self.assertRaisesRegex(relay.RelaySafetyError, "no-marker mode"):
            relay.Classifier(
                idle_seconds=3600, policy="adaptive", marker_phase_mode="none"
            ).classify(marked, now=100)

    def test_no_marker_ledger_proof_is_safe_without_marker_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "relay-ledger.json"
            classifier = relay.Classifier(
                idle_seconds=3600, policy="adaptive", marker_phase_mode="none"
            )
            ledger = relay.Ledger(
                path,
                policy="adaptive",
                idle_seconds=3600,
                upstream_origin="https://chatgpt.com/backend-api/codex",
                marker_phase_mode="none",
            )
            initial = classifier.classify(request_body(), now=100)
            first = ledger.begin(initial, len(request_body()))
            ledger.finish(first, 200)
            classifier.complete(initial, now=100)
            classifier.signal_idle_boundary(1)
            ledger.boundary(1)
            resumed = classifier.classify(request_body(), now=3710)
            second = ledger.begin(resumed, len(request_body()))
            ledger.finish(second, 200)
            classifier.complete(resumed, now=3710)
            proof = campaign.relay_proof(
                path,
                expected_sessions=1,
                metrics_value={
                    "events": [
                        {
                            "event_kind": "request",
                            "outcome": "success",
                            "cache_read_tokens": 0,
                            "cache_write_tokens": 0,
                        },
                        {
                            "event_kind": "request",
                            "outcome": "success",
                            "cache_read_tokens": 0,
                            "cache_write_tokens": 0,
                        },
                    ]
                },
            )
        self.assertTrue(proof["safe_for_outcomes"], proof)
        self.assertTrue(proof["control_marker_absent_verified"])
        self.assertTrue(proof["no_marker_passthrough_verified"])
        self.assertTrue(proof["stable_prompt_proof"])

    def test_valid_smoke_pair_requires_no_marker_proof_and_savings(self):
        records = [no_marker_record(0, "none"), no_marker_record(0, "adaptive")]
        result = validate_records(records, "smoke")
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["decision"], "SMOKE_PASS_OAUTH_STANDALONE")

    def test_runner_analysis_keeps_savings_as_an_outcome_gate(self):
        records = [
            no_marker_record(repeat, policy)
            for repeat in range(3)
            for policy in ("none", "adaptive")
        ]
        aggregate = campaign.analyze(records, PLAN, full_campaign=True)
        comparison = aggregate["comparisons"][0]
        self.assertEqual(comparison["lower_raw_token_pairs"], 3)
        self.assertEqual(comparison["lower_total_estimate_pairs"], 3)
        self.assertEqual(
            comparison["support"], "SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT"
        )

    def test_validator_rejects_any_marker_or_request_mutation(self):
        records = [no_marker_record(0, "none"), no_marker_record(0, "adaptive")]
        marker = records[0]["relay_proof"]["ledger"]["events"][0]
        marker["cache_control_proof"]["control_marker_present"] = True
        result = validate_records(records, "smoke")
        self.assertFalse(result["valid"])
        self.assertTrue(
            any("contains a control marker" in error for error in result["errors"]),
            result["errors"],
        )
        records = [no_marker_record(0, "none"), no_marker_record(0, "adaptive")]
        mutated = records[1]["relay_proof"]["ledger"]["events"][0]
        mutated["forwarded_request_bytes"] += 1
        result = validate_records(records, "smoke")
        self.assertFalse(result["valid"])
        self.assertTrue(
            any("byte length" in error for error in result["errors"]), result["errors"]
        )

    def test_schema16_extension_merges_only_its_passing_smoke_pair(self):
        smoke = [no_marker_record(0, policy) for policy in ("none", "adaptive")]
        extension = [
            no_marker_record(repeat, policy)
            for repeat in (1, 2)
            for policy in ("none", "adaptive")
        ]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            smoke_root = root / "smoke"
            output = root / "extension"
            smoke_root.mkdir()
            output.mkdir()
            (smoke_root / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in smoke)
            )
            (output / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in extension)
            )
            campaign_cli.merge_passing_smoke_pair(smoke_root, output)
            merged = [
                json.loads(line)
                for line in (output / "trajectories.jsonl").read_text().splitlines()
            ]
        result = validate_records(merged, "extension")
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["decision"], "SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT")
        self.assertEqual(
            {record["trajectory_id"] for record in merged},
            implementation.expected_trajectory_ids(PLAN, "extension"),
        )


if __name__ == "__main__":
    unittest.main()
