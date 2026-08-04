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


def _infra_arm(
    schedule_block: dict,
    policy: str,
    *,
    failure_class: str | None = None,
    cleanup: bool = True,
    process_isolation: bool = True,
) -> dict:
    adapter = {
        "status": "incomplete_infrastructure",
        "official_success": None,
    }
    record = {
        "block_id": schedule_block["block_id"],
        "block_index": schedule_block["block_index"],
        "arm_order": schedule_block["arm_order"],
        "task_selectors": schedule_block["task_selectors"],
        "seed_label": schedule_block["seed_label"],
        "seed_wired": False,
        "policy": policy,
        "status": "incomplete_infrastructure",
        "official_success": None,
        "adapter_result": adapter,
        "cleanup": {"complete": cleanup},
        "process_isolation": {"complete": process_isolation},
        "provider_metrics": {"accounting_failures": []},
    }
    if failure_class is not None:
        record["failure_class"] = failure_class
    return record


def _attempt(schedule_block: dict, index: int, arms: dict[str, dict]) -> dict:
    return {
        "block_id": schedule_block["block_id"],
        "block_index": schedule_block["block_index"],
        "arm_order": schedule_block["arm_order"],
        "task_selectors": schedule_block["task_selectors"],
        "seed_label": schedule_block["seed_label"],
        "seed_wired": False,
        "attempt_index": index,
        "attempt_id": f"{schedule_block['block_id']}.attempt-{index:02d}",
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

    def test_schema4_is_an_immutable_superseding_registration_with_sealed_attempts(self):
        prereg, _ = repeated.load_registration()
        legacy, _ = repeated.load_registration(repeated.LEGACY_PREREG)
        self.assertEqual(prereg["schema_version"], 4)
        self.assertEqual(prereg["supersedes"], repeated.LEGACY_PREREG.name)
        self.assertEqual(
            prereg["supersedes_sha256"], repeated._sha256(repeated.LEGACY_PREREG)
        )
        self.assertEqual(legacy["schema_version"], 3)
        self.assertEqual(prereg["max_paired_attempts_per_block"], 3)
        self.assertEqual(prereg["required_complete_blocks"], repeated.MAX_BLOCKS)
        self.assertEqual(
            prereg["analysis"]["required_complete_blocks"], repeated.MAX_BLOCKS
        )
        schedule = repeated.build_schedule(prereg, repeated.load_registration()[1])
        self.assertEqual(len(schedule[0]["attempts"]), 3)
        self.assertEqual(
            [item["attempt_id"] for item in schedule[0]["attempts"]],
            ["block-01.attempt-01", "block-01.attempt-02", "block-01.attempt-03"],
        )
        trajectories = {
            item["plans"][policy]["trajectory_id"]
            for item in schedule[0]["attempts"]
            for policy in repeated.POLICIES
        }
        self.assertEqual(len(trajectories), 6)

    def test_schema4_finalization_refuses_schema3_arm_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            block_root = root / "results" / "old-run" / "blocks" / "block-01"
            block_root.mkdir(parents=True)
            block = {
                "block_id": "block-01",
                "arms": {
                    "none": {
                        "identity": {
                            "preregistration_sha256": repeated._sha256(
                                repeated.LEGACY_PREREG
                            )
                        }
                    },
                    "adaptive": {
                        "identity": {
                            "preregistration_sha256": repeated._sha256(
                                repeated.LEGACY_PREREG
                            )
                        }
                    },
                },
            }
            (block_root / "block.json").write_text(json.dumps(block))
            with mock.patch.object(repeated, "HERE", root):
                with self.assertRaisesRegex(ValueError, "different registration"):
                    repeated.finalize("old-run")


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

    def test_four_of_six_favorable_pairs_cannot_support(self):
        blocks = [_complete_block(block) for block in self.schedule]
        for block in blocks[4:]:
            block["arms"]["adaptive"] = _infra_arm(
                self.schedule[block["block_index"]], "adaptive"
            )
        aggregate = repeated.analyze(
            blocks, self.prereg, source_lock=self.source_lock
        )
        self.assertEqual(aggregate["attempted_blocks"], repeated.MAX_BLOCKS)
        self.assertEqual(aggregate["complete_paired_blocks"], 4)
        self.assertTrue(aggregate["statistical_support_available"])
        self.assertTrue(aggregate["charged_cost_estimator"]["statistical_support"])
        self.assertEqual(
            aggregate["decision"], "INCONCLUSIVE_REQUIRED_COMPLETE_BLOCKS_NOT_MET"
        )

    def test_five_of_six_favorable_pairs_cannot_support(self):
        blocks = [_complete_block(block) for block in self.schedule]
        block = blocks[-1]
        block["arms"]["adaptive"] = _infra_arm(
            self.schedule[block["block_index"]], "adaptive"
        )
        aggregate = repeated.analyze(
            blocks, self.prereg, source_lock=self.source_lock
        )
        self.assertEqual(aggregate["attempted_blocks"], repeated.MAX_BLOCKS)
        self.assertEqual(aggregate["complete_paired_blocks"], 5)
        self.assertTrue(aggregate["statistical_support_available"])
        self.assertTrue(aggregate["raw_token_estimator"]["statistical_support"])
        self.assertEqual(
            aggregate["decision"], "INCONCLUSIVE_REQUIRED_COMPLETE_BLOCKS_NOT_MET"
        )

    def test_failed_attempt_is_retained_and_not_cherry_picked(self):
        blocks = [_complete_block(block) for block in self.schedule]
        blocks[2]["arms"]["adaptive"]["status"] = "incomplete_exception"
        blocks[2]["arms"]["adaptive"]["proof_gates"] = {"exception": False}
        aggregate = repeated.analyze(blocks, self.prereg, source_lock=self.source_lock)
        self.assertEqual(aggregate["attempted_blocks"], 6)
        self.assertEqual(aggregate["complete_paired_blocks"], 5)
        self.assertIn("block-03", aggregate["incomplete_block_ids"])
        self.assertEqual(
            aggregate["decision"], "INCONCLUSIVE_REQUIRED_COMPLETE_BLOCKS_NOT_MET"
        )


class RepeatedRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prereg, self.source_lock = repeated.load_registration()
        self.schedule = repeated.build_schedule(self.prereg, self.source_lock)
        self.block = self.schedule[0]

    def _complete_pair(self, index: int) -> dict:
        complete = _complete_block(self.block)["arms"]
        return _attempt(self.block, index, complete)

    def test_only_a_whole_pair_provider_infrastructure_failure_is_retryable(self):
        attempt = _attempt(
            self.block,
            1,
            {policy: _infra_arm(self.block, policy) for policy in repeated.POLICIES},
        )
        eligibility = repeated.pair_retry_eligibility(attempt, self.block)
        self.assertTrue(eligibility["eligible"])
        wrapper = {
            **{key: self.block[key] for key in ("block_id", "block_index", "arm_order", "task_selectors", "seed_label", "seed_wired")},
            "attempts": [attempt, self._complete_pair(2)],
        }
        aggregate = repeated.analyze(
            [wrapper], self.prereg, source_lock=self.source_lock
        )
        self.assertEqual(aggregate["complete_paired_blocks"], 1)
        self.assertEqual(aggregate["pair_details"][0]["block_id"], "block-01")

    def test_quality_safety_and_accounting_failures_cannot_be_retried(self):
        for failure_class in ("quality", "source", "accounting", "ambiguous"):
            with self.subTest(failure_class=failure_class):
                attempt = _attempt(
                    self.block,
                    1,
                    {
                        "none": _infra_arm(
                            self.block, "none", failure_class=failure_class
                        ),
                        "adaptive": _infra_arm(self.block, "adaptive"),
                    },
                )
                self.assertFalse(
                    repeated.pair_retry_eligibility(attempt, self.block)["eligible"]
                )
                wrapper = {
                    **{key: self.block[key] for key in ("block_id", "block_index", "arm_order", "task_selectors", "seed_label", "seed_wired")},
                    "attempts": [attempt, self._complete_pair(2)],
                }
                aggregate = repeated.analyze(
                    [wrapper], self.prereg, source_lock=self.source_lock
                )
                self.assertEqual(aggregate["complete_paired_blocks"], 0)
                self.assertIn("retried after an ineligible", " ".join(aggregate["pair_errors"]))
        accounting = _attempt(
            self.block,
            1,
            {
                "none": _infra_arm(self.block, "none"),
                "adaptive": _infra_arm(self.block, "adaptive"),
            },
        )
        accounting["arms"]["none"]["provider_metrics"]["accounting_failures"] = [
            "missing usage"
        ]
        self.assertFalse(
            repeated.pair_retry_eligibility(accounting, self.block)["eligible"]
        )
        source = _attempt(
            self.block,
            1,
            {
                "none": _infra_arm(self.block, "none"),
                "adaptive": _infra_arm(self.block, "adaptive"),
            },
        )
        source["arms"]["none"]["source_proof"] = {"matches": False}
        self.assertFalse(repeated.pair_retry_eligibility(source, self.block)["eligible"])
        source["arms"]["none"]["source_proof"] = {
            "matches": False,
            "resolved_revision": None,
            "error": "provenance was not produced before transport failure",
        }
        self.assertTrue(repeated.pair_retry_eligibility(source, self.block)["eligible"])

    def test_cleanup_or_process_failure_is_not_retryable(self):
        for field in ("cleanup", "process_isolation"):
            arm = _infra_arm(self.block, "none", **{field: False})
            attempt = _attempt(
                self.block,
                1,
                {"none": arm, "adaptive": _infra_arm(self.block, "adaptive")},
            )
            self.assertFalse(
                repeated.pair_retry_eligibility(attempt, self.block)["eligible"]
            )

    def test_retry_exhaustion_retains_all_attempts_without_selection(self):
        attempts = [
            _attempt(
                self.block,
                index,
                {policy: _infra_arm(self.block, policy) for policy in repeated.POLICIES},
            )
            for index in (1, 2, 3)
        ]
        wrapper = {
            **{key: self.block[key] for key in ("block_id", "block_index", "arm_order", "task_selectors", "seed_label", "seed_wired")},
            "attempts": attempts,
        }
        aggregate = repeated.analyze(
            [wrapper], self.prereg, source_lock=self.source_lock
        )
        self.assertEqual(aggregate["complete_paired_blocks"], 0)
        selected, errors, retained = repeated._select_first_complete_attempt(
            wrapper, self.block, max_attempts=3
        )
        self.assertIsNone(selected)
        self.assertEqual(errors, [])
        self.assertEqual(len(retained), 3)

    def test_first_complete_pair_is_deterministically_selected(self):
        wrapper = {
            **{key: self.block[key] for key in ("block_id", "block_index", "arm_order", "task_selectors", "seed_label", "seed_wired")},
            "attempts": [self._complete_pair(1), self._complete_pair(2)],
        }
        selected, errors, retained = repeated._select_first_complete_attempt(
            wrapper, self.block, max_attempts=3
        )
        self.assertEqual(selected["attempt_id"], "block-01.attempt-01")
        self.assertEqual(len(retained), 2)
        self.assertTrue(any("after the first complete pair" in error for error in errors))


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
