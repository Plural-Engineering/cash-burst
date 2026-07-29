from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import relay
import run as campaign


def request_body(prompt: str, *, user_text: str = "first") -> bytes:
    return (
        '{"model":"gpt-5.6-terra","prompt_cache_key":'
        + json.dumps(prompt)
        + ',"stream":true,"input":[{"role":"user","content":'
        + json.dumps(user_text)
        + "}]}"
    ).encode()


def complete_record(
    *,
    suite: str,
    repeat: int,
    condition: str,
    policy: str,
    tokens: int,
    cost: int,
    success: bool = True,
) -> dict:
    return {
        "trajectory_id": f"{suite}.r{repeat}.{condition}.{policy}",
        "suite": suite,
        "repeat": repeat,
        "condition": condition,
        "policy": policy,
        "status": "completed_official",
        "official_success": success,
        "source_proof": {"matches": True},
        "provider_metrics": {
            "complete_for_accounting": True,
            "raw_total_input_plus_output_tokens": tokens,
            "charged_cost_nano_usd": cost,
        },
        "cleanup": {"complete": True},
        "relay_proof": {"safe_for_outcomes": True},
    }


class RelayTests(unittest.TestCase):
    def test_rewrites_only_first_foreground_resume_after_idle(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        first = request_body("stable", user_text="first")
        initial = classifier.classify(first, now=100)
        self.assertEqual(initial.classification, "foreground_initial")
        self.assertFalse(initial.rewritten)

        checkpoint_value = json.loads(first)
        checkpoint_value["instructions"] = relay.CHECKPOINT_INSTRUCTION
        checkpoint_value["text"] = {"format": {"type": "json_object"}}
        checkpoint = classifier.classify(
            json.dumps(checkpoint_value, separators=(",", ":")).encode(), now=115
        )
        self.assertEqual(checkpoint.classification, "background_checkpoint")
        self.assertFalse(checkpoint.rewritten)

        resume_body = request_body("stable", user_text="resume")
        resumed = classifier.classify(resume_body, now=117)
        self.assertEqual(resumed.classification, "foreground_resume_after_idle")
        self.assertTrue(resumed.rewritten)
        before = json.loads(resume_body)
        after = json.loads(resumed.forwarded_body)
        replacement = after.pop("prompt_cache_key")
        before.pop("prompt_cache_key")
        self.assertEqual(after, before)
        self.assertTrue(replacement.startswith("cash-burst-forced-"))

        immediate = classifier.classify(
            request_body("stable", user_text="immediate"), now=118
        )
        self.assertEqual(immediate.classification, "foreground_resume_before_idle")
        self.assertFalse(immediate.rewritten)

    def test_recognizes_keep_warm_exact_canonical_replay(self):
        classifier = relay.Classifier(idle_seconds=16, policy="keep_warm")
        body = request_body("stable")
        classifier.classify(body, now=10)
        # A reserialization is semantically exact even if byte ordering changes.
        replay = json.dumps(json.loads(body), sort_keys=True).encode()
        result = classifier.classify(replay, now=25)
        self.assertEqual(result.classification, "background_keep_warm")
        self.assertFalse(result.rewritten)

    def test_top_level_rewrite_preserves_every_other_source_byte(self):
        body = (
            b'{ "nested":{"prompt_cache_key":"do-not-touch"}, '
            b'"prompt_cache_key" : "old", "input" : [1, 2] }\n'
        )
        rewritten = relay.replace_prompt_cache_key(body, "new")
        self.assertEqual(
            rewritten,
            (
                b'{ "nested":{"prompt_cache_key":"do-not-touch"}, '
                b'"prompt_cache_key" : "new", "input" : [1, 2] }\n'
            ),
        )
        with self.assertRaises(relay.RelaySafetyError):
            relay.replace_prompt_cache_key(
                b'{"prompt_cache_key":"one","prompt_cache_key":"two"}', "new"
            )

    def test_forwarding_keeps_auth_and_sse_but_strips_hop_headers(self):
        headers = Message()
        headers["Host"] = "127.0.0.1:1234"
        headers["Authorization"] = "Bearer never-persisted"
        headers["Accept"] = "text/event-stream"
        headers["Connection"] = "keep-alive, X-Remove"
        headers["X-Remove"] = "gone"
        forwarded = relay.forward_request_headers(headers)
        self.assertEqual(forwarded["Authorization"], "Bearer never-persisted")
        self.assertEqual(forwarded["Accept"], "text/event-stream")
        self.assertNotIn("Host", forwarded)
        self.assertNotIn("Connection", forwarded)
        self.assertNotIn("X-Remove", forwarded)
        self.assertEqual(forwarded["Accept-Encoding"], "identity")

    def test_provider_counters_must_confirm_the_rewritten_resume_burst(self):
        ledger = {
            "schema_version": 1,
            "safe_for_outcomes": True,
            "cash_burst_session_identity_preserved": True,
            "retained_request_bodies": False,
            "retained_response_bodies": False,
            "retained_headers": False,
            "events": [
                {
                    "sequence": 1,
                    "classification": "foreground_initial",
                    "rewritten": False,
                    "session_tag": "opaque",
                    "complete": True,
                    "upstream_status": 200,
                },
                {
                    "sequence": 2,
                    "classification": "foreground_resume_after_idle",
                    "rewritten": True,
                    "session_tag": "opaque",
                    "complete": True,
                    "upstream_status": 200,
                },
            ],
        }
        metrics = {
            "events": [
                {"event_kind": "request", "outcome": "success", "cache_read_tokens": 0},
                {
                    "event_kind": "request",
                    "outcome": "success",
                    "cache_read_tokens": 1024,
                },
            ]
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.json"
            path.write_text(json.dumps(ledger))
            failed = campaign.relay_proof(path, 1, metrics)
            metrics["events"][1]["cache_read_tokens"] = 0
            passed = campaign.relay_proof(path, 1, metrics)
        self.assertFalse(failed["provider_cache_burst_verified"])
        self.assertFalse(failed["safe_for_outcomes"])
        self.assertEqual(
            failed["forced_cache_observations"][0][
                "retained_session_cache_growth_tokens"
            ],
            1024,
        )
        self.assertTrue(passed["provider_cache_burst_verified"])
        self.assertTrue(passed["safe_for_outcomes"])


class AccountingTests(unittest.TestCase):
    def setUp(self):
        self.prereg = json.loads((HERE / "preregistration.json").read_text())

    def test_openai_cost_does_not_double_count_cache_subsets(self):
        event = {
            "provider": "OpenAiResponses",
            "model": "gpt-5.6-terra",
            "input_tokens": 1000,
            "output_tokens": 20,
            "cache_read_tokens": 400,
            "cache_write_tokens": 100,
        }
        expected = 500 * 2500 + 20 * 15000 + 400 * 250 + 100 * 3125
        self.assertEqual(
            campaign.event_cost_nano_usd(
                event, self.prereg["prices_nano_usd_per_token"]
            ),
            expected,
        )
        event["cache_read_tokens"] = 901
        with self.assertRaises(ValueError):
            campaign.event_cost_nano_usd(
                event, self.prereg["prices_nano_usd_per_token"]
            )

    def test_provider_ledger_includes_background_and_raw_token_formula(self):
        with tempfile.TemporaryDirectory() as temporary:
            db = Path(temporary) / "metrics.sqlite"
            connection = sqlite3.connect(db)
            connection.execute(
                """CREATE TABLE metric_events(
                id INTEGER PRIMARY KEY,timestamp INTEGER,session_hash BLOB,
                provider TEXT,model TEXT,event_kind TEXT,outcome TEXT,
                input_tokens INTEGER,output_tokens INTEGER,
                cache_read_tokens INTEGER,cache_write_tokens INTEGER,
                uncompacted_tokens INTEGER,forwarded_tokens INTEGER,
                avoided_tokens INTEGER,checkpoint_cost INTEGER,
                gross_savings INTEGER,net_savings INTEGER,
                counting_method TEXT,pricing_profile TEXT)"""
            )
            rows = [
                (
                    1,
                    1,
                    b"a" * 32,
                    "OpenAiResponses",
                    "gpt-5.6-terra",
                    "request",
                    "success",
                    100,
                    10,
                    20,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    "provider",
                    "p",
                ),
                (
                    2,
                    2,
                    b"a" * 32,
                    "OpenAiResponses",
                    "gpt-5.6-terra",
                    "checkpoint",
                    "success",
                    30,
                    5,
                    0,
                    5,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    "provider",
                    "p",
                ),
            ]
            connection.executemany(
                "INSERT INTO metric_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            connection.commit()
            connection.close()
            value = campaign.provider_metrics(db, self.prereg)
        self.assertTrue(value["complete_for_accounting"])
        self.assertEqual(value["raw_total_input_plus_output_tokens"], 145)
        self.assertEqual(value["foreground_event_count"], 1)
        self.assertEqual(value["background_event_count"], 1)


class CampaignAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.prereg = json.loads((HERE / "preregistration.json").read_text())
        self.prereg["analysis"]["paired_bootstrap_samples"] = 500

    def test_registered_plan_is_72_paired_latin_square_trajectories(self):
        plan = campaign.registered_plan(self.prereg)
        self.assertEqual(len(plan), 72)
        self.assertEqual(len({item["trajectory_id"] for item in plan}), 72)
        counts = {
            (condition, policy): sum(
                item["condition"] == condition and item["policy"] == policy
                for item in plan
            )
            for condition in campaign.CONDITIONS
            for policy in campaign.POLICIES
        }
        self.assertEqual(set(counts.values()), {9})

    def test_paired_policy_decision_uses_success_and_charged_cost(self):
        records = []
        for condition in campaign.CONDITIONS:
            for suite in [item["name"] for item in self.prereg["suites"]]:
                for repeat in range(3):
                    for policy in campaign.POLICIES:
                        records.append(
                            complete_record(
                                suite=suite,
                                repeat=repeat,
                                condition=condition,
                                policy=policy,
                                tokens=100 if policy == "none" else 70,
                                cost=1000 if policy == "none" else 700,
                            )
                        )
        aggregate = campaign.analyze(records, self.prereg, full_campaign=True)
        adaptive = next(
            item
            for item in aggregate["comparisons"]
            if item["condition"] == "forced_cache_burst"
            and item["policy"] == "adaptive"
        )
        self.assertEqual(adaptive["complete_pairs"], 9)
        self.assertEqual(adaptive["success_difference"], 0)
        self.assertEqual(adaptive["charged_cost_ratio"], 0.7)
        self.assertEqual(adaptive["support"], "SUPPORTED_FOR_REGISTERED_PILOT")
        self.assertNotIn("optimal", aggregate["decision"].lower())
        self.assertNotIn("proven", aggregate["decision"].lower())

    def test_incomplete_outcome_counts_and_forces_inconclusive(self):
        record = complete_record(
            suite="tau2_mock",
            repeat=0,
            condition="natural_cache",
            policy="none",
            tokens=100,
            cost=1000,
        )
        record["official_success"] = None
        record["status"] = "incomplete_official_adapter"
        aggregate = campaign.analyze([record], self.prereg, full_campaign=False)
        self.assertEqual(aggregate["incomplete_trajectories"], 1)
        self.assertTrue(aggregate["decision"].startswith("INCONCLUSIVE"))


class LifecycleTests(unittest.TestCase):
    def test_cleanup_uses_supported_exact_receipt_and_requires_absence(self):
        with tempfile.TemporaryDirectory() as temporary:
            lifecycle = campaign.Lifecycle(
                root=Path(temporary),
                env={"HOME": str(Path(temporary) / "home")},
                installed=True,
            )
            calls = []

            def fake_runner(argv, **kwargs):
                calls.append(([str(value) for value in argv], kwargs))
                return {"returncode": 0, "stdout": "", "stderr": ""}

            with (
                patch.object(
                    campaign,
                    "launchd_status",
                    return_value={"returncode": 113, "stdout": "", "stderr": ""},
                ),
                patch.object(campaign, "exact_campaign_processes", return_value=[]),
            ):
                result = campaign.cleanup(lifecycle, runner=fake_runner)
        self.assertTrue(result["complete"])
        self.assertEqual(
            calls[0][0],
            [
                str(campaign.BIN),
                "uninstall",
                "--purge-data",
                "--json",
            ],
        )
        self.assertEqual(calls[0][1]["env"], lifecycle.env)


if __name__ == "__main__":
    unittest.main()
