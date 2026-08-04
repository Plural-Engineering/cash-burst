from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import long_horizon_repeated as repeated


def _complete_block(schedule_block: dict, *, adaptive_cost: int = 800) -> dict:
    arms: dict[str, dict] = {}
    for policy in repeated.POLICIES:
        cost = adaptive_cost if policy == "adaptive" else 1000
        tokens = 80 if policy == "adaptive" else 100
        arms[policy] = {
            "block_id": schedule_block["block_id"],
            "policy": policy,
            "seed_label": schedule_block["seed_label"],
            "seed_wired": False,
            "status": "completed_official",
            "official_success": True,
            "task_selectors": schedule_block["task_selectors"],
            "task_scores": [
                {
                    "task_selector": selector,
                    "official_score": 1.0,
                    "official_success": True,
                }
                for selector in schedule_block["task_selectors"]
            ],
            "proof_gates": {
                gate: True for gate in repeated.REQUIRED_PROOF_GATES
            },
            "provider_metrics": {
                "charged_cost_nano_usd": cost,
                "raw_total_input_plus_output_tokens": tokens,
            },
        }
    return {
        "block_id": schedule_block["block_id"],
        "block_index": schedule_block["block_index"],
        "arm_order": schedule_block["arm_order"],
        "task_selectors": schedule_block["task_selectors"],
        "seed_label": schedule_block["seed_label"],
        "arms": arms,
    }


class RepeatedRegistrationTests(unittest.TestCase):
    def test_schedule_is_balanced_cyclic_and_seed_labels_are_not_claimed_wired(self):
        prereg, source_lock = repeated.load_registration()
        schedule = repeated.build_schedule(prereg, source_lock)
        self.assertEqual(len(schedule), 6)
        self.assertEqual(
            [block["arm_order"] for block in schedule],
            [
                ["none", "adaptive"],
                ["adaptive", "none"],
                ["none", "adaptive"],
                ["adaptive", "none"],
                ["none", "adaptive"],
                ["adaptive", "none"],
            ],
        )
        self.assertEqual(
            [block["task_selectors"][0] for block in schedule],
            [repeated.TASKS[0], repeated.TASKS[1], repeated.TASKS[2]] * 2,
        )
        for block in schedule:
            self.assertFalse(block["seed_wired"])
            self.assertEqual(
                block["plans"]["none"]["task_selectors"],
                block["plans"]["adaptive"]["task_selectors"],
            )
            self.assertEqual(
                block["plans"]["none"]["seed"], block["seed_label"]
            )


class RepeatedInferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prereg, self.source_lock = repeated.load_registration()
        self.schedule = repeated.build_schedule(self.prereg, self.source_lock)

    def test_exact_one_sided_tests_are_valid_at_four_pairs(self):
        sign = repeated.exact_one_sided_sign_test([-1.0] * 4)
        randomization = repeated.exact_one_sided_paired_randomization([-1.0] * 4)
        self.assertEqual(sign["p_value"], 1 / 16)
        self.assertEqual(randomization["p_value"], 1 / 16)
        self.assertTrue(sign["valid_for_90_percent"])
        self.assertTrue(randomization["valid_for_90_percent"])

    def test_four_pairs_are_provisional_until_the_fixed_six_block_schedule_finishes(self):
        blocks = [_complete_block(block) for block in self.schedule[:4]]
        aggregate = repeated.analyze(blocks, self.prereg, source_lock=self.source_lock)
        self.assertEqual(aggregate["complete_paired_blocks"], 4)
        self.assertTrue(aggregate["charged_cost_estimator"]["statistical_support"])
        self.assertEqual(aggregate["decision"], "INCONCLUSIVE_CONTINUE_TO_6")

    def test_failed_attempt_is_retained_and_not_cherry_picked(self):
        blocks = [_complete_block(block) for block in self.schedule]
        blocks[2]["arms"]["adaptive"]["status"] = "incomplete_exception"
        blocks[2]["arms"]["adaptive"]["proof_gates"] = {"exception": False}
        aggregate = repeated.analyze(blocks, self.prereg, source_lock=self.source_lock)
        self.assertEqual(aggregate["attempted_blocks"], 6)
        self.assertEqual(aggregate["complete_paired_blocks"], 5)
        self.assertIn("block-03", aggregate["incomplete_block_ids"])
        self.assertEqual(
            aggregate["decision"], "INCONCLUSIVE_INCOMPLETE_ATTEMPTS_NOT_CHERRY_PICKED"
        )


class RepeatedArtifactTests(unittest.TestCase):
    def test_finalize_missing_artifacts_is_network_free_and_retains_all_blocks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "results" / "artifact-only"
            output.mkdir(parents=True)
            with (
                mock.patch.object(repeated, "HERE", root),
                mock.patch.object(repeated, "PREREG", HERE / "preregistration.long_horizon_repeated.json"),
                mock.patch.object(repeated, "SOURCE_LOCK", HERE / "official_sources.lock.json"),
                mock.patch.object(
                    repeated.long_horizon.campaign,
                    "command",
                    side_effect=AssertionError("finalization must not execute commands"),
                ),
            ):
                aggregate = repeated.finalize("artifact-only")
            self.assertEqual(aggregate["finalization"]["network_calls"], 0)
            self.assertFalse(aggregate["finalization"]["reexecuted_arms"])
            self.assertEqual(aggregate["attempted_blocks"], 6)
            self.assertEqual(aggregate["complete_paired_blocks"], 0)
            self.assertEqual(len(aggregate["incomplete_block_ids"]), 6)
            self.assertEqual(json.loads((output / "aggregate.json").read_text())["run_id"], "artifact-only")


if __name__ == "__main__":
    unittest.main()
