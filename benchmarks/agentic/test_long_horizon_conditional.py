from __future__ import annotations

import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = __import__("pathlib").Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import long_horizon_conditional as conditional


def _arm(block: dict, policy: str, *, safe: bool, cost: int, tokens: int) -> dict:
    plan = next(item for item in block["attempts"][0]["plans"].values() if item["policy"] == policy)
    events = [
        {
            "event_kind": "request",
            "outcome": "success",
            "charged_cost_nano_usd": cost,
        }
    ]
    compaction = {
        "provider_observed_standalone_compaction": False,
        "later_rewrite_shrank": False,
    }
    if safe and policy == "adaptive":
        events.append(
            {
                "event_kind": "checkpoint",
                "outcome": "success",
                "charged_cost_nano_usd": 0,
            }
        )
        compaction = {
            "provider_observed_standalone_compaction": True,
            "later_rewrite_shrank": True,
        }
    if not safe and policy == "adaptive":
        events.append(
            {
                "event_kind": "checkpoint",
                "outcome": conditional.SENSITIVE_SKIP,
                "charged_cost_nano_usd": 0,
            }
        )
    turns = plan["expected_turn_count"]
    metrics = {
        "complete_for_accounting": True,
        "foreground_event_count": turns,
        "charged_cost_nano_usd": cost,
        "raw_total_input_plus_output_tokens": tokens,
        "events": events,
    }
    record = {
        **plan,
        "status": "completed_official",
        "official_success": True,
        "task_scores": [
            {
                "task_selector": selector,
                "official_score": 1.0,
                "official_success": True,
            }
            for selector in block["task_selectors"]
        ],
        "adapter_result": {
            "provider_turn_count": turns,
            "registered_turn_count": turns,
        },
        "source_proof": {"matches": True},
        "provider_metrics": metrics,
        "cleanup": {"complete": True},
        "process_isolation": {"complete": True},
        "relay_proof": {"safe_for_outcomes": True, "ledger": {"events": []}},
        "heartbeat_proof": {"complete": True},
        "compaction_proof": compaction,
    }
    conditional.classify_arm(record, plan)
    return record


def _block(schedule_block: dict) -> dict:
    safe = schedule_block["scenario"] == "safe"
    arms = {
        "none": _arm(schedule_block, "none", safe=safe, cost=1000, tokens=100),
        "adaptive": _arm(
            schedule_block,
            "adaptive",
            safe=safe,
            cost=900 if safe else 1000,
            tokens=90 if safe else 100,
        ),
    }
    return {
        key: schedule_block[key]
        for key in (
            "block_id",
            "block_index",
            "scenario",
            "task_selectors",
            "arm_order",
            "seed_label",
            "seed_wired",
        )
    } | {"arms": arms, "status": "complete_pair"}


def _incomplete_attempt(schedule_block: dict, attempt_index: int, *, retryable: bool) -> dict:
    attempt = schedule_block["attempts"][attempt_index - 1]
    arms = {}
    for policy in conditional.POLICIES:
        plan = attempt["plans"][policy]
        arm = {
            **plan,
            "status": "incomplete_infrastructure",
            "official_success": None,
            "adapter_result": {
                "status": "incomplete_infrastructure",
                "official_success": None,
            },
            "cleanup": {"complete": True},
            "process_isolation": {"complete": True},
        }
        if not retryable and policy == "none":
            arm.update(
                {
                    "status": "completed_official",
                    "official_success": True,
                }
            )
        if not retryable and policy == "adaptive":
            arm["provider_metrics"] = {"accounting_failures": ["test failure"]}
        arms[policy] = arm
    result = {
        **{
            key: schedule_block[key]
            for key in (
                "block_id",
                "block_index",
                "scenario",
                "task_selectors",
                "arm_order",
                "seed_label",
                "seed_wired",
            )
        },
        "attempt_index": attempt_index,
        "attempt_id": attempt["attempt_id"],
        "arms": arms,
        "status": "incomplete_pair",
    }
    result["retry_eligibility"] = conditional.pair_retry_eligibility(result)
    return result


def _incomplete_block(schedule_block: dict, *, retryable: bool, attempts: int = 1) -> dict:
    persisted = [
        _incomplete_attempt(schedule_block, index, retryable=retryable)
        for index in range(1, attempts + 1)
    ]
    return {
        key: schedule_block[key]
        for key in (
            "block_id",
            "block_index",
            "scenario",
            "task_selectors",
            "arm_order",
            "seed_label",
            "seed_wired",
        )
    } | {
        "status": "incomplete_pair",
        "attempts": persisted,
    }


class ConditionalRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prereg, self.source_lock = conditional.load_registration()
        self.schedule = conditional.build_schedule(self.prereg, self.source_lock)

    def test_new_schema_is_immutable_and_schedule_has_safe_and_sensitive_order_controls(self):
        self.assertEqual(self.prereg["schema_version"], 5)
        self.assertEqual(self.prereg["supersedes"], conditional.SUPERSEDED_PREREG.name)
        self.assertEqual(
            self.prereg["supersedes_sha256"], conditional._sha256(conditional.SUPERSEDED_PREREG)
        )
        self.assertEqual([item["scenario"] for item in self.schedule], ["safe"] * 4 + ["sensitive"] * 2)
        self.assertEqual(
            [item["arm_order"] for item in self.schedule],
            [
                ["none", "adaptive"],
                ["adaptive", "none"],
                ["none", "adaptive"],
                ["adaptive", "none"],
                ["none", "adaptive"],
                ["adaptive", "none"],
            ],
        )
        self.assertEqual(self.schedule[0]["task_selectors"], self.schedule[2]["task_selectors"])
        self.assertNotEqual(self.schedule[0]["task_selectors"], self.schedule[1]["task_selectors"])
        self.assertEqual(self.schedule[4]["task_selectors"], self.schedule[5]["task_selectors"])
        self.assertTrue(all(len(item["attempts"]) == 3 for item in self.schedule))


class ConditionalAnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prereg, self.source_lock = conditional.load_registration()
        self.schedule = conditional.build_schedule(self.prereg, self.source_lock)

    def test_conditional_support_requires_safe_compaction_and_sensitive_abstention(self):
        aggregate = conditional.analyze(
            [_block(item) for item in self.schedule], self.prereg, source_lock=self.source_lock
        )
        self.assertEqual(aggregate["complete_paired_blocks"], 6)
        self.assertTrue(aggregate["all_safe_pairs_compacted_and_saved"])
        self.assertTrue(aggregate["all_sensitive_pairs_abstained"])
        self.assertTrue(aggregate["aggregate_no_worse"])
        self.assertEqual(aggregate["decision"], "SUPPORTED_CONDITIONAL_COMPACTION")

    def test_sensitive_compaction_or_charge_is_rejected(self):
        blocks = [_block(item) for item in self.schedule]
        adaptive = blocks[4]["arms"]["adaptive"]
        adaptive["provider_metrics"]["events"].append(
            {"event_kind": "checkpoint", "outcome": "success", "charged_cost_nano_usd": 1}
        )
        aggregate = conditional.analyze(blocks, self.prereg, source_lock=self.source_lock)
        self.assertNotEqual(aggregate["decision"], "SUPPORTED_CONDITIONAL_COMPACTION")
        self.assertIn("sensitive-01", aggregate["incomplete_block_ids"])

    def test_unretryable_block_is_terminal_and_fail_closed(self):
        failed = _incomplete_block(self.schedule[0], retryable=False)
        aggregate = conditional.analyze([failed], self.prereg, source_lock=self.source_lock)
        self.assertEqual(aggregate["decision"], conditional.TERMINAL_UNRETRYABLE_DECISION)
        self.assertTrue(aggregate["execution_halted"])
        self.assertEqual(aggregate["terminal_block_id"], "safe-01")
        self.assertIn("not eligible", aggregate["terminal_reason"])

    def test_retry_budget_exhaustion_is_terminal_even_if_provider_errors_are_retryable(self):
        exhausted = _incomplete_block(self.schedule[0], retryable=True, attempts=3)
        aggregate = conditional.analyze([exhausted], self.prereg, source_lock=self.source_lock)
        self.assertEqual(aggregate["decision"], conditional.TERMINAL_UNRETRYABLE_DECISION)
        self.assertEqual(aggregate["terminal_block_id"], "safe-01")
        self.assertIn("retry budget exhausted", aggregate["terminal_reason"])


class ConditionalExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prereg, self.source_lock = conditional.load_registration()
        self.schedule = conditional.build_schedule(self.prereg, self.source_lock)

    def test_unretryable_block_stops_before_later_block_launch(self):
        calls: list[str] = []
        failed = _incomplete_block(self.schedule[0], retryable=False)

        def fake_execute_block(block: dict, **_: object) -> dict:
            calls.append(block["block_id"])
            return failed

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                mock.patch.object(conditional, "HERE", root),
                mock.patch.object(
                    conditional.long_horizon.campaign,
                    "binary_freshness",
                    return_value={"fresh": True},
                ),
                mock.patch.object(
                    conditional.long_horizon.campaign,
                    "process_snapshot",
                    return_value=[],
                ),
                mock.patch.object(conditional, "_execute_block", side_effect=fake_execute_block),
            ):
                aggregate = conditional.execute("terminal-stop-test")
            self.assertEqual(calls, ["safe-01"])
            self.assertEqual(aggregate["decision"], conditional.TERMINAL_UNRETRYABLE_DECISION)
            partial = json.loads(
                (root / "results" / "terminal-stop-test" / "aggregate.partial.json").read_text()
            )
            self.assertEqual(partial["terminal_block_id"], "safe-01")
            self.assertTrue(partial["execution_halted"])

    def test_complete_pairs_continue_through_registered_schedule(self):
        calls: list[str] = []

        def fake_execute_block(block: dict, **_: object) -> dict:
            calls.append(block["block_id"])
            return _block(block)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                mock.patch.object(conditional, "HERE", root),
                mock.patch.object(
                    conditional.long_horizon.campaign,
                    "binary_freshness",
                    return_value={"fresh": True},
                ),
                mock.patch.object(
                    conditional.long_horizon.campaign,
                    "process_snapshot",
                    return_value=[],
                ),
                mock.patch.object(conditional, "_execute_block", side_effect=fake_execute_block),
            ):
                aggregate = conditional.execute("continue-valid-test")
            self.assertEqual(calls, list(conditional.SAFE_BLOCKS + conditional.SENSITIVE_BLOCKS))
            self.assertEqual(aggregate["decision"], "SUPPORTED_CONDITIONAL_COMPACTION")

    def test_retryable_pair_is_replaced_at_most_registered_limit(self):
        calls: list[int] = []

        def fake_execute_pair(block: dict, attempt: dict, **_: object) -> dict:
            calls.append(attempt["attempt_index"])
            return _incomplete_attempt(block, attempt["attempt_index"], retryable=True)

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(conditional, "_execute_pair_attempt", side_effect=fake_execute_pair):
                result = conditional._execute_block(
                    self.schedule[0],
                    output=Path(directory),
                    prereg=self.prereg,
                    source_lock=self.source_lock,
                    process_baseline=[],
                )
        self.assertEqual(calls, [1, 2, 3])
        self.assertEqual(len(result["attempts"]), conditional.MAX_PAIRED_ATTEMPTS)
        self.assertEqual(result["status"], "incomplete_pair")


class ConditionalRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        prereg, source_lock = conditional.load_registration()
        self.block = conditional.build_schedule(prereg, source_lock)[0]

    def test_retry_requires_both_arms_to_be_incomplete_infrastructure(self):
        arms = {}
        for policy in conditional.POLICIES:
            arms[policy] = {
                **self.block["attempts"][0]["plans"][policy],
                "status": "incomplete_infrastructure",
                "official_success": None,
                "adapter_result": {
                    "status": "incomplete_infrastructure",
                    "official_success": None,
                },
                "cleanup": {"complete": True},
                "process_isolation": {"complete": True},
            }
        eligibility = conditional.pair_retry_eligibility({"arms": arms})
        self.assertTrue(eligibility["eligible"])
        arms["adaptive"]["cleanup"] = {"complete": False}
        self.assertFalse(conditional.pair_retry_eligibility({"arms": arms})["eligible"])


if __name__ == "__main__":
    unittest.main()
