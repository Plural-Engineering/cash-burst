from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import long_horizon_fixed_n_v3 as fixed  # noqa: E402


def _bfcl_arm(block: dict, policy: str, *, cost: int, tokens: int, mode: str | None = None) -> dict:
    plan = block["attempts"][0]["plans"][policy]
    scores = [{"task_selector": selector, "official_score": 1.0, "official_success": True} for selector in block["task_selectors"]]
    events: list[dict] = []
    ledger_events: list[dict] = []
    compaction_proof = {"provider_observed_standalone_compaction": False, "later_rewrite_shrank": False, "successful_checkpoint_count": 0}
    if mode == "compaction":
        events = [
            {"event_kind": "checkpoint", "outcome": "success", "charged_cost_nano_usd": 10},
            {"event_kind": "request", "forwarded_tokens": 40, "uncompacted_tokens": 100},
        ]
        ledger_events = [{"classification": "background_checkpoint", "upstream_path": "/responses/compact", "upstream_status": 200, "complete": True}]
        compaction_proof = {"provider_observed_standalone_compaction": True, "later_rewrite_shrank": True, "successful_checkpoint_count": 1}
    elif mode == "abstention":
        events = [{"event_kind": "checkpoint", "outcome": "economic_reject", "charged_cost_nano_usd": 0}]
    elif mode == "sensitive":
        events = [{"event_kind": "checkpoint", "outcome": fixed.conditional.SENSITIVE_SKIP, "charged_cost_nano_usd": 0}]
    gates = {
        "official_tasks": True,
        "source": True,
        "metrics": True,
        "traffic_counted": True,
        "cleanup": True,
        "process_isolation": True,
        "relay": True,
        "heartbeat": True,
        "no_early_exit": True,
        "provider_observed_standalone_compaction": mode == "compaction" or policy == "none",
        "scenario_safety": True,
    }
    return {
        **plan,
        "status": "completed_official",
        "official_success": True,
        "task_scores": scores,
        "identity": {"binary_fresh": True, "configuration_sha256": "fixture"},
        "provider_metrics": {
            "charged_cost_nano_usd": cost,
            "raw_total_input_plus_output_tokens": tokens,
            "complete_for_accounting": True,
            "foreground_event_count": plan["expected_turn_count"],
            "events": events,
        },
        "adapter_result": {"provider_turn_count": plan["expected_turn_count"], "registered_turn_count": plan["expected_turn_count"]},
        "source_proof": {"matches": True},
        "heartbeat_proof": {"complete": True},
        "cleanup": {"complete": True},
        "process_isolation": {"complete": True},
        "relay_proof": {"safe_for_outcomes": True, "unsafe_event_count": 0, "ledger": {"events": ledger_events}},
        "compaction_proof": compaction_proof,
        "proof_gates": gates,
    }


def _browser_arm(block: dict, policy: str, *, cost: int, tokens: int) -> dict:
    plan = block["attempts"][0]["plans"][policy]
    scores = [{"task": task, "official_reward": 1.0, "official_success": True, "steps": plan["task_steps"][task]} for task in plan["tasks"]]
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
        "relay_proof": {"safe_for_outcomes": True, "boundary_signal_count": plan["expected_boundary_count"], "ledger": {"events": []}},
        "proof_gates": gates,
        "fixed_n_guard_gates": gates,
    }


def _pair(block: dict, *, safe_mode: str = "compaction", cost_ratio: float = 0.9, token_ratio: float = 0.8) -> dict:
    attempt = block["attempts"][0]
    if block["stratum"] == "browsergym":
        arms = {"none": _browser_arm(block, "none", cost=1000, tokens=1000), "adaptive": _browser_arm(block, "adaptive", cost=int(1000 * cost_ratio), tokens=int(1000 * token_ratio))}
    elif block["stratum"] == "sensitive":
        arms = {"none": _bfcl_arm(block, "none", cost=1000, tokens=1000), "adaptive": _bfcl_arm(block, "adaptive", cost=int(1000 * cost_ratio), tokens=int(1000 * token_ratio), mode="sensitive")}
    else:
        arms = {"none": _bfcl_arm(block, "none", cost=1000, tokens=1000), "adaptive": _bfcl_arm(block, "adaptive", cost=int(1000 * cost_ratio), tokens=int(1000 * token_ratio), mode=safe_mode)}
    return {
        **{key: block[key] for key in ("block_id", "block_index", "stratum", "task_selectors", "arm_order", "seed_label", "seed_wired")},
        "status": "complete_pair",
        "plans": attempt["plans"],
        "arms": arms,
        "attempts": [],
    }


class FixedNRegistrationV3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.prereg, self.source_lock = fixed.load_registration()
        self.schedule = fixed.build_schedule(self.prereg, self.source_lock)

    def test_manifest_supersedes_v1_and_is_balanced(self) -> None:
        self.assertEqual(self.prereg["runtime_commit"], fixed.RUNTIME_COMMIT)
        self.assertEqual(self.prereg["registered_pair_attempt_count"], 72)
        self.assertEqual(self.prereg["registered_trajectory_count"], 144)
        self.assertEqual(self.prereg["supersedes"]["fixed_n_v1_sha256"], fixed.V1_PREREG_SHA256)
        self.assertEqual(len(self.schedule), 24)
        self.assertEqual([item["stratum"] for item in self.schedule], ["safe"] * 12 + ["sensitive"] * 6 + ["browsergym"] * 6)
        for stratum in fixed.STRATA:
            blocks = [item for item in self.schedule if item["stratum"] == stratum]
            self.assertEqual(sum(item["arm_order"] == ["none", "adaptive"] for item in blocks), len(blocks) // 2)
            self.assertEqual(sum(item["arm_order"] == ["adaptive", "none"] for item in blocks), len(blocks) // 2)
            self.assertTrue(all(len(item["attempts"]) == 3 for item in blocks))
        self.assertTrue(all(item["seed_wired"] is False for item in self.prereg["blocks"]))

    def test_tampered_runtime_provenance_fails_closed(self) -> None:
        tampered = copy.deepcopy(self.prereg)
        tampered["runtime_commit"] = "deadbeef"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tampered.json"
            path.write_text(json.dumps(tampered))
            with self.assertRaises(ValueError):
                fixed.load_registration(path)

    def test_runtime_head_mismatch_helper_fails_closed_without_git_mutation(self) -> None:
        with self.assertRaises(RuntimeError):
            fixed.validate_runtime_head("deadbeef")


class FixedNAdaptiveITTv3Tests(unittest.TestCase):
    def setUp(self) -> None:
        prereg, source_lock = fixed.load_registration()
        self.prereg = prereg
        self.schedule = fixed.build_schedule(prereg, source_lock)

    def _all_pairs(self, *, safe_mode: str = "compaction", cost_ratio: float = 0.9) -> list[dict]:
        return [_pair(block, safe_mode=safe_mode, cost_ratio=cost_ratio) for block in self.schedule]

    def test_valid_compaction_and_valid_abstention_contribute_to_itt(self) -> None:
        compaction = _pair(self.schedule[0], safe_mode="compaction")
        abstention = _pair(self.schedule[1], safe_mode="abstention")
        self.assertEqual(fixed.pair_detail(compaction, self.schedule[0])[0]["adaptive"]["mechanism_mode"], "provider_compaction")
        self.assertEqual(fixed.pair_detail(abstention, self.schedule[1])[0]["adaptive"]["mechanism_mode"], "local_economic_abstention")
        pairs = self._all_pairs()
        pairs[1] = abstention
        aggregate = fixed.analyze(pairs)
        self.assertEqual(aggregate["complete_paired_blocks"], 24)
        self.assertEqual(aggregate["mechanism_exposure"]["provider_compaction_pairs"], 11)
        self.assertTrue(aggregate["all_safe_itt_pairs_valid"])
        self.assertEqual(aggregate["decision"], "SUPPORTED_FIXED_N_V3")

    def test_multi_reject_abstention_is_valid(self) -> None:
        pair = _pair(self.schedule[0], safe_mode="abstention")
        pair["arms"]["adaptive"]["provider_metrics"]["events"].append(
            {"event_kind": "checkpoint", "outcome": "economic_reject", "charged_cost_nano_usd": 0}
        )
        detail, errors = fixed.pair_detail(pair, self.schedule[0])
        self.assertFalse(errors)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["adaptive"]["mechanism_mode"], "local_economic_abstention")

    def test_abstention_with_nonzero_checkpoint_metric_is_invalid(self) -> None:
        pair = _pair(self.schedule[0], safe_mode="abstention")
        pair["arms"]["adaptive"]["provider_metrics"]["events"][0]["charged_cost_nano_usd"] = 1
        detail, _ = fixed.pair_detail(pair, self.schedule[0])
        self.assertIsNone(detail)

    def test_equal_failure_pair_is_invalid_quality(self) -> None:
        pair = _pair(self.schedule[0], safe_mode="compaction")
        for arm in pair["arms"].values():
            arm["official_success"] = False
            arm["status"] = "completed_official"
            for score in arm["task_scores"]:
                score["official_success"] = False
                score["official_score"] = 0.0
        detail, errors = fixed.pair_detail(pair, self.schedule[0])
        self.assertIsNone(detail)
        self.assertTrue(any("proof gates incomplete" in error for error in errors))

    def test_equal_browsergym_failure_pair_is_invalid_quality(self) -> None:
        pair = _pair(self.schedule[18])
        for arm in pair["arms"].values():
            arm["official_success"] = False
            arm["status"] = "completed_official"
            for score in arm["task_scores"]:
                score["official_success"] = False
                score["official_reward"] = 0.0
        detail, errors = fixed.pair_detail(pair, self.schedule[18])
        self.assertIsNone(detail)
        self.assertTrue(any("proof gates incomplete" in error for error in errors))

    def test_abstention_with_upstream_traffic_is_invalid(self) -> None:
        pair = _pair(self.schedule[0], safe_mode="abstention")
        adaptive = pair["arms"]["adaptive"]
        adaptive["relay_proof"]["ledger"]["events"].append({"classification": "background_checkpoint", "upstream_path": "/responses/compact", "upstream_status": 200, "complete": True})
        detail, errors = fixed.pair_detail(pair, self.schedule[0])
        self.assertIsNone(detail)
        self.assertTrue(any("proof gates incomplete" in error or "neither valid" in error for error in errors))

    def test_incomplete_compaction_relay_is_invalid(self) -> None:
        pair = _pair(self.schedule[0], safe_mode="compaction")
        checkpoint = pair["arms"]["adaptive"]["relay_proof"]["ledger"]["events"][0]
        checkpoint["complete"] = False
        checkpoint["upstream_status"] = None
        detail, _ = fixed.pair_detail(pair, self.schedule[0])
        self.assertIsNone(detail)

    def test_sensitive_failed_compact_traffic_is_invalid(self) -> None:
        pair = _pair(self.schedule[12], safe_mode="abstention")
        pair["arms"]["adaptive"]["relay_proof"]["ledger"]["events"].append(
            {
                "classification": "background_checkpoint",
                "upstream_path": "/responses/compact",
                "upstream_status": None,
                "complete": False,
            }
        )
        detail, errors = fixed.pair_detail(pair, self.schedule[12])
        self.assertIsNone(detail)
        self.assertTrue(any("proof gates incomplete" in error or "sensitive abstention" in error for error in errors))

    def test_exposure_floor_does_not_silently_pass(self) -> None:
        aggregate = fixed.analyze(self._all_pairs(safe_mode="abstention"))
        self.assertEqual(aggregate["complete_paired_blocks"], 24)
        self.assertEqual(aggregate["mechanism_exposure"]["provider_compaction_pairs"], 0)
        self.assertEqual(aggregate["decision"], "INCONCLUSIVE_INSUFFICIENT_MECHANISM_EXPOSURE")

    def test_negative_economics_finishes_fixed_n(self) -> None:
        pairs = [_pair(block, safe_mode="compaction" if block["stratum"] == "safe" and block["block_id"] <= "safe-06" else "abstention", cost_ratio=1.2) if block["stratum"] == "safe" else _pair(block, cost_ratio=1.2) for block in self.schedule]
        aggregate = fixed.analyze(pairs)
        self.assertEqual(aggregate["complete_paired_blocks"], 24)
        self.assertEqual(aggregate["mechanism_exposure"]["provider_compaction_pairs"], 6)
        self.assertEqual(aggregate["decision"], "NOT_SUPPORTED_FIXED_N_V3")
        self.assertFalse(aggregate["economics_gate"])

    def test_ci_and_quality_pass_logic(self) -> None:
        supported = fixed.analyze(self._all_pairs())
        self.assertTrue(supported["economics_gate"])
        self.assertLess(supported["bootstrap"]["charged_cost"]["upper"], 0)
        self.assertTrue(supported["raw_tokens_secondary_gate"])
        rejected = fixed.analyze(self._all_pairs(cost_ratio=1.1))
        self.assertEqual(rejected["decision"], "NOT_SUPPORTED_FIXED_N_V3")
        self.assertFalse(rejected["economics_gate"])

    def test_missing_block_is_inconclusive(self) -> None:
        aggregate = fixed.analyze(self._all_pairs()[:-1])
        self.assertEqual(aggregate["decision"], "INCONCLUSIVE_INCOMPLETE_FIXED_N")
        self.assertIn("browsergym-06", aggregate["incomplete_block_ids"])

    def test_dry_run_has_no_provider_calls_and_fixed_manifest(self) -> None:
        dry = fixed.dry_run()
        self.assertEqual(dry["provider_calls"], 0)
        self.assertEqual(dry["runtime_head"], fixed.read_runtime_head())
        self.assertEqual(dry["runtime_head_matches"], fixed.read_runtime_head() == fixed.RUNTIME_HEAD)
        self.assertEqual(dry["registered_block_count"], 24)
        self.assertEqual(len(dry["schedule"]), 24)
        self.assertEqual(dry["minimum_actual_compaction_pairs"], 6)



def _infra_arm(plan: dict, *, classification: str | None = None, official_success: object = None) -> dict:
    record = {
        **plan,
        "status": "incomplete_infrastructure",
        "official_success": official_success,
        "adapter_result": {"status": "incomplete_infrastructure"},
        "cleanup": {"complete": True},
        "process_isolation": {"complete": True},
    }
    if classification is not None:
        record["failure_class"] = classification
    return record


def _retry_attempt(block: dict, *, none_arm: dict, adaptive_arm: dict) -> dict:
    attempt = block["attempts"][0]
    return {"plans": attempt["plans"], "arms": {"none": none_arm, "adaptive": adaptive_arm}}


class FixedNV3RetryTests(unittest.TestCase):
    def setUp(self) -> None:
        prereg, source_lock = fixed.load_registration()
        self.prereg = prereg
        self.schedule = fixed.build_schedule(prereg, source_lock)
        self.block = self.schedule[0]
        self.plans = self.block["attempts"][0]["plans"]

    def test_manifest_supersedes_v2_and_keeps_exact_24_blocks(self) -> None:
        prereg, _ = fixed.load_registration()
        self.assertEqual(prereg["schema_version"], 3)
        self.assertEqual(prereg["protocol"], "adaptive_itt_fixed_n_v3")
        self.assertEqual(prereg["registered_block_count"], 24)
        self.assertEqual(len(fixed.build_schedule(prereg, fixed._load_json(fixed.SOURCE_LOCK))), 24)
        self.assertEqual(prereg["supersedes"]["fixed_n_v2_sha256"], fixed.V2_PREREG_SHA256)
        self.assertEqual(fixed._sha256(fixed.V2_PREREG), fixed.V2_PREREG_SHA256)

    def test_infrastructure_plus_valid_complete_is_retryable(self) -> None:
        valid = _bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction")
        pair = _retry_attempt(self.block, none_arm=_infra_arm(self.plans["none"]), adaptive_arm=valid)
        detail = fixed.pair_retry_eligibility(pair)
        self.assertTrue(detail["eligible"])
        self.assertEqual(detail["arms"]["none"]["kind"], "infrastructure")
        self.assertEqual(detail["arms"]["adaptive"]["kind"], "completed")

    def test_both_infrastructure_is_retryable(self) -> None:
        pair = _retry_attempt(
            self.block,
            none_arm=_infra_arm(self.plans["none"]),
            adaptive_arm=_infra_arm(self.plans["adaptive"]),
        )
        self.assertTrue(fixed.pair_retry_eligibility(pair)["eligible"])

    def test_completed_pair_is_not_retryable(self) -> None:
        pair = _retry_attempt(
            self.block,
            none_arm=_bfcl_arm(self.block, "none", cost=1000, tokens=1000),
            adaptive_arm=_bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction"),
        )
        self.assertFalse(fixed.pair_retry_eligibility(pair)["eligible"])

    def test_infrastructure_plus_invalid_quality_or_traffic_is_not_retryable(self) -> None:
        invalid = _bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction")
        invalid["proof_gates"]["traffic_counted"] = False
        pair = _retry_attempt(self.block, none_arm=_infra_arm(self.plans["none"]), adaptive_arm=invalid)
        self.assertFalse(fixed.pair_retry_eligibility(pair)["eligible"])

    def test_official_failed_outcome_is_not_retryable(self) -> None:
        failed = _infra_arm(self.plans["adaptive"], official_success=False)
        pair = _retry_attempt(self.block, none_arm=_infra_arm(self.plans["none"]), adaptive_arm=failed)
        self.assertFalse(fixed.pair_retry_eligibility(pair)["eligible"])

    def test_ambiguous_failure_is_not_retryable(self) -> None:
        ambiguous = _infra_arm(self.plans["adaptive"], classification="ambiguous")
        pair = _retry_attempt(self.block, none_arm=_infra_arm(self.plans["none"]), adaptive_arm=ambiguous)
        self.assertFalse(fixed.pair_retry_eligibility(pair)["eligible"])

    def test_first_discarded_attempt_then_valid_pair_is_selected(self) -> None:
        first = _retry_attempt(
            self.block,
            none_arm=_infra_arm(self.plans["none"]),
            adaptive_arm=_bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction"),
        )
        second = _pair(self.block, safe_mode="compaction")
        wrapper = {
            "block_id": self.block["block_id"],
            "attempts": [first, second],
        }
        selected, errors = fixed._first_complete_attempt(wrapper, self.block)
        self.assertIs(selected, second)
        self.assertEqual(errors, [])

    def test_retry_after_ineligible_invalid_is_rejected(self) -> None:
        invalid = _retry_attempt(
            self.block,
            none_arm=_infra_arm(self.plans["none"]),
            adaptive_arm=_bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction"),
        )
        invalid["arms"]["adaptive"]["proof_gates"]["cleanup"] = False
        second = _pair(self.block, safe_mode="compaction")
        wrapper = {"block_id": self.block["block_id"], "attempts": [invalid, second]}
        selected, errors = fixed._first_complete_attempt(wrapper, self.block)
        self.assertIs(selected, second)
        self.assertTrue(any("retried after ineligible failure" in error for error in errors))

    def test_max_attempts_fail_closed(self) -> None:
        attempts = [
            _retry_attempt(
                self.block,
                none_arm=_infra_arm(self.plans["none"]),
                adaptive_arm=_infra_arm(self.plans["adaptive"]),
            )
            for _ in range(4)
        ]
        wrapper = {"block_id": self.block["block_id"], "attempts": attempts}
        selected, errors = fixed._first_complete_attempt(wrapper, self.block)
        self.assertIsNone(selected)
        self.assertTrue(any("attempt count exceeds registered limit" in error for error in errors))

    def test_retry_predicate_ignores_economic_magnitudes(self) -> None:
        valid = _bfcl_arm(self.block, "adaptive", cost=1, tokens=1, mode="compaction")
        pair = _retry_attempt(self.block, none_arm=_infra_arm(self.plans["none"]), adaptive_arm=valid)
        low = fixed.pair_retry_eligibility(pair)
        valid["provider_metrics"]["charged_cost_nano_usd"] = 999999999
        valid["provider_metrics"]["raw_total_input_plus_output_tokens"] = 999999999
        high = fixed.pair_retry_eligibility(pair)
        self.assertEqual(low["eligible"], high["eligible"])

    def test_negative_economics_remains_a_completed_fixed_n_decision(self) -> None:
        pairs = [
            _pair(
                block,
                safe_mode="compaction" if block["stratum"] == "safe" and block["block_id"] <= "safe-06" else "abstention",
                cost_ratio=1.2,
            )
            if block["stratum"] == "safe"
            else _pair(block, cost_ratio=1.2)
            for block in self.schedule
        ]
        aggregate = fixed.analyze(pairs)
        self.assertEqual(aggregate["complete_paired_blocks"], 24)
        self.assertEqual(aggregate["decision"], "NOT_SUPPORTED_FIXED_N_V3")
        self.assertFalse(aggregate["economics_gate"])

    def test_v2_block_reuse_hash_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tampered-v3.json"
            data = copy.deepcopy(self.prereg)
            data["supersedes"]["fixed_n_v2_sha256"] = "0" * 64
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                fixed.load_registration(path)

    def test_runtime_head_is_exact(self) -> None:
        actual = fixed.read_runtime_head()
        if actual == fixed.RUNTIME_HEAD:
            self.assertEqual(fixed.validate_runtime_head(actual), fixed.RUNTIME_HEAD)
        else:
            with self.assertRaises(RuntimeError):
                fixed.validate_runtime_head(actual)


if __name__ == "__main__":
    unittest.main()
