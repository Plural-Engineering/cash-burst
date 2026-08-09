from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import oauth_standalone_schema15_validate as implementation
import oauth_standalone_schema15_campaign as campaign_cli
import run as campaign


PLAN = json.loads((HERE / "preregistration.oauth.schema15.json").read_text())
SOURCE_LOCK = json.loads((HERE / "official_sources.lock.json").read_text())
SUITE = PLAN["suites"][0]
SELECTOR = SUITE["task_selectors"][0]
WAITS = [float(value) for value in PLAN["idle_mechanism"]["boundary_wait_seconds"]]
PRICE_TABLE = PLAN["prices_nano_usd_per_token"]


def provider_event(
    *,
    event_kind: str,
    input_tokens: int,
    output_tokens: int = 10,
    cache_read_tokens: int = 0,
    checkpoint_cost_nano_usd: int | None = None,
) -> dict:
    event = {
        "provider": "OpenAiResponses",
        "model": "gpt-5.6-terra",
        "event_kind": event_kind,
        "outcome": "success" if event_kind == "checkpoint" else "cache_hit",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": 0,
        "checkpoint_cost_nano_usd": 0,
        "background_cost_nano_usd": 0,
        "counting_method": "provider_reported_usage",
        "pricing_profile_version": "openai:gpt-5.6-terra:2026-08-05",
    }
    ordinary = campaign._event_uncached_input_tokens(event, PRICE_TABLE)
    input_cost = campaign.event_input_cost_nano_usd(event, PRICE_TABLE)
    provider_cost = campaign.event_cost_nano_usd(event, PRICE_TABLE)
    if event_kind == "checkpoint":
        checkpoint_cost_nano_usd = (
            campaign.checkpoint_ledger_micro_usd(provider_cost) * 1000
            if checkpoint_cost_nano_usd is None
            else checkpoint_cost_nano_usd
        )
    else:
        checkpoint_cost_nano_usd = 0
    checkpoint_cost_micro_usd = checkpoint_cost_nano_usd // 1000
    event["checkpoint_cost_nano_usd"] = checkpoint_cost_nano_usd
    event["checkpoint_cost_micro_usd"] = checkpoint_cost_micro_usd
    event["checkpoint_ledger_reconciliation"] = {
        "applicable": event_kind == "checkpoint",
        "provider_bins_cost_nano_usd": provider_cost,
        "checkpoint_cost_micro_usd": checkpoint_cost_micro_usd,
        "checkpoint_cost_nano_usd": checkpoint_cost_nano_usd,
        "expected_checkpoint_cost_micro_usd": (
            campaign.checkpoint_ledger_micro_usd(provider_cost)
            if event_kind == "checkpoint"
            else 0
        ),
        "rounding": "ceil_exact_provider_bins_nano_usd_to_micro_usd",
    }
    event.update(
        {
            "provider_reported": {
                "raw_input_tokens": input_tokens,
                "raw_output_tokens": output_tokens,
                "cached_input_tokens": cache_read_tokens,
                "cached_tokens": cache_read_tokens,
                "cache_write_tokens": 0,
                "pricing_profile_version": event["pricing_profile_version"],
                "pricing_source_version": PRICE_TABLE["openai:gpt-5.6-terra"][
                    "source_version"
                ],
                "pricing_source_url": PRICE_TABLE["openai:gpt-5.6-terra"][
                    "source_url"
                ],
                "cache_write_source_url": PRICE_TABLE["openai:gpt-5.6-terra"][
                    "cache_write_source_url"
                ],
            },
            "derived_accounting": {"ordinary_uncached_input_tokens": ordinary},
            "ordinary_uncached_input_tokens": ordinary,
            "cache_hit_ratio": campaign._ratio(cache_read_tokens, input_tokens),
            "cache_to_non_cache_ratio": campaign._ratio(cache_read_tokens, ordinary),
            "normalized_api_price_equivalent_estimate_input_nano_usd": input_cost,
            "normalized_api_price_equivalent_estimate_output_nano_usd": output_tokens
            * int(PRICE_TABLE["openai:gpt-5.6-terra"]["output"]),
            "normalized_api_price_equivalent_estimate_total_nano_usd": provider_cost,
        }
    )
    return event


def relay_event(provider: dict, request_number: int, *, compacted: bool = False) -> dict:
    is_checkpoint = provider["event_kind"] == "checkpoint"
    if is_checkpoint:
        classification = "standalone_checkpoint"
        boundary_sequence = None
    elif request_number == 1:
        classification = "initial_foreground"
        boundary_sequence = None
    else:
        classification = "foreground_resume_after_idle"
        boundary_sequence = request_number - 1
    return {
        "classification": classification,
        "boundary_sequence": boundary_sequence,
        "upstream_path": "/responses/compact" if is_checkpoint else "/responses",
        "upstream_status": 200,
        "complete": True,
        "control_marker_phase": "A",
        "control_marker_digest": "a" * 64,
        "control_marker_byte_length": 64,
        "control_marker_token_length": 16,
        "control_marker_changed": False,
        "prompt_cache_key_digest": "b" * 64,
        "prompt_cache_key_rotated": False,
        "prompt_content_preserved": True,
        "cache_control_proof": {
            "prompt_cache_options_mode": None,
            "prompt_cache_options_ttl": None,
            "prompt_cache_breakpoint_count": 0,
            "control_marker_present": True,
            "suffix_marker_present": False,
        },
        "native_compaction_items_in_request": 1 if compacted else 0,
    }


def synthetic_record(repeat: int, policy: str, *, savings: bool = True) -> dict:
    # Cache reads are in the raw input total and improve the evaluation
    # outcome, but neither value participates in temporal admission.
    if policy == "adaptive" and savings:
        reads = [600] * 7
        inputs = [800] * 7
    else:
        reads = [0] * 7
        inputs = [1000] * 7
    events = [
        provider_event(
            event_kind="request",
            input_tokens=input_tokens,
            cache_read_tokens=cache_read,
        )
        for input_tokens, cache_read in zip(inputs, reads)
    ]
    if policy == "adaptive":
        events.insert(
            1,
            provider_event(
                event_kind="checkpoint",
                input_tokens=100,
                output_tokens=10,
            ),
        )
    relay_events = []
    request_number = 0
    for event in events:
        if event["event_kind"] == "request":
            request_number += 1
        relay_events.append(
            relay_event(
                event,
                request_number,
                compacted=policy == "adaptive" and request_number >= 2,
            )
        )
    sums = {
        "raw": sum(e["input_tokens"] + e["output_tokens"] for e in events),
        "input": sum(e["input_tokens"] for e in events),
        "output": sum(e["output_tokens"] for e in events),
        "cache_read": sum(e["cache_read_tokens"] for e in events),
        "cache_write": 0,
        "ordinary": sum(e["ordinary_uncached_input_tokens"] for e in events),
        "input_estimate": sum(
            e["normalized_api_price_equivalent_estimate_input_nano_usd"]
            for e in events
        ),
        "output_estimate": sum(
            e["normalized_api_price_equivalent_estimate_output_nano_usd"]
            for e in events
        ),
        "total_estimate": sum(
            e["normalized_api_price_equivalent_estimate_total_nano_usd"]
            for e in events
        ),
        "checkpoint_cost": sum(e["checkpoint_cost_nano_usd"] for e in events),
    }
    metrics = {
        "available": True,
        "complete_for_accounting": True,
        "pricing_table_nano_usd_per_token": PRICE_TABLE,
        "estimate_semantics": implementation.ESTIMATE_SEMANTICS,
        "events": events,
        "raw_total_input_plus_output_tokens": sums["raw"],
        "raw_input_tokens": sums["input"],
        "raw_output_tokens": sums["output"],
        "cached_input_tokens": sums["cache_read"],
        "cached_tokens": sums["cache_read"],
        "cache_read_tokens": sums["cache_read"],
        "cache_write_tokens": sums["cache_write"],
        "ordinary_uncached_input_tokens": sums["ordinary"],
        "cache_hit_ratio": campaign._ratio(sums["cache_read"], sums["input"]),
        "cache_to_non_cache_ratio": campaign._ratio(
            sums["cache_read"], sums["ordinary"]
        ),
        "foreground_event_count": sum(e["event_kind"] == "request" for e in events),
        "background_event_count": 0,
        "normalized_api_price_equivalent_estimate_input_nano_usd": sums[
            "input_estimate"
        ],
        "normalized_api_price_equivalent_estimate_output_nano_usd": sums[
            "output_estimate"
        ],
        "normalized_api_price_equivalent_estimate_total_nano_usd": sums[
            "total_estimate"
        ],
        "checkpoint_cost_nano_usd": sums["checkpoint_cost"],
        "background_cost_nano_usd": 0,
        "charged_cost_nano_usd": sums["total_estimate"],
    }
    result = {
        "all_model_traffic_route": "cash_burst",
        "persistent_thread": True,
        "registered_turn_count": 7,
        "registered_boundary_count": 6,
        "boundary_signal_count": 6,
        "registered_boundary_wait_seconds": WAITS,
        "observed_idle_seconds": [0, *WAITS],
        "task_scores": [
            {
                "task_selector": SELECTOR,
                "official_success": True,
                "official_score": 1.0,
            }
        ],
    }
    return {
        "trajectory_id": f"{SUITE['name']}.r{repeat}.one_hour_idle_boundary.{policy}",
        "campaign_schema_version": 15,
        "suite": SUITE["name"],
        "repeat": repeat,
        "condition": "one_hour_idle_boundary",
        "policy": policy,
        "revision": SUITE["revision"],
        "task_selectors": SUITE["task_selectors"],
        "expected_turn_count": 7,
        "expected_boundary_count": 6,
        "status": "completed_official",
        "official_success": True,
        "official_score": 1.0,
        "source_proof": {"matches": True},
        "cleanup": {"complete": True},
        "process_isolation": {"complete": True},
        "residual_processes": [],
        "adapter_result": result,
        "provider_metrics": metrics,
        "relay_proof": {
            "safe_for_outcomes": True,
            "stable_prompt_proof": True,
            "ledger": {
                "marker_phase_mode": "stable",
                "boundary_signals": [{"sequence": i} for i in range(1, 7)],
                "retained_request_bodies": False,
                "retained_response_bodies": False,
                "retained_headers": False,
                "events": relay_events,
            },
        },
    }


def validate_records(records: list[dict], mode: str) -> dict:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "oauth_manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 15,
                    "mode": mode,
                    "plan_sha256": campaign.sha256(
                        HERE / "preregistration.oauth.schema15.json"
                    ),
                }
            )
        )
        (root / "trajectories.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records)
        )
        implementation.PLAN_PATH = HERE / "preregistration.oauth.schema15.json"
        implementation.SCHEMA = 15
        implementation.SUITE = SUITE["name"]
        return implementation.validate_run(root)


class Schema15ValidatorTests(unittest.TestCase):
    def test_registration_separates_temporal_admission_from_savings_outcomes(self):
        self.assertEqual(PLAN["idle_mechanism"]["adaptive_idle_seconds"], 3600)
        self.assertEqual(PLAN["idle_mechanism"]["boundary_wait_seconds"][0], 3610)
        self.assertEqual(PLAN["analysis"]["minimum_lower_cost_pairs"], 3)
        self.assertEqual(PLAN["analysis"]["minimum_lower_raw_token_pairs"], 3)
        self.assertIn("live admission", PLAN["accounting"]["economic_cost_gate"])
        self.assertIn("evaluation only", PLAN["accounting"]["outcome_savings_gate"])
        invalid = json.loads(json.dumps(PLAN))
        invalid["analysis"]["minimum_lower_cost_pairs"] = 2
        with self.assertRaisesRegex(ValueError, "temporal analysis"):
            campaign.verify_registration(invalid, SOURCE_LOCK)

    def test_valid_smoke_pair_has_registered_membership_and_decision(self):
        records = [synthetic_record(0, "none"), synthetic_record(0, "adaptive")]
        result = validate_records(records, "smoke")
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["decision"], "SMOKE_PASS_OAUTH_STANDALONE")
        self.assertEqual(result["trajectory_count"], 2)
        self.assertTrue(all(campaign.record_complete(record) for record in records))

    def test_runner_requires_savings_only_as_an_evaluation_outcome(self):
        records = [
            synthetic_record(repeat, policy)
            for repeat in range(3)
            for policy in ("none", "adaptive")
        ]
        aggregate = campaign.analyze(records, PLAN, full_campaign=True)
        comparison = aggregate["comparisons"][0]
        self.assertEqual(comparison["lower_raw_token_pairs"], 3)
        self.assertEqual(comparison["lower_total_estimate_pairs"], 3)
        self.assertEqual(
            comparison["required_lower_raw_token_pairs"],
            3,
        )
        self.assertEqual(
            comparison["support"],
            "SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT",
        )

    def test_smoke_rejects_missing_raw_and_normalized_savings(self):
        result = validate_records(
            [
                synthetic_record(0, "none"),
                synthetic_record(0, "adaptive", savings=False),
            ],
            "smoke",
        )
        self.assertFalse(result["valid"])
        self.assertTrue(
            any("raw provider total is not strictly lower" in error for error in result["errors"]),
            result["errors"],
        )
        self.assertTrue(
            any("normalized API-price-equivalent total is not strictly lower" in error for error in result["errors"]),
            result["errors"],
        )

    def test_validator_requires_the_driver_reported_one_hour_wait(self):
        none = synthetic_record(0, "none")
        adaptive = synthetic_record(0, "adaptive")
        adaptive["adapter_result"]["observed_idle_seconds"][1] = 3599.0
        result = validate_records([none, adaptive], "smoke")
        self.assertFalse(result["valid"])
        self.assertTrue(
            any("one-hour boundary" in error for error in result["errors"]),
            result["errors"],
        )

    def test_checkpoint_bins_are_priced_once_and_provenance_is_required(self):
        record = synthetic_record(0, "adaptive")
        events = record["provider_metrics"]["events"]
        checkpoint = next(
            event for event in events
            if event["event_kind"] == "checkpoint"
        )
        provider_cost = campaign.event_cost_nano_usd(checkpoint, PRICE_TABLE)
        ledger_cost = checkpoint["checkpoint_cost_nano_usd"]
        self.assertEqual(
            checkpoint["normalized_api_price_equivalent_estimate_total_nano_usd"],
            provider_cost,
        )
        self.assertEqual(
            record["provider_metrics"][
                "normalized_api_price_equivalent_estimate_total_nano_usd"
            ],
            sum(
                campaign.event_cost_nano_usd(event, PRICE_TABLE)
                for event in events
            ),
        )
        self.assertEqual(
            record["provider_metrics"]["raw_total_input_plus_output_tokens"],
            sum(event["input_tokens"] + event["output_tokens"] for event in events),
        )
        self.assertEqual(
            record["provider_metrics"]["cache_read_tokens"],
            7 * 600,
        )
        self.assertEqual(
            ledger_cost,
            campaign.checkpoint_ledger_micro_usd(provider_cost) * 1000,
        )
        self.assertNotEqual(provider_cost + ledger_cost, provider_cost)

        invalid = json.loads(json.dumps(record))
        invalid_event = next(
            event for event in invalid["provider_metrics"]["events"]
            if event["event_kind"] == "checkpoint"
        )
        del invalid_event["provider_reported"]["pricing_source_version"]
        result = validate_records(
            [synthetic_record(0, "none"), invalid],
            "smoke",
        )
        self.assertFalse(result["valid"])
        self.assertTrue(
            any("provenance" in error for error in result["errors"]),
            result["errors"],
        )

    def test_extension_merges_smoke_pair_with_only_new_repeats(self):
        smoke = [synthetic_record(0, policy) for policy in ("none", "adaptive")]
        new_repeats = [
            synthetic_record(repeat, policy)
            for repeat in (1, 2)
            for policy in ("none", "adaptive")
        ]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            smoke_root = root / "smoke"
            output = root / "extension"
            smoke_root.mkdir()
            output.mkdir()
            (smoke_root / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in smoke)
            )
            (output / "trajectories.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in new_repeats)
            )
            campaign_cli.merge_passing_smoke_pair(smoke_root, output)
            merged = [
                json.loads(line)
                for line in (output / "trajectories.jsonl").read_text().splitlines()
            ]
        result = validate_records(merged, "extension")
        expected = implementation.expected_trajectory_ids(PLAN, "extension")
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["decision"], "SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT")
        self.assertEqual(len(merged), 6)
        self.assertEqual(
            {record["trajectory_id"] for record in merged},
            expected,
        )

    def test_extension_rejects_duplicate_r0_and_missing_pair(self):
        complete = [
            synthetic_record(repeat, policy)
            for repeat in (0, 1, 2)
            for policy in ("none", "adaptive")
        ]
        duplicate = validate_records(complete + [synthetic_record(0, "none")], "extension")
        self.assertFalse(duplicate["valid"])
        self.assertTrue(any("membership" in error for error in duplicate["errors"]))
        missing = validate_records(
            [record for record in complete if record["trajectory_id"] != f"{SUITE['name']}.r2.one_hour_idle_boundary.adaptive"],
            "extension",
        )
        self.assertFalse(missing["valid"])
        self.assertTrue(any("membership" in error for error in missing["errors"]))

    def test_extension_requires_savings_in_every_registered_pair(self):
        records = [
            synthetic_record(repeat, policy)
            for repeat in (0, 1, 2)
            for policy in ("none", "adaptive")
        ]
        records[-1] = synthetic_record(2, "adaptive", savings=False)
        result = validate_records(records, "extension")
        self.assertFalse(result["valid"])
        self.assertTrue(
            any("r2: matched Adaptive raw provider total" in error for error in result["errors"]),
            result["errors"],
        )

    def test_schema15_adapter_request_contains_registered_temporal_wait(self):
        plan = campaign.registered_plan(PLAN)[0]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / "runtime"
            artifact = root / "artifacts"
            control = runtime.parent / "adapter-control"
            captured: dict[str, object] = {}
            original_command = campaign.command

            def fake_command(argv, **kwargs):
                values = [str(value) for value in argv]
                result_path = Path(values[values.index("--result") + 1])
                result_path.parent.mkdir(parents=True, exist_ok=True)
                result_path.write_text(json.dumps({"official_success": True}))
                captured["argv"] = values
                return {"returncode": 0, "stdout": "", "stderr": ""}

            campaign.command = fake_command
            try:
                campaign.run_adapter(
                    plan,
                    endpoint="http://127.0.0.1:21111/v1",
                    artifact_dir=artifact,
                    runtime_dir=runtime,
                    preregistration=PLAN,
                    control_url="http://127.0.0.1:21111/control",
                    control_secret="test-secret",
                )
            finally:
                campaign.command = original_command
            request = json.loads((control / "request.json").read_text())
        self.assertEqual(request["adapter_timeout_seconds"], 5150)
        self.assertEqual(request["idle_seconds"], 3600.0)
        self.assertEqual(request["checkpoint_settle_seconds"], 1)
        self.assertEqual(request["boundary_wait_seconds"], [3610, 20, 20, 20, 20, 20])


if __name__ == "__main__":
    unittest.main()
