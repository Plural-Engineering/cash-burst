from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import long_horizon_fixed_n as fixed  # noqa: E402


def _arm(block: dict, policy: str, *, cost: int, tokens: int) -> dict:
    attempt = block["attempts"][0]
    plan = attempt["plans"][policy]
    scores = []
    if block["stratum"] == "browsergym":
        scores = [
            {
                "task": task,
                "official_reward": 1.0,
                "official_success": True,
                "steps": plan["task_steps"][task],
            }
            for task in plan["tasks"]
        ]
        gates = {name: True for name in ("official_tasks", "source", "metrics", "traffic_counted", "boundary_count", "heartbeat", "cleanup", "process_isolation", "relay")}
        return {
            **plan,
            "status": "completed_official",
            "official_success": True,
            "task_scores": scores,
            "identity": {"binary_fresh": True, "configuration_sha256": "fixture"},
            "provider_metrics": {"charged_cost_nano_usd": cost, "raw_total_input_plus_output_tokens": tokens, "complete_for_accounting": True, "foreground_event_count": plan["expected_turn_count"]},
            "adapter_result": {"provider_turn_count": plan["expected_turn_count"], "boundary_signal_count": plan["expected_boundary_count"]},
            "source_proof": {"matches": True},
            "heartbeat_proof": {"complete": True},
            "cleanup": {"complete": True},
            "process_isolation": {"complete": True},
            "relay_proof": {"safe_for_outcomes": True, "boundary_signal_count": plan["expected_boundary_count"]},
            "proof_gates": gates,
            "fixed_n_guard_gates": gates,
        }
    scores = [
        {"task_selector": selector, "official_score": 1.0, "official_success": True}
        for selector in block["task_selectors"]
    ]
    safe = block["stratum"] == "safe"
    sensitive = block["stratum"] == "sensitive"
    events = []
    compaction = {"provider_observed_standalone_compaction": safe and policy == "adaptive", "later_rewrite_shrank": safe and policy == "adaptive"}
    if sensitive and policy == "adaptive":
        events.append({"event_kind": "checkpoint", "outcome": fixed.conditional.SENSITIVE_SKIP, "charged_cost_nano_usd": 0})
    record = {
        **plan,
        "status": "completed_official",
        "official_success": True,
        "task_scores": scores,
        "identity": {"binary_fresh": True, "configuration_sha256": "fixture"},
        "provider_metrics": {"charged_cost_nano_usd": cost, "raw_total_input_plus_output_tokens": tokens, "complete_for_accounting": True, "foreground_event_count": plan["expected_turn_count"], "events": events},
        "adapter_result": {"provider_turn_count": plan["expected_turn_count"], "registered_turn_count": plan["expected_turn_count"]},
        "source_proof": {"matches": True},
        "heartbeat_proof": {"complete": True},
        "cleanup": {"complete": True},
        "process_isolation": {"complete": True},
        "relay_proof": {"safe_for_outcomes": True, "ledger": {"events": []}},
        "compaction_proof": compaction,
    }
    fixed.conditional.classify_arm(record, plan)
    return record


def _pair(block: dict, *, cost_ratio: float = 0.9, token_ratio: float = 0.8) -> dict:
    baseline_cost, baseline_tokens = 1000, 1000
    adaptive_cost = int(baseline_cost * cost_ratio)
    adaptive_tokens = int(baseline_tokens * token_ratio)
    attempt = block["attempts"][0]
    return {
        **{key: block[key] for key in ("block_id", "block_index", "stratum", "task_selectors", "arm_order", "seed_label", "seed_wired")},
        "status": "complete_pair",
        "plans": attempt["plans"],
        "arms": {
            "none": _arm(block, "none", cost=baseline_cost, tokens=baseline_tokens),
            "adaptive": _arm(block, "adaptive", cost=adaptive_cost, tokens=adaptive_tokens),
        },
        "attempts": [],
    }


class FixedNRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prereg, self.source_lock = fixed.load_registration()
        self.schedule = fixed.build_schedule(self.prereg, self.source_lock)

    def test_registration_hash_schedule_and_balanced_randomization(self) -> None:
        self.assertEqual(len(self.schedule), 24)
        self.assertEqual([item["block_id"] for item in self.schedule], list(fixed.ALL_BLOCKS))
        self.assertEqual([item["stratum"] for item in self.schedule], ["safe"] * 12 + ["sensitive"] * 6 + ["browsergym"] * 6)
        self.assertEqual(fixed._sha256(fixed.PREREG), self.prereg_hash())
        for stratum in fixed.STRATA:
            blocks = [item for item in self.schedule if item["stratum"] == stratum]
            self.assertEqual(sum(item["arm_order"] == ["none", "adaptive"] for item in blocks), len(blocks) // 2)
            self.assertEqual(sum(item["arm_order"] == ["adaptive", "none"] for item in blocks), len(blocks) // 2)
            self.assertTrue(all(len(item["attempts"]) == 3 for item in blocks))
        self.assertNotEqual([item["arm_order"] for item in self.schedule[:12]], [["none", "adaptive"], ["adaptive", "none"]] * 6)

    def prereg_hash(self) -> str:
        return fixed._sha256(fixed.PREREG)

    def test_tampered_registration_fails_closed(self) -> None:
        tampered = copy.deepcopy(self.prereg)
        tampered["blocks"][0]["arm_order"] = ["adaptive", "none"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tampered.json"
            path.write_text(json.dumps(tampered))
            with self.assertRaises(ValueError):
                fixed.load_registration(path)


class FixedNStatisticsTests(unittest.TestCase):
    def setUp(self) -> None:
        prereg, source_lock = fixed.load_registration()
        self.schedule = fixed.build_schedule(prereg, source_lock)

    def test_bootstrap_is_deterministic_and_preregistered(self) -> None:
        first = fixed._bootstrap_upper([-0.1, -0.2, -0.3], seed=17, replicates=200)
        second = fixed._bootstrap_upper([-0.1, -0.2, -0.3], seed=17, replicates=200)
        self.assertEqual(first, second)
        self.assertEqual(first["replicates"], 200)

    def test_fixed_n_support_requires_both_bootstrap_bounds_and_ratio_sums(self) -> None:
        pairs = [_pair(block) for block in self.schedule]
        aggregate = fixed.analyze(pairs)
        self.assertEqual(aggregate["complete_paired_blocks"], 24)
        self.assertTrue(aggregate["economics_gate"])
        self.assertTrue(aggregate["all_safe_pairs_compacted"])
        self.assertTrue(aggregate["all_sensitive_pairs_abstained"])
        self.assertTrue(aggregate["all_browsergym_pairs_quality_non_regressing"])
        self.assertEqual(aggregate["decision"], "SUPPORTED_FIXED_N")
        self.assertEqual(aggregate["bootstrap"]["charged_cost"]["replicates"], 20_000)

    def test_bad_safe_economics_rejects_even_with_exact_quality(self) -> None:
        pairs = [
            _pair(block, cost_ratio=1.2, token_ratio=1.2) if block["stratum"] == "safe" else _pair(block)
            for block in self.schedule
        ]
        aggregate = fixed.analyze(pairs)
        self.assertEqual(aggregate["decision"], "NOT_SUPPORTED_FIXED_N")
        self.assertFalse(aggregate["economics_gate"])

    def test_missing_block_is_inconclusive_not_supported(self) -> None:
        aggregate = fixed.analyze([_pair(block) for block in self.schedule[:-1]])
        self.assertEqual(aggregate["decision"], "INCONCLUSIVE_INCOMPLETE_FIXED_N")
        self.assertIn("browsergym-06", aggregate["incomplete_block_ids"])


class FixedNRetryAndResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        prereg, source_lock = fixed.load_registration()
        self.schedule = fixed.build_schedule(prereg, source_lock)

    def test_retry_requires_both_infrastructure_failures(self) -> None:
        block = self.schedule[0]
        attempt = {"arms": {}}
        for policy in fixed.POLICIES:
            attempt["arms"][policy] = {"adapter_result": {"status": "incomplete_infrastructure", "official_success": None}, "official_success": None, "cleanup": {"complete": True}, "process_isolation": {"complete": True}}
        self.assertTrue(fixed.pair_retry_eligibility(attempt)["eligible"])
        attempt["arms"]["adaptive"]["failure_class"] = "accounting"
        self.assertFalse(fixed.pair_retry_eligibility(attempt)["eligible"])
        self.assertEqual(block["block_id"], "safe-01")

    def test_unsealed_block_cannot_be_resumed_or_overwritten(self) -> None:
        block = self.schedule[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            block_root = root / "blocks" / block["block_id"]
            block_root.mkdir(parents=True)
            existing = {"block_id": block["block_id"], "registration_sha256": fixed._sha256(fixed.PREREG), "status": "in_progress", "attempts": [{"status": "incomplete_pair"}]}
            (block_root / "block.json").write_text(json.dumps(existing))
            with self.assertRaises(RuntimeError):
                fixed._execute_block(block, output=root, prereg=self._prereg(), source_lock=self._source_lock(), process_baseline=[] , existing=existing)

    def _prereg(self) -> dict:
        return fixed.load_registration()[0]

    def _source_lock(self) -> dict:
        return fixed.load_registration()[1]


if __name__ == "__main__":
    unittest.main()
