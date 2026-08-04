from __future__ import annotations

import sys
import unittest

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
    } | {"arms": arms}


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
