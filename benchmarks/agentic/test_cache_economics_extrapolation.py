import json
import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache_economics_extrapolation as econ


class CacheEconomicsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.facts = econ.load_evidence(econ.EVIDENCE)
        cls.matrix = econ.build_matrix(cls.facts)
        cls.terra = next(model for model in econ.CATALOG if model["name"] == "gpt-5.6-terra")

    def test_v6_exact_replay(self):
        checkpoint = econ.checkpoint_cases(self.terra)["zero_hit"]
        self.assertEqual(checkpoint["cost_usd"], 0.076284)
        warm = self.matrix["inputs"]["measured_v6"]["warm_request"]
        self.assertEqual((warm["input_tokens"], warm["cache_read_tokens"]), (34_912, 23_296))
        self.assertEqual(warm["modeled_partial_ratio_exact"], "23296/34884")
        post = self.matrix["inputs"]["measured_v6"]["post_idle"]
        self.assertEqual(post["savings_per_resume_usd"], 0.007694)
        self.assertEqual(post["break_even_resumes"], 10)

    def test_numeric_validation_fails_closed(self):
        facts = dict(self.facts)
        facts["checkpoint_input_tokens"] += 1
        with self.assertRaises(ValueError):
            econ.validate_evidence(facts)

    def test_partial_full_and_write_cases(self):
        cases = econ.checkpoint_cases(self.terra)
        self.assertEqual(cases["measured_partial_read"]["cache_read_tokens"], 23_296)
        self.assertEqual(cases["measured_partial_read"]["ordinary_input_tokens"], 11_588)
        self.assertEqual(cases["full_read"]["cache_read_tokens"], 34_884)
        self.assertEqual(cases["fresh_write"]["cache_write_tokens"], 23_296)
        self.assertLess(cases["full_read"]["cost_usd"], cases["measured_partial_read"]["cost_usd"])

    def test_long_tier_crossing(self):
        row = next(row for row in self.matrix["models"]["gpt-5.6-terra"]["windows"]["windows"] if row.get("requested_input_tokens") == 500_000)
        measured = next(item for item in row["reduction_curve"] if item.get("reduction_percent") == 50.0)
        self.assertEqual(measured["baseline_input_tier"], "long")
        self.assertEqual(measured["compacted_input_tier"], "short")
        self.assertEqual(measured["compacted_input_tokens"], 250_000)

    def test_anthropic_ttl_variants(self):
        fable = self.matrix["models"]["claude-fable-5"]
        self.assertEqual(fable["catalog"]["rates_per_million_usd"]["cache_write_5m_per_million_usd"], 12.5)
        self.assertEqual(fable["catalog"]["rates_per_million_usd"]["cache_write_1h_per_million_usd"], 20)
        row = next(row for row in fable["windows"]["windows"] if row.get("requested_input_tokens") == 34_884)
        five = row["cache_ttl_cases"]["5m"]["fresh_write"]
        one = row["cache_ttl_cases"]["1h"]["fresh_write"]
        self.assertEqual((five["status"], one["status"]), ("OK", "OK"))
        self.assertEqual((five["cost_usd"], one["cost_usd"]), (0.43423, 0.60895))

    def test_hold_and_limits(self):
        self.assertEqual(self.matrix["models"]["gpt-5.6-sol"]["capability_claim_status"], "official_family_modeled")
        self.assertEqual(self.matrix["models"]["gpt-5.6-luna"]["capability_claim_status"], "official_family_modeled")
        terra_windows = self.matrix["models"]["gpt-5.6-terra"]["windows"]["windows"]
        million = next(row for row in terra_windows if row.get("requested_input_tokens") == 1_000_000)
        self.assertEqual(million["status"], "HOLD")
        ceiling = next(row for row in terra_windows if row.get("label") == "model ceiling")
        self.assertEqual(ceiling["effective_input_tokens"], 922_000)
        codex = self.matrix["models"]["gpt-5.3-codex"]
        self.assertEqual(codex["catalog"]["economics_status"], "price_hold")
        self.assertEqual(codex["windows"]["windows"][0]["cache_cases"]["zero_hit"]["status"], "HOLD")
        preview = self.matrix["models"]["claude-mythos-5-preview"]["catalog"]
        self.assertEqual(preview["capability_claim_status"], "official_compaction_modeled")
        self.assertEqual(preview["economics_status"], "price_hold")
        pro = next(model for model in econ.CATALOG if model["name"] == "gpt-5.5-pro")
        pro_cases = econ.checkpoint_cases(pro)
        self.assertEqual(pro_cases["zero_hit"]["status"], "OK")
        self.assertEqual(pro_cases["full_read"]["status"], "HOLD")
        self.assertEqual(pro_cases["fresh_write"]["status"], "HOLD")
        self.assertFalse(econ.request_fits(self.terra, 922_001, 543))
        self.assertFalse(econ.request_fits(self.terra, 922_000, 128_001))

    def test_output_sensitivity_is_per_window_and_bounded(self):
        for name in ("gpt-5.6-terra", "claude-fable-5"):
            model = self.matrix["models"][name]
            for row in model["output_sensitivity"]["windows"]:
                for output, cell in row["outputs"].items():
                    if cell["status"] == "OK":
                        self.assertLessEqual(cell["effective_input_tokens"] + int(output), econ._model_definition(name)["context_tokens"])
                        case_map = cell.get("cache_cases") or cell.get("cache_ttl_cases", {}).get("5m", {})
                        self.assertEqual(set(case_map), {"zero_hit", "measured_partial_read", "full_read", "fresh_write"})
        fable_1m = next(row for row in self.matrix["models"]["claude-fable-5"]["output_sensitivity"]["windows"] if row["requested_input_tokens"] == 1_000_000)
        self.assertEqual(fable_1m["outputs"]["4096"]["effective_input_tokens"], 995_904)
        terra_1m = next(row for row in self.matrix["models"]["gpt-5.6-terra"]["output_sensitivity"]["windows"] if row["requested_input_tokens"] == 1_000_000)
        self.assertTrue(all(cell["status"] == "HOLD" for cell in terra_1m["outputs"].values()))

    def test_cumulative_cycles(self):
        rows = self.matrix["models"]["gpt-5.6-terra"]["cumulative_10m"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["aggregate_repeated_input_tokens"], 10_000_000)
        self.assertTrue(all(row["cycle_window_tokens"] <= 922_000 for row in rows))
        self.assertTrue(all(row["max_request_input_tokens"] <= 922_000 for row in rows))
        self.assertGreater(rows[0]["aggregate_checkpoint_cost_usd"], rows[0]["checkpoint_cost_usd_per_cycle"])
        for item in rows[0]["economics_by_reduction"]:
            self.assertEqual(set(item["aggregate_net_usd_by_resume_count"]), {"1", "2", "5", "10", "20"})
            self.assertEqual(set(item["aggregate_savings_usd_by_resume_count"]), {"1", "2", "5", "10", "20"})

    def test_per_checkpoint_case_economics(self):
        terra_row = next(
            row for row in self.matrix["models"]["gpt-5.6-terra"]["windows"]["windows"]
            if row.get("requested_input_tokens") == econ.CHECKPOINT_INPUT
        )
        terra_cases = terra_row["economics_by_checkpoint_case"]
        self.assertEqual(set(terra_cases), {"zero_hit", "measured_partial_read", "full_read", "fresh_write"})
        self.assertTrue(all(len(cell["reduction_curve"]) == len(econ.REDUCTIONS) for cell in terra_cases.values()))
        self.assertEqual(terra_cases["zero_hit"]["checkpoint_cost_usd"], 0.076284)
        self.assertNotEqual(
            terra_cases["zero_hit"]["reduction_curve"][0]["break_even_resumes"],
            terra_cases["full_read"]["reduction_curve"][0]["break_even_resumes"],
        )

        fable_row = next(
            row for row in self.matrix["models"]["claude-fable-5"]["windows"]["windows"]
            if row.get("requested_input_tokens") == econ.CHECKPOINT_INPUT
        )
        fable_cases = fable_row["economics_by_checkpoint_case"]
        self.assertEqual(set(fable_cases), {"5m", "1h"})
        for ttl in fable_cases.values():
            self.assertEqual(set(ttl), {"zero_hit", "measured_partial_read", "full_read", "fresh_write"})
            self.assertTrue(all(len(cell["reduction_curve"]) == len(econ.REDUCTIONS) for cell in ttl.values()))
        self.assertEqual(fable_cases["5m"]["fresh_write"]["checkpoint_cost_usd"], 0.43423)
        self.assertEqual(fable_cases["1h"]["fresh_write"]["checkpoint_cost_usd"], 0.60895)
        self.assertNotEqual(
            fable_cases["5m"]["fresh_write"]["reduction_curve"][0]["break_even_resumes"],
            fable_cases["1h"]["fresh_write"]["reduction_curve"][0]["break_even_resumes"],
        )

        terra_cycles = self.matrix["models"]["gpt-5.6-terra"]["cumulative_10m"][0]
        self.assertEqual(set(terra_cycles["economics_by_checkpoint_case"]), {"zero_hit", "measured_partial_read", "full_read", "fresh_write"})
        self.assertNotEqual(
            terra_cycles["economics_by_checkpoint_case"]["zero_hit"]["economics_by_reduction"][0]["aggregate_net_usd_by_resume_count"],
            terra_cycles["economics_by_checkpoint_case"]["full_read"]["economics_by_reduction"][0]["aggregate_net_usd_by_resume_count"],
        )

        pro = self.matrix["models"]["gpt-5.5-pro"]
        pro_cases = pro["windows"]["windows"][0]["economics_by_checkpoint_case"]
        self.assertEqual(pro_cases["zero_hit"]["status"], "OK")
        self.assertEqual(pro_cases["full_read"]["status"], "HOLD")
        self.assertEqual(pro_cases["fresh_write"]["status"], "HOLD")

    def test_artifact_outputs_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            econ.write_artifacts(self.matrix, out)
            parsed = json.loads((out / "economics.json").read_text())
            self.assertEqual(parsed["schema_version"], 1)
            self.assertIn("# Cache economics", (out / "report.md").read_text())
            svg = (out / "break_even.svg").read_text()
            self.assertIn("GPT-5.6 Terra 35k zero-hit net by future resumes", svg)
            for tick in ("0", "5", "10", "15", "20"):
                self.assertIn(f">{tick}<", svg)
            self.assertIn("$0.00", svg)
            for reduction in ("11.15% reduction", "25.00% reduction", "50.00% reduction", "75.00% reduction", "90.00% reduction", "97.00% reduction"):
                self.assertIn(reduction, svg)


if __name__ == "__main__":
    unittest.main()
