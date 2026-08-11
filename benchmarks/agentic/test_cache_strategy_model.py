from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cache_strategy_model as model
import long_context_dataset_probe as probe


class StrategyModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.facts = model.load_v6()
        self.terra = next(item for item in model.CATALOG if item["name"] == "gpt-5.6-terra")

    def test_v6_evidence_and_checkpoint_cost_replay(self) -> None:
        self.assertEqual(self.facts["checkpoint_input"], 34_884)
        self.assertEqual(self.facts["checkpoint_cache_read"], 0)
        self.assertEqual(self.facts["checkpoint_cost_nano"], 76_284_000)
        self.assertEqual(model.token_cost(self.terra, 34_884, 543), 76_284)

    def test_integer_break_even_is_reproducible(self) -> None:
        cfg = model.base_config(self.terra, 34_884, compacted_replay_source=model.MEASURED_COMPACTED_REPLAY_SOURCE, compacted_replay_input_tokens=30_666)
        result = model.choose(self.terra, cfg)
        self.assertEqual(result["decision"], "do_nothing")
        self.assertEqual(
            result["pairwise_break_even"]["compact_before_expiry_vs_do_nothing"]["integer_boundary_resumptions"],
            1,
        )
        self.assertEqual(
            result["pairwise_break_even"]["compact_before_expiry_vs_do_nothing"]["relation"],
            "equal_after_first_resume",
        )
        self.assertEqual(
            result["strategies"]["do_nothing"]["cost_micro_usd"],
            result["strategies"]["compact_before_expiry"]["cost_micro_usd"],
        )
        self.assertEqual(result["optimal_switch"][-1]["strategy"], "do_nothing")

    def test_modeled_replay_size_does_not_promote_cache_strategy(self) -> None:
        cfg = model.base_config(self.terra, 34_884, hit_probability=0.5, hit_source="modeled_sensitivity", summary_fraction=model.Decimal("0.1"), resumptions=5)
        result = model.choose(self.terra, cfg, include_break_even=False)
        self.assertEqual(result["decision"], "HOLD")
        costs = {name: cell["cost_micro_usd"] for name, cell in result["strategies"].items()}
        self.assertLess(costs["compact_then_keep_smaller_alive"], costs["compact_before_expiry"])
        self.assertEqual(result["strategies"]["compact_before_expiry"]["evidence_status"], "HOLD_compacted_replay_size_unmeasured")

    def test_unmeasured_long_window_is_hold_not_linear_extrapolation(self) -> None:
        cfg = model.base_config(
            self.terra,
            998_364,
            hit_probability=0,
            compacted_replay_source="unmeasured_at_this_window",
        )
        result = model.choose(self.terra, cfg, include_break_even=False)
        self.assertEqual(result["decision"], "HOLD")
        self.assertIn("measured compacted replay", result["reason"])

    def test_openai_refresh_hold_and_anthropic_refresh_claim(self) -> None:
        openai_cfg = model.base_config(self.terra, 34_884, idle_seconds=3_601, ttl_seconds=1_800)
        openai_cell = model.evaluate_strategy(self.terra, openai_cfg, "keep_original_cache_alive")
        self.assertEqual(openai_cell["status"], "OK")
        self.assertFalse(openai_cell["selection_eligible"])
        self.assertIn("not guaranteed", openai_cell["reason"])
        fable = next(item for item in model.CATALOG if item["name"] == "claude-fable-5")
        anthropic_cfg = model.base_config(fable, 34_884, idle_seconds=3_601, ttl_seconds=1_800)
        anthropic_cell = model.evaluate_strategy(fable, anthropic_cfg, "keep_original_cache_alive")
        self.assertFalse(anthropic_cell["selection_eligible"])
        self.assertNotIn("refresh/retention", anthropic_cell.get("reason", ""))
        self.assertIn("replay input size is unmeasured", anthropic_cell.get("reason", ""))

    def test_keepalive_probability_is_not_gifted_to_do_nothing(self) -> None:
        fable = next(item for item in model.CATALOG if item["name"] == "claude-fable-5")
        zero = model.base_config(fable, 34_884, hit_probability=0)
        kept = model.base_config(fable, 34_884, hit_probability=0.75, hit_source="modeled_sensitivity")
        self.assertEqual(model.evaluate_strategy(fable, zero, "do_nothing")["cost_micro_usd"], model.evaluate_strategy(fable, kept, "do_nothing")["cost_micro_usd"])
        self.assertLess(model.evaluate_strategy(fable, kept, "keep_original_cache_alive")["cost_micro_usd"], model.evaluate_strategy(fable, zero, "keep_original_cache_alive")["cost_micro_usd"])

    def test_inventory_and_v6_provenance_are_model_specific(self) -> None:
        self.assertEqual(self.terra["cache_read_refresh_status"], "not_documented_officially")
        self.assertIn(next(item for item in model.CATALOG if item["name"] == "gpt-5.3-codex")["inventory_status"], {"current", "current_hold"})
        self.assertIn("gpt-5.5-pro", {item["name"] for item in model.CATALOG})
        self.assertIn("claude-opus-4.5", {item["name"] for item in model.CATALOG})

    def test_compaction_input_is_a_first_class_sensitivity(self) -> None:
        rows = model._sensitivity(self.terra, 34_884)
        values = {row["value"] for row in rows if row["dimension"] == "compaction_input_factor"}
        self.assertEqual(values, {0.5, 1.0, 1.5})

    def test_ceilings_and_repeated_lifecycle_are_supported(self) -> None:
        self.assertTrue(model.request_fits(self.terra, 1_000_000, 543))
        rows = model.supported_windows(self.terra)
        ceiling = next(row for row in rows if row.get("label") == "model input ceiling with compaction output reserved")
        lifecycle = model.lifecycle(self.terra, model.base_config(self.terra, ceiling["effective_input_tokens"]), 10_000_000)
        self.assertEqual(lifecycle["full_cycles"], 9)
        self.assertEqual(lifecycle["remainder_tokens"], 554_887)
        self.assertEqual(lifecycle["decision"], "HOLD")

    def test_anthropic_ttl_write_multipliers_are_distinct(self) -> None:
        fable = next(item for item in model.CATALOG if item["name"] == "claude-fable-5")
        five = model.token_cost(fable, 34_884, cache_write_tokens=34_884, ttl_seconds=300)
        one = model.token_cost(fable, 34_884, cache_write_tokens=34_884, ttl_seconds=3_600)
        self.assertEqual(five, 436_050)
        self.assertEqual(one, 697_680)

    def test_public_long_context_protocol_and_requirement(self) -> None:
        record = {
            "haystack_session_ids": ["a", "b"],
            "haystack_dates": ["1", "2"],
            "haystack_sessions": [
                [{"role": "user", "content": "x" * 60}],
                [{"role": "assistant", "content": "y" * 60}],
            ],
        }
        record["haystack_session_ids"] += ["c", "d"]
        record["haystack_dates"] += ["3", "4"]
        record["haystack_sessions"] += [
            [{"role": "user", "content": "z"}],
            [{"role": "assistant", "content": "w"}],
        ]
        measurement = probe.build_measurement(record)
        self.assertEqual([row["session_boundary"] for row in measurement["checkpoints"]], [1, 2, 3, 4])
        self.assertEqual(sum(row["new_sessions"] for row in measurement["checkpoints"]), 4)
        self.assertFalse(measurement["record"]["content_bodies_emitted"])
        sol = probe.build_measurement(record, "gpt-5.6-sol")
        self.assertEqual(sol["protocol"]["model"], "gpt-5.6-sol")
        self.assertEqual(
            probe.api_equivalent_cost_micro_usd(
                {"input_tokens": 300_000, "output_tokens": 100, "cached_tokens": 0, "cache_write_tokens": 0},
                "gpt-5.6-sol",
            ),
            3_004_500,
        )
        near_ceiling = 900_000
        one = model.compacted_replay_break_even_requirement(self.terra, near_ceiling, 543, 1)
        two = model.compacted_replay_break_even_requirement(self.terra, near_ceiling, 543, 2)
        self.assertEqual(one["status"], "NEVER_BREAKS_EVEN")
        self.assertLess(two["maximum_compacted_replay_input_tokens"], near_ceiling)

    def test_live_longmemeval_replay_compacts_in_both_paths(self) -> None:
        measurement = model.load_long_context()
        self.assertEqual(
            [row["compact_usage"]["input_tokens"] for row in measurement["checkpoints"]],
            [278_485, 300_019, 340_765, 304_085],
        )
        self.assertEqual(
            [row["compacted_replay_input_tokens"] for row in measurement["checkpoints"]],
            [35_702, 53_869, 53_608, 53_422],
        )
        for row in measurement["checkpoints"]:
            cfg = model.base_config(
                self.terra,
                row["compact_usage"]["input_tokens"],
                compacted_replay_source=model.MEASURED_LONGMEMEVAL_REPLAY_SOURCE,
                compacted_replay_input_tokens=row["compacted_replay_input_tokens"],
            )
            cfg["compaction_output_tokens"] = row["compact_usage"]["output_tokens"]
            result = model.choose(self.terra, cfg)
            self.assertEqual(result["decision"], "do_nothing")
            self.assertEqual(result["strategies"]["do_nothing"]["compact_timing"], "on_first_resume")
            self.assertEqual(result["strategies"]["compact_before_expiry"]["compact_timing"], "before_expiry")
            self.assertEqual(
                result["strategies"]["do_nothing"]["cost_micro_usd"],
                result["strategies"]["compact_before_expiry"]["cost_micro_usd"],
            )
            self.assertEqual(
                result["pairwise_break_even"]["compact_before_expiry_vs_do_nothing"]["integer_boundary_resumptions"],
                1,
            )

    def test_readme_cost_chart_compares_the_same_compaction(self) -> None:
        rows = {row["model"]: row for row in model.readme_cost_rows()}
        self.assertEqual(rows["gpt-5.6-sol"]["uncached_compaction_micro_usd"], 3_056_020)
        self.assertEqual(rows["gpt-5.6-sol"]["full_hit_compaction_micro_usd"], 320_830)
        self.assertEqual(rows["gpt-5.6-terra"]["uncached_compaction_micro_usd"], 1_222_280)
        self.assertEqual(rows["gpt-5.6-terra"]["full_hit_compaction_micro_usd"], 127_574)
        self.assertEqual(rows["gpt-5.6-sol"]["measured_cached_tokens"], 0)
        chart = model.render_readme_cost_svg()
        self.assertIn("$3.06", chart)
        self.assertIn("$0.32", chart)
        self.assertIn("Without Cash Burst", chart)
        self.assertIn("With Cash Burst", chart)
        self.assertNotIn("50% hit", chart)
        walkthrough = model.render_readme_walkthrough_svg()
        self.assertIn("Uncached $3.06", walkthrough)
        self.assertIn("Cached $0.32", walkthrough)
        self.assertIn("Save $2.74", walkthrough)

    def test_measured_compaction_hit_can_make_early_compaction_win(self) -> None:
        cfg = model.base_config(
            self.terra,
            34_884,
            hit_probability=1,
            hit_source="provider_measured_compaction_hit",
            compacted_replay_source=model.MEASURED_COMPACTED_REPLAY_SOURCE,
            compacted_replay_input_tokens=30_666,
        )
        result = model.choose(self.terra, cfg)
        self.assertEqual(result["decision"], "compact_before_expiry")
        self.assertLess(
            result["strategies"]["compact_before_expiry"]["compact_cost_micro_usd"],
            result["strategies"]["do_nothing"]["compact_cost_micro_usd"],
        )


if __name__ == "__main__":
    unittest.main()
