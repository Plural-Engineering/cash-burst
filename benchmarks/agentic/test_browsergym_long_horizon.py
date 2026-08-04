from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import browsergym_long_horizon as campaign
except ModuleNotFoundError:  # package-qualified unittest invocation
    from . import browsergym_long_horizon as campaign
from adapters.browsergym.protocol import (
    BROWSERGYM_COMMIT,
    LONG_HORIZON_BOUNDARY_COUNT,
    LONG_HORIZON_TASKS,
    LONG_HORIZON_TASK_STEPS,
    LONG_HORIZON_TOTAL_STEPS,
    MINIWOB_COMMIT,
    PLAYWRIGHT_VERSION,
    ProtocolError,
    verify_long_horizon_provenance,
)


class BrowserGymRegistrationTests(unittest.TestCase):
    def test_registration_and_source_lock_bind_exact_tasks(self) -> None:
        prereg, source_lock = campaign.load_registration()
        self.assertEqual(prereg["tasks"], list(LONG_HORIZON_TASKS))
        self.assertEqual(prereg["task_steps"], LONG_HORIZON_TASK_STEPS)
        self.assertEqual(prereg["expected_action_turn_count"], LONG_HORIZON_TOTAL_STEPS)
        self.assertEqual(prereg["expected_boundary_count"], LONG_HORIZON_BOUNDARY_COUNT)
        self.assertIn("sources", source_lock)
        for policy in prereg["policies"]:
            plan = campaign.build_plan(prereg, policy, source_lock)
            self.assertEqual(plan["suite"], "browsergym_miniwob_long_horizon")
            self.assertEqual(plan["revision"], BROWSERGYM_COMMIT)
            self.assertEqual(plan["secondary_revision"], MINIWOB_COMMIT)

    def test_provenance_rejects_wrong_count_or_hash(self) -> None:
        base = {
            "schema_version": 1,
            "browsergym": {
                "commit": BROWSERGYM_COMMIT,
                "remote": "https://github.com/ServiceNow/BrowserGym.git",
                "dirty": False,
            },
            "miniwob": {
                "commit": MINIWOB_COMMIT,
                "remote": "https://github.com/Farama-Foundation/miniwob-plusplus.git",
                "dirty": False,
            },
            "tasks": list(LONG_HORIZON_TASKS),
            "seed": 42,
            "python": "CPython 3.11.13",
            "packages": [
                "browsergym-core==0.9.0",
                "browsergym-miniwob==0.9.0",
                f"playwright=={PLAYWRIGHT_VERSION}",
            ],
            "playwright_browsers_path": "/isolated/playwright",
            "official_scorer": "BrowserGym MiniWoB++ environment reward",
            "registered_action_turn_count": LONG_HORIZON_TOTAL_STEPS,
            "registered_boundary_count": LONG_HORIZON_BOUNDARY_COUNT,
            "task_records": [
                {
                    "task": task,
                    "html_sha256": campaign.LONG_HORIZON_TASK_HTML_SHA256[task],
                    "expected_steps": LONG_HORIZON_TASK_STEPS[task],
                }
                for task in LONG_HORIZON_TASKS
            ],
        }
        self.assertEqual(verify_long_horizon_provenance(json.loads(json.dumps(base))), base)
        broken = json.loads(json.dumps(base))
        broken["task_records"][1]["html_sha256"] = "0" * 64
        with self.assertRaises(ProtocolError):
            verify_long_horizon_provenance(broken)


class BrowserGymProofTests(unittest.TestCase):
    @staticmethod
    def _paired_records() -> tuple[dict, dict]:
        prereg, _ = campaign.load_registration()
        identity = {"binary_fresh": True, "configuration_sha256": "same"}
        gates = {
            name: True
            for name in (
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
            )
        }
        scores = [
            {
                "task": task,
                "official_reward": 1.0,
                "official_success": True,
                "steps": prereg["task_steps"][task],
            }
            for task in prereg["tasks"]
        ]

        def record(policy: str, cost: int, tokens: int) -> dict:
            return {
                "policy": policy,
                "identity": identity,
                "task_scores": json.loads(json.dumps(scores)),
                "provider_metrics": {
                    "charged_cost_nano_usd": cost,
                    "raw_total_input_plus_output_tokens": tokens,
                    "foreground_event_count": LONG_HORIZON_TOTAL_STEPS,
                    "background_event_count": 1 if policy == "adaptive" else 0,
                },
                "proof_gates": dict(gates),
                "status": "completed_official",
            }

        return record("none", 200, 2000), record("adaptive", 100, 1500)

    def test_build_aggregate_returns_supported_pair_and_exact_vectors(self) -> None:
        prereg, _ = campaign.load_registration()
        none, adaptive = self._paired_records()
        aggregate = campaign.build_aggregate(prereg, "unit-pair", [none, adaptive])
        self.assertEqual(aggregate["decision"], "supported")
        self.assertTrue(aggregate["proof_gates_complete"])
        self.assertTrue(aggregate["identity_gate"])
        self.assertTrue(aggregate["quality_scores_equal"])
        self.assertEqual(
            aggregate["quality_score_vector"]["none"],
            aggregate["quality_score_vector"]["adaptive"],
        )
        self.assertTrue(all(aggregate["economics"].values()))

    def test_build_aggregate_fails_closed_on_reward_or_missing_gate(self) -> None:
        prereg, _ = campaign.load_registration()
        none, adaptive = self._paired_records()
        adaptive["task_scores"][0]["official_reward"] = 0.0
        aggregate = campaign.build_aggregate(prereg, "bad-reward", [none, adaptive])
        self.assertEqual(aggregate["decision"], "rejected_or_inconclusive")
        self.assertFalse(aggregate["quality_scores_equal"])

        none, adaptive = self._paired_records()
        del adaptive["proof_gates"]["cleanup"]
        aggregate = campaign.build_aggregate(prereg, "missing-gate", [none, adaptive])
        self.assertEqual(aggregate["decision"], "rejected_or_inconclusive")
        self.assertFalse(aggregate["proof_gates_complete"])

    def test_finalize_seals_aggregate_without_network_execution(self) -> None:
        prereg, _ = campaign.load_registration()
        none, adaptive = self._paired_records()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "results" / "artifact-only").mkdir(parents=True)
            with (
                patch.object(campaign, "ROOT", root),
                patch.object(
                    campaign,
                    "rebuild_arm_from_artifacts",
                    side_effect=[none, adaptive],
                ),
                patch.object(campaign.campaign, "provision") as provision,
                patch.object(campaign.campaign, "run_adapter") as run_adapter,
            ):
                aggregate = campaign.finalize("artifact-only")
            self.assertEqual(aggregate["finalization"]["network_calls"], 0)
            self.assertFalse(aggregate["finalization"]["reexecuted_arms"])
            self.assertEqual(aggregate["decision"], "supported")
            self.assertFalse(provision.called)
            self.assertFalse(run_adapter.called)
            self.assertEqual(
                json.loads(
                    (root / "results" / "artifact-only" / "aggregate.json").read_text()
                )["run_id"],
                "artifact-only",
            )

    def test_compaction_requires_successful_standalone_and_strict_rewrite(self) -> None:
        metrics = {
            "events": [
                {
                    "event_kind": "checkpoint",
                    "outcome": "success",
                },
                {
                    "event_kind": "request",
                    "forwarded_tokens": 100,
                    "uncompacted_tokens": 200,
                },
            ]
        }
        relay = {
            "ledger": {
                "events": [
                    {
                        "classification": "background_checkpoint",
                        "upstream_path": "/responses/compact",
                        "upstream_status": 200,
                    }
                ]
            }
        }
        proof = campaign.compaction_proof(metrics, relay)
        self.assertTrue(proof["provider_observed_standalone_compaction"])
        self.assertTrue(proof["later_rewrite_shrank"])

    def test_progress_proof_requires_all_seventeen_action_turns(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            events = []
            for index in range(LONG_HORIZON_TOTAL_STEPS):
                for name in (
                    "official_turn_started",
                    "provider_call_started",
                    "provider_call_finished",
                    "official_turn_completed",
                ):
                    event = {"event": name, "global_turn": index}
                    if name == "provider_call_finished":
                        event["outcome"] = "success"
                    events.append(event)
            (root / "progress.ndjson").write_text(
                "\n".join(json.dumps(item) for item in events) + "\n"
            )
            proof = campaign._progress_proof(root)
        self.assertTrue(proof["complete"])
        self.assertEqual(proof["official_turn_started_count"], LONG_HORIZON_TOTAL_STEPS)

    def test_run_adapter_uses_canonical_plan_turn_count_for_timeout(self) -> None:
        prereg, source_lock = campaign.load_registration()
        plan = campaign.build_plan(prereg, "adaptive", source_lock)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(
                campaign.campaign,
                "command",
                return_value={"returncode": 0},
            ) as command:
                result, execution = campaign.campaign.run_adapter(
                    plan,
                    endpoint="https://example.invalid",
                    artifact_dir=root / "artifacts",
                    runtime_dir=root / "runtime" / "session",
                    preregistration=prereg,
                    control_url="http://127.0.0.1:1",
                    control_secret="test-secret",
                )

        self.assertEqual(result["status"], "incomplete_missing_adapter_result")
        self.assertEqual(execution["returncode"], 0)
        self.assertEqual(command.call_args.kwargs["timeout"], 2960)

    def test_run_adapter_rejects_missing_or_invalid_plan_turn_count(self) -> None:
        prereg, source_lock = campaign.load_registration()
        plan = campaign.build_plan(prereg, "none", source_lock)
        plan["expected_turn_count"] = None
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(ValueError, "expected_turn_count"):
                campaign.campaign.run_adapter(
                    plan,
                    endpoint="https://example.invalid",
                    artifact_dir=root / "artifacts",
                    runtime_dir=root / "runtime" / "session",
                    preregistration=prereg,
                    control_url="http://127.0.0.1:1",
                    control_secret="test-secret",
                )


if __name__ == "__main__":
    unittest.main()
