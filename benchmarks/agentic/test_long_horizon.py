from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import long_horizon

sys.path.insert(0, str(long_horizon.ROOT / "adapters" / "bfcl"))
from adapters.bfcl.driver import ProgressHeartbeat


class LongHorizonRegistrationTests(unittest.TestCase):
    def test_v2_supersedes_immutable_v1_and_preserves_gates(self) -> None:
        prereg, source_lock = long_horizon.load_registration()
        self.assertEqual(prereg["schema_version"], 2)
        self.assertEqual(prereg["supersedes"], long_horizon.PREREG_V1.name)
        self.assertEqual(prereg["task_selectors"], list(long_horizon.TASKS))
        self.assertEqual(prereg["expected_turn_count"], 20)
        self.assertEqual(prereg["expected_boundary_count"], 19)
        self.assertEqual(prereg["idle_mechanism"]["cash_burst_ttl_seconds"], 3)
        self.assertFalse(prereg["idle_mechanism"]["natural_provider_ttl_claimed"])
        self.assertIn("sources", source_lock)

    def test_v2_plan_remains_one_matched_pair(self) -> None:
        prereg, source_lock = long_horizon.load_registration()
        plans = [
            long_horizon.build_plan(prereg, policy, source_lock)
            for policy in prereg["policies"]
        ]
        self.assertEqual([plan["policy"] for plan in plans], ["none", "adaptive"])
        self.assertEqual(
            plans[0]["task_selectors"],
            [
                "multi_turn_long_context/multi_turn_long_context_109",
                "multi_turn_long_context/multi_turn_long_context_110",
                "multi_turn_base/multi_turn_base_131",
            ],
        )


class ProgressHeartbeatTests(unittest.TestCase):
    def test_flushes_turn_and_outstanding_provider_events(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "progress.ndjson"
            heartbeat = ProgressHeartbeat(path, interval_seconds=0.01)
            heartbeat.emit("official_turn_started", global_turn=0)
            heartbeat.start_provider_call(
                task_selector="task/109", global_turn=0, step=0
            )
            time.sleep(0.03)
            heartbeat.finish_provider_call(
                task_selector="task/109",
                global_turn=0,
                step=0,
                outcome="success",
            )
            heartbeat.emit("official_turn_completed", global_turn=0)
            heartbeat.close()
            events = [json.loads(line) for line in path.read_text().splitlines()]
        names = [event["event"] for event in events]
        self.assertIn("official_turn_started", names)
        self.assertIn("provider_call_started", names)
        self.assertIn("provider_call_outstanding", names)
        self.assertIn("provider_call_finished", names)
        self.assertIn("official_turn_completed", names)

    def test_heartbeat_proof_requires_every_registered_turn(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            artifacts = Path(temporary)
            progress = artifacts / "progress.ndjson"
            progress.write_text(
                "\n".join(
                    json.dumps({"event": event, "global_turn": turn})
                    for event, turn in (
                        ("official_turn_started", 0),
                        ("provider_call_started", 0),
                        ("provider_call_finished", 0),
                        ("official_turn_completed", 0),
                    )
                )
                + "\n"
            )
            proof = long_horizon.heartbeat_proof(artifacts, expected_turns=2)
        self.assertFalse(proof["complete"])
        self.assertEqual(proof["global_turns"], [0])


class CompactionProofTests(unittest.TestCase):
    def test_null_or_non_numeric_upstream_status_fails_closed(self) -> None:
        metrics = {
            "events": [{"event_kind": "checkpoint", "outcome": "success"}]
        }
        for status in (None, "not-a-status"):
            with self.subTest(status=status):
                proof = long_horizon.compaction_proof(
                    metrics,
                    {
                        "ledger": {
                            "events": [
                                {
                                    "classification": "background_checkpoint",
                                    "upstream_path": "/responses/compact",
                                    "upstream_status": status,
                                }
                            ]
                        }
                    },
                )
                self.assertFalse(
                    proof["provider_observed_standalone_compaction"]
                )


class ArtifactFinalizationTests(unittest.TestCase):
    def test_finalize_rebuilds_without_executing_an_arm(self) -> None:
        prereg, _ = long_horizon.load_registration()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_id = "artifact-only"
            output = root / "results" / run_id
            for policy in prereg["policies"]:
                raw = output / "raw" / policy
                isolated = output / "isolated" / policy
                raw.mkdir(parents=True)
                isolated.mkdir(parents=True)
                (raw / "adapter_result.json").write_text(
                    json.dumps(
                        {
                            "official_success": True,
                            "provider_turn_count": 1,
                            "registered_turn_count": 20,
                            "task_scores": [
                                {"official_success": True} for _ in long_horizon.TASKS
                            ],
                        }
                    )
                )
                (raw / "provider-events.json").write_text(
                    json.dumps(
                        {
                            "complete_for_accounting": True,
                            "foreground_event_count": 1,
                            "charged_cost_nano_usd": 1,
                            "raw_total_input_plus_output_tokens": 1,
                            "events": [],
                        }
                    )
                )
                (raw / "provenance.json").write_text("{}")
                (raw / "progress.ndjson").write_text("")
                (isolated / "relay-ledger.json").write_text("{}")

            with (
                mock.patch.object(long_horizon, "ROOT", root),
                mock.patch.object(
                    long_horizon,
                    "shared_identity",
                    return_value={"binary_fresh": True},
                ),
                mock.patch.object(
                    long_horizon.campaign,
                    "source_proof",
                    return_value={"matches": True},
                ),
                mock.patch.object(
                    long_horizon.campaign,
                    "relay_proof",
                    return_value={"safe_for_outcomes": True, "ledger": {"events": []}},
                ),
                mock.patch.object(
                    long_horizon,
                    "heartbeat_proof",
                    return_value={"complete": True},
                ),
                mock.patch.object(
                    long_horizon,
                    "execute_arm",
                    side_effect=AssertionError("finalization must not execute an arm"),
                ),
            ):
                aggregate = long_horizon.finalize(run_id)

            self.assertEqual(aggregate["finalization"]["network_calls"], 0)
            self.assertFalse(aggregate["finalization"]["reexecuted_arms"])
            self.assertEqual(
                json.loads((output / "aggregate.json").read_text())["run_id"],
                run_id,
            )


if __name__ == "__main__":
    unittest.main()
