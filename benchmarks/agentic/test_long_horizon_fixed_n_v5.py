from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import long_horizon_fixed_n_v5 as fixed  # noqa: E402
import test_long_horizon_fixed_n_v3 as fixtures  # noqa: E402


class FixedNV5RegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prereg, self.source_lock = fixed.load_registration()
        self.schedule = fixed.build_schedule(self.prereg, self.source_lock)

    def test_fresh_manifest_adds_no_benefit_and_does_not_reuse_v4_outcomes(self) -> None:
        self.assertEqual(self.prereg["schema_version"], 5)
        self.assertEqual(self.prereg["protocol"], fixed.PROTOCOL)
        self.assertEqual(self.prereg["base_preregistration_sha256"], fixed.V4_PREREG_SHA256)
        self.assertFalse(self.prereg["supersedes"]["outcomes_reused"])
        self.assertEqual(
            [item["stratum"] for item in self.schedule],
            ["safe"] * 8 + ["no_benefit"] * 4 + ["sensitive"] * 6 + ["browsergym"] * 6,
        )
        self.assertEqual(len(self.schedule), 24)
        self.assertEqual(self.prereg["registered_pair_attempt_count"], 72)
        self.assertEqual(self.prereg["registered_trajectory_count"], 144)
        for stratum in fixed.STRATA:
            blocks = [item for item in self.schedule if item["stratum"] == stratum]
            self.assertEqual(sum(item["arm_order"] == ["none", "adaptive"] for item in blocks), len(blocks) // 2)
            self.assertEqual(sum(item["arm_order"] == ["adaptive", "none"] for item in blocks), len(blocks) // 2)

    def test_tampered_runtime_lock_fails_closed(self) -> None:
        tampered = copy.deepcopy(self.prereg)
        tampered["runtime_head"] = "0" * 40
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tampered.json"
            path.write_text(json.dumps(tampered))
            with self.assertRaises(ValueError):
                fixed.load_registration(path)

    def test_dry_run_is_zero_provider_calls(self) -> None:
        result = fixed.dry_run()
        self.assertEqual(result["provider_calls"], 0)
        self.assertEqual(result["runtime_head_matches"], fixed.read_runtime_head() == fixed.RUNTIME_HEAD)
        self.assertEqual(result["registered_block_count"], 24)
        self.assertEqual(len(result["schedule"]), 24)
        self.assertTrue(any(item["stratum"] == "no_benefit" for item in result["schedule"]))


class FixedNV5ProofTests(unittest.TestCase):
    def setUp(self) -> None:
        prereg, source_lock = fixed.load_registration()
        self.schedule = fixed.build_schedule(prereg, source_lock)

    def _pairs(self, *, safe_mode: str = "compaction", cost_ratio: float = 0.9) -> list[dict]:
        pairs: list[dict] = []
        for block in self.schedule:
            if block["stratum"] == "safe":
                mode = safe_mode
            elif block["stratum"] == "no_benefit":
                mode = "abstention"
            else:
                mode = safe_mode
            pairs.append(fixtures._pair(block, safe_mode=mode, cost_ratio=cost_ratio))
        return pairs

    def test_no_benefit_pair_requires_zero_charge_abstention(self) -> None:
        block = next(item for item in self.schedule if item["stratum"] == "no_benefit")
        pair = fixtures._pair(block, safe_mode="abstention")
        detail, errors = fixed.pair_detail(pair, block)
        self.assertFalse(errors)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["adaptive"]["mechanism_mode"], "local_economic_abstention")
        pair["arms"]["adaptive"]["provider_metrics"]["events"][0]["charged_cost_nano_usd"] = 1
        self.assertIsNone(fixed.pair_detail(pair, block)[0])

    def test_sensitive_pair_rejects_compact_traffic(self) -> None:
        block = next(item for item in self.schedule if item["stratum"] == "sensitive")
        pair = fixtures._pair(block, safe_mode="abstention")
        pair["arms"]["adaptive"]["relay_proof"]["ledger"]["events"].append(
            {"classification": "background_checkpoint", "upstream_path": "/responses/compact", "upstream_status": 200, "complete": True}
        )
        detail, errors = fixed.pair_detail(pair, block)
        self.assertIsNone(detail)
        self.assertTrue(errors)

    def test_full_fixture_requires_safe_economics_and_all_guards(self) -> None:
        aggregate = fixed.analyze(self._pairs())
        self.assertEqual(aggregate["complete_paired_blocks"], 24)
        self.assertTrue(aggregate["all_no_benefit_pairs_abstained"])
        self.assertTrue(aggregate["all_sensitive_pairs_abstained"])
        self.assertTrue(aggregate["economics_gate"])
        self.assertEqual(aggregate["decision"], "SUPPORTED_FIXED_N_V5")

    def test_abstention_only_is_inconclusive_for_mechanism_exposure(self) -> None:
        aggregate = fixed.analyze(self._pairs(safe_mode="abstention"))
        self.assertEqual(aggregate["complete_paired_blocks"], 24)
        self.assertEqual(aggregate["mechanism_exposure"]["provider_compaction_pairs"], 0)
        self.assertEqual(aggregate["decision"], "INCONCLUSIVE_INSUFFICIENT_MECHANISM_EXPOSURE")

    def test_infra_retry_rule_remains_whole_pair_and_outcome_blind(self) -> None:
        block = self.schedule[0]
        plans = block["attempts"][0]["plans"]
        infra = {**plans["none"], "status": "incomplete_infrastructure", "official_success": None, "adapter_result": {"status": "incomplete_infrastructure"}, "cleanup": {"complete": True}, "process_isolation": {"complete": True}}
        valid = fixtures._bfcl_arm(block, "adaptive", cost=1, tokens=1, mode="compaction")
        pair = {"plans": plans, "arms": {"none": infra, "adaptive": valid}}
        self.assertTrue(fixed.pair_retry_eligibility(pair)["eligible"])
        valid["provider_metrics"]["charged_cost_nano_usd"] = 999999999
        valid["provider_metrics"]["raw_total_input_plus_output_tokens"] = 999999999
        self.assertTrue(fixed.pair_retry_eligibility(pair)["eligible"])


if __name__ == "__main__":
    unittest.main()
