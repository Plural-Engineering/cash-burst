from __future__ import annotations

import json
import http.client
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import relay
import run as campaign
import validate as validator
import oauth_standalone_validate as oauth_validator
import oauth_standalone_schema12_validate as oauth_schema12_validator


def request_body(prompt: str, *, user_text: str = "first") -> bytes:
    return (
        '{"model":"gpt-5.6-terra","prompt_cache_key":'
        + json.dumps(prompt)
        + ',"stream":true,"instructions":"Follow the registered task.","input":[{"role":"user","content":'
        + json.dumps(user_text)
        + "}]}"
    ).encode()


def checkpoint_body(prompt: str) -> bytes:
    value = json.loads(request_body(prompt))
    value["input"].append(
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": relay.CHECKPOINT_INSTRUCTION}
            ],
        }
    )
    value["text"] = {
        "format": {
            "type": "json_schema",
            "name": "cash_burst_checkpoint",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "facts": {"type": "array", "items": {"type": "string"}},
                    "decisions": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "constraints": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "open_tasks": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "artifacts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "reference": {"type": "string"},
                                "state": {"type": "string"},
                            },
                            "required": ["name", "reference", "state"],
                            "additionalProperties": False,
                        },
                    },
                    "recent_context": {"type": "string"},
                },
                "required": [
                    "facts",
                    "decisions",
                    "constraints",
                    "open_tasks",
                    "artifacts",
                    "recent_context",
                ],
                "additionalProperties": False,
            },
        }
    }
    value["max_output_tokens"] = 1024
    return json.dumps(value, separators=(",", ":")).encode()


def control_marker(body: bytes) -> str:
    value = json.loads(body)
    candidates = []
    for field in ("input", "messages"):
        items = value.get(field)
        if isinstance(items, list) and items:
            last = items[-1]
            content = last.get("content") if isinstance(last, dict) else None
            if isinstance(content, list):
                candidates.extend(
                    part.get("text")
                    for part in content
                    if isinstance(part, dict)
                )
            elif isinstance(content, str):
                candidates.append(content)
    instructions = value.get("instructions")
    if isinstance(instructions, str):
        candidates.append(instructions)
    match = next(
        (
            found
            for candidate in candidates
            if isinstance(candidate, str)
            for found in [
                re.match(
                    re.escape(relay.CONTROL_MARKER_PREFIX) + r"([0-9a-f]{48})",
                    candidate,
                )
            ]
            if found is not None
        ),
        None,
    )
    if match is None:
        raise AssertionError("control marker missing")
    return match.group(1)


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
    desktop_app_server = [ProcessIsolationTests.DESKTOP_APP_SERVER]
    process_isolation = campaign.reconcile_process_snapshots(
        desktop_app_server, desktop_app_server
    )
    return {
        "trajectory_id": f"{suite}.r{repeat}.{condition}.{policy}",
        "campaign_schema_version": 8,
        "suite": suite,
        "repeat": repeat,
        "condition": condition,
        "policy": policy,
        "task_category": "multi_turn_long_context",
        "long_context": True,
        "expected_boundary_count": 6,
        "status": "completed_official",
        "official_success": success,
        "official_score": float(success),
        "source_proof": {"matches": True},
        "provider_metrics": {
            "complete_for_accounting": True,
            "raw_total_input_plus_output_tokens": tokens,
            "charged_cost_nano_usd": cost,
        },
        "cleanup": {"complete": True},
        "process_snapshot_before": desktop_app_server,
        "process_snapshot_after": desktop_app_server,
        "process_isolation": process_isolation,
        "residual_processes": [],
        "relay_proof": {"safe_for_outcomes": True},
    }


class RelayTests(unittest.TestCase):
    def test_stable_marker_probe_never_rotates_after_authenticated_boundary(self):
        classifier = relay.Classifier(
            idle_seconds=5,
            policy="adaptive",
            marker_phase_mode="stable",
        )
        initial = classifier.classify(request_body("stable"), now=100)
        initial_marker = control_marker(initial.forwarded_body)
        initial_key = json.loads(initial.forwarded_body)["prompt_cache_key"]
        classifier.complete(initial, now=101)
        classifier.signal_idle_boundary(1)
        resumed = classifier.classify(
            request_body("stable", user_text="after-boundary"), now=107
        )
        self.assertEqual(resumed.classification, "foreground_resume_after_idle")
        self.assertEqual(resumed.control_marker_phase, "A")
        self.assertFalse(resumed.control_marker_changed)
        self.assertFalse(resumed.rewritten)
        self.assertEqual(control_marker(resumed.forwarded_body), initial_marker)
        self.assertEqual(
            json.loads(resumed.forwarded_body)["prompt_cache_key"], initial_key
        )

    def test_per_boundary_marker_is_fresh_once_and_stable_within_turn(self):
        classifier = relay.Classifier(
            idle_seconds=5,
            policy="always",
            marker_phase_mode="per_boundary",
        )
        initial = classifier.classify(request_body("stable"), now=100)
        self.assertEqual(initial.control_marker_phase, "A")
        self.assertFalse(initial.control_marker_changed)
        initial_marker = control_marker(initial.forwarded_body)
        classifier.complete(initial, now=101)

        classifier.signal_idle_boundary(1)
        first = classifier.classify(request_body("stable", user_text="turn-2"), now=107)
        self.assertEqual(first.classification, "foreground_resume_after_idle")
        self.assertEqual(first.control_marker_phase, "P001")
        self.assertTrue(first.control_marker_changed)
        first_marker = control_marker(first.forwarded_body)
        self.assertNotEqual(first_marker, initial_marker)
        self.assertEqual(len(first_marker), len(initial_marker))
        classifier.complete(first, now=108)

        same_turn = classifier.classify(
            request_body("stable", user_text="same-turn-follow-up"), now=109
        )
        self.assertEqual(same_turn.control_marker_phase, "P001")
        self.assertFalse(same_turn.control_marker_changed)
        self.assertEqual(control_marker(same_turn.forwarded_body), first_marker)
        classifier.complete(same_turn, now=110)

        classifier.signal_idle_boundary(2)
        second = classifier.classify(request_body("stable", user_text="turn-3"), now=116)
        self.assertEqual(second.control_marker_phase, "P002")
        self.assertTrue(second.control_marker_changed)
        second_marker = control_marker(second.forwarded_body)
        self.assertNotEqual(second_marker, first_marker)
        self.assertEqual(len(second_marker), len(first_marker))

    def test_rewrites_only_first_foreground_resume_after_idle(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        first = request_body("stable", user_text="first")
        initial = classifier.classify(first, now=100)
        self.assertEqual(initial.classification, "foreground_initial")
        self.assertFalse(initial.rewritten)
        self.assertTrue(initial.control_marker_applied)
        initial_marker = control_marker(initial.forwarded_body)
        self.assertEqual(
            json.loads(initial.forwarded_body)["prompt_cache_key"], "stable"
        )
        classifier.complete(initial, now=101)
        classifier.signal_idle_boundary(1)

        checkpoint_request = checkpoint_body("stable")
        checkpoint = classifier.classify(checkpoint_request, now=117)
        self.assertEqual(checkpoint.classification, "background_checkpoint")
        self.assertFalse(checkpoint.rewritten)
        self.assertEqual(control_marker(checkpoint.forwarded_body), initial_marker)

        resume_body = request_body("stable", user_text="resume")
        resumed = classifier.classify(resume_body, now=118)
        self.assertEqual(resumed.classification, "foreground_resume_after_idle")
        self.assertTrue(resumed.rewritten)
        before = json.loads(resume_body)
        after = json.loads(resumed.forwarded_body)
        replacement = control_marker(resumed.forwarded_body)
        self.assertTrue(relay._remove_control_marker(after, replacement))
        self.assertEqual(after, before)
        self.assertEqual(after["prompt_cache_key"], before["prompt_cache_key"])
        self.assertFalse(resumed.prompt_cache_key_rotated)
        self.assertEqual(resumed.control_marker_phase, "B")
        self.assertTrue(resumed.control_marker_changed)
        self.assertTrue(resumed.prompt_content_preserved)
        self.assertNotEqual(replacement, initial_marker)
        self.assertEqual(len(replacement), len(initial_marker))
        self.assertRegex(replacement, re.compile(r"^[0-9a-f]{48}$"))
        classifier.complete(resumed, now=118)

        immediate = classifier.classify(
            request_body("stable", user_text="immediate"), now=118
        )
        self.assertEqual(immediate.classification, "foreground_resume_before_idle")
        self.assertFalse(immediate.rewritten)
        self.assertEqual(control_marker(immediate.forwarded_body), replacement)
        self.assertEqual(
            json.loads(immediate.forwarded_body)["prompt_cache_key"],
            before["prompt_cache_key"],
        )
        self.assertFalse(immediate.prompt_cache_key_rotated)
        self.assertEqual(immediate.control_marker_phase, "B")
        self.assertFalse(immediate.control_marker_changed)
        self.assertFalse(immediate.prompt_cache_key_rewritten)

    def test_provider_latency_is_not_counted_as_user_idle(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        initial = classifier.classify(request_body("stable"), now=100)
        classifier.complete(initial, now=130)
        resumed = classifier.classify(
            request_body("stable", user_text="next"), now=131
        )
        self.assertEqual(resumed.classification, "foreground_resume_before_idle")
        self.assertFalse(resumed.rewritten)

    def test_large_client_processing_gap_without_boundary_stays_before_idle(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        initial = classifier.classify(request_body("stable"), now=100)
        classifier.complete(initial, now=101)
        resumed = classifier.classify(
            request_body("stable", user_text="after slow client"), now=10_000
        )
        self.assertEqual(resumed.classification, "foreground_resume_before_idle")
        self.assertFalse(resumed.rewritten)

    def test_boundary_replay_and_out_of_order_signal_fail_closed(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        initial = classifier.classify(request_body("stable"), now=100)
        classifier.complete(initial, now=100)
        classifier.signal_idle_boundary(1)
        with self.assertRaisesRegex(relay.RelaySafetyError, "already pending"):
            classifier.signal_idle_boundary(2)
        resumed = classifier.classify(request_body("stable", user_text="resume"))
        self.assertEqual(resumed.boundary_sequence, 1)
        classifier.complete(resumed)
        with self.assertRaisesRegex(relay.RelaySafetyError, "replayed or out of order"):
            classifier.signal_idle_boundary(1)
        classifier.signal_idle_boundary(2)

    def test_loopback_boundary_endpoint_authenticates_and_retains_no_secret(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.json"
            ledger = relay.Ledger(path, policy="always", idle_seconds=16, upstream_origin="https://chatgpt.com")
            classifier = relay.Classifier(idle_seconds=16, policy="always")
            initial = classifier.classify(request_body("stable"))
            classifier.complete(initial)
            runtime = relay.RelayRuntime(
                classifier=classifier,
                ledger=ledger,
                upstream="https://chatgpt.com/backend-api/codex",
                timeout_seconds=30,
                control_endpoint="/control/" + "a" * 24,
                control_secret="b" * 32,
            )
            server = relay.RelayServer(("127.0.0.1", 0), runtime)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                connection.request("POST", "/control/" + "a" * 24, b'{"sequence":1}', {"Content-Type": "application/json"})
                self.assertEqual(connection.getresponse().status, 403)
                connection.close()
                retained = path.read_text()
                self.assertNotIn("b" * 32, retained)
            finally:
                server.shutdown()
                thread.join(timeout=2)
                server.server_close()

    def test_next_request_waits_for_prior_completion_before_measuring_idle(self):
        """Reproduce the handler-finally ordering race from the live BFCL run."""

        classifier = relay.Classifier(idle_seconds=16, policy="always")
        initial = classifier.classify(request_body("stable"), now=100)
        result: list[relay.Classification] = []
        errors: list[BaseException] = []
        finished = threading.Event()

        def classify_next() -> None:
            try:
                # This enters before the prior handler completes.  The 167s
                # request-arrival gap includes 166s of provider work, not user
                # idleness; after completion only one second has elapsed.
                result.append(
                    classifier.classify(
                        request_body("stable", user_text="next"), now=267
                    )
                )
            except BaseException as error:
                errors.append(error)
            finally:
                finished.set()

        thread = threading.Thread(target=classify_next)
        thread.start()
        self.assertFalse(finished.wait(0.05))
        classifier.complete(initial, now=266)
        self.assertTrue(finished.wait(1))
        thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(result[0].classification, "foreground_resume_before_idle")
        self.assertEqual(result[0].elapsed_since_foreground, 1)
        self.assertFalse(result[0].rewritten)

    def test_failed_or_missing_foreground_completion_fails_session_closed(self):
        failed = relay.Classifier(idle_seconds=16, policy="always")
        initial = failed.classify(request_body("stable"), now=100)
        failed.complete(initial, successful=False, now=200)
        with self.assertRaisesRegex(
            relay.RelaySafetyError, "did not complete successfully"
        ):
            failed.classify(request_body("stable", user_text="next"), now=201)

        missing = relay.Classifier(
            idle_seconds=16, policy="always", completion_wait_seconds=0.01
        )
        missing.classify(request_body("missing"), now=100)
        with self.assertRaisesRegex(relay.RelaySafetyError, "completion timed out"):
            missing.classify(request_body("missing", user_text="next"), now=101)

    def test_checkpoint_marker_requires_exact_generated_structure(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        initial = classifier.classify(request_body("stable"), now=100)
        classifier.complete(initial, now=100)
        classifier.signal_idle_boundary(1)
        near_miss = json.loads(checkpoint_body("stable"))
        near_miss["input"][-1]["content"] = relay.CHECKPOINT_INSTRUCTION
        result = classifier.classify(
            json.dumps(near_miss, separators=(",", ":")).encode(), now=117
        )
        self.assertEqual(result.classification, "foreground_resume_after_idle")
        self.assertTrue(result.rewritten)

    def test_ledger_retains_only_hashed_session_evidence(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        initial_body = request_body("sensitive-session-key")
        initial = classifier.classify(initial_body, now=100)
        classifier.complete(initial, now=100)
        classifier.signal_idle_boundary(1)
        resumed = classifier.classify(
            request_body("sensitive-session-key", user_text="resume"), now=117
        )
        replacement = control_marker(resumed.forwarded_body)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.json"
            ledger = relay.Ledger(
                path,
                policy="always",
                idle_seconds=16,
                upstream_origin="https://chatgpt.com",
            )
            ledger.begin(initial, len(initial_body))
            ledger.begin(resumed, len(resumed.forwarded_body))
            retained = path.read_text()
        self.assertIn(initial.session_tag, retained)
        self.assertNotIn("sensitive-session-key", retained)
        self.assertNotIn(replacement, retained)

    def test_non_2xx_ledger_diagnostic_redacts_error_payload(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        body = request_body("sensitive-session-key")
        classified = classifier.classify(body, now=100)
        upstream_error = json.dumps(
            {
                "error": {
                    "type": "invalid_request_error",
                    "code": "invalid_schema",
                    "param": "text.format.schema",
                    "message": (
                        "Invalid schema 'customer prompt text'; Bearer "
                        "sk-proj-super-secret request_id "
                        "550e8400-e29b-41d4-a716-446655440000"
                    ),
                    "nested": {
                        "authorization": "Bearer never-retain",
                        "prompt": "private prompt text",
                    },
                },
                "response_id": "resp_never-retain",
            }
        ).encode()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.json"
            ledger = relay.Ledger(
                path,
                policy="always",
                idle_seconds=16,
                upstream_origin="https://chatgpt.com",
            )
            index = ledger.begin(classified, len(body))
            ledger.finish(index, 400, response_body=upstream_error)
            retained = path.read_text()
            event = json.loads(retained)["events"][0]
        self.assertEqual(
            event["upstream_error_diagnostic"],
            {
                "status": 400,
                "type": "invalid_request_error",
                "code": "invalid_schema",
                "param": "text.format.schema",
                "message": "invalid schema [redacted]",
            },
        )
        for sensitive in (
            "customer prompt text",
            "sk-proj-super-secret",
            "550e8400-e29b-41d4-a716-446655440000",
            "never-retain",
            "private prompt text",
            "response_id",
            "nested",
        ):
            self.assertNotIn(sensitive, retained)

    def test_non_2xx_sse_error_envelopes_are_strict_and_scrubbed(self):
        cases = (
            (
                {
                    "type": "error",
                    "code": "invalid_schema",
                    "param": "text.format.schema",
                    "message": (
                        "Invalid schema 'private prompt'; Bearer "
                        "sk-proj-super-secret request_id "
                        "550e8400-e29b-41d4-a716-446655440000"
                    ),
                },
                {
                    "status": 400,
                    "type": "error",
                    "code": "invalid_schema",
                    "param": "text.format.schema",
                    "message": "invalid schema [redacted]",
                },
            ),
            (
                {
                    "error": {
                        "type": "invalid_request_error",
                        "code": "invalid_schema",
                        "param": "text.format.schema",
                        "message": "Invalid schema 'private prompt'",
                    }
                },
                {
                    "status": 400,
                    "type": "invalid_request_error",
                    "code": "invalid_schema",
                    "param": "text.format.schema",
                    "message": "invalid schema [redacted]",
                },
            ),
            (
                {
                    "type": "response.failed",
                    "response": {
                        "id": "resp_never-retain",
                        "error": {
                            "code": "invalid_schema",
                            "param": "text.format.schema",
                            "message": "Invalid schema 'private prompt'",
                        },
                    },
                },
                {
                    "status": 400,
                    "code": "invalid_schema",
                    "param": "text.format.schema",
                    "message": "invalid schema [redacted]",
                },
            ),
        )
        for envelope, expected in cases:
            with self.subTest(envelope=envelope.get("type", "error")):
                body = (
                    "event: response.error\r\n"
                    "id: resp_never-retain\r\n"
                    "data: "
                    + json.dumps(envelope)
                    + "\r\n\r\n"
                ).encode()
                classifier = relay.Classifier(idle_seconds=16, policy="always")
                classified = classifier.classify(request_body("stable"), now=100)
                with tempfile.TemporaryDirectory() as temporary:
                    path = Path(temporary) / "ledger.json"
                    ledger = relay.Ledger(
                        path,
                        policy="always",
                        idle_seconds=16,
                        upstream_origin="https://chatgpt.com",
                    )
                    index = ledger.begin(classified, len(body))
                    ledger.finish(index, 400, response_body=body)
                    retained = path.read_text()
                    diagnostic = json.loads(retained)["events"][0][
                        "upstream_error_diagnostic"
                    ]
                self.assertEqual(diagnostic, expected)
                for sensitive in (
                    "private prompt",
                    "sk-proj-super-secret",
                    "550e8400-e29b-41d4-a716-446655440000",
                    "resp_never-retain",
                ):
                    self.assertNotIn(sensitive, retained)

    def test_non_2xx_sse_ambiguity_malformed_and_oversize_are_status_only(self):
        valid = json.dumps(
            {
                "type": "error",
                "code": "invalid_schema",
                "message": "Invalid schema",
            }
        )
        bodies = (
            b"data: \xff\r\n\r\n",
            b"datum: {}\r\n\r\n",
            f"data: {valid}\n\ndata: {valid}\n\n".encode(),
            b"x" * (relay.MAX_ERROR_DIAGNOSTIC_BODY_BYTES + 1),
        )
        for body in bodies:
            with self.subTest(size=len(body)):
                self.assertEqual(
                    relay.upstream_error_diagnostic(400, body),
                    {"status": 400},
                )

    def test_successful_response_has_no_error_diagnostic(self):
        classifier = relay.Classifier(idle_seconds=16, policy="always")
        body = request_body("stable")
        classified = classifier.classify(body, now=100)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.json"
            ledger = relay.Ledger(
                path,
                policy="always",
                idle_seconds=16,
                upstream_origin="https://chatgpt.com",
            )
            index = ledger.begin(classified, len(body))
            ledger.finish(
                index,
                200,
                response_body=b'{"error":{"message":"sk-proj-never-retain"}}',
            )
            event = json.loads(path.read_text())["events"][0]
        self.assertNotIn("upstream_error_diagnostic", event)

    def test_recognizes_keep_warm_exact_canonical_replay(self):
        classifier = relay.Classifier(idle_seconds=16, policy="keep_warm")
        body = request_body("stable")
        initial = classifier.classify(body, now=10)
        initial_marker = control_marker(initial.forwarded_body)
        classifier.complete(initial, now=10)
        # A reserialization is semantically exact even if byte ordering changes.
        replay = json.dumps(json.loads(body), sort_keys=True).encode()
        result = classifier.classify(replay, now=25)
        self.assertEqual(result.classification, "background_keep_warm")
        self.assertFalse(result.rewritten)
        self.assertEqual(control_marker(result.forwarded_body), initial_marker)
        classifier.signal_idle_boundary(1)
        resumed = classifier.classify(
            request_body("stable", user_text="resume"), now=27
        )
        self.assertEqual(resumed.classification, "foreground_resume_after_idle")
        self.assertFalse(resumed.rewritten)
        self.assertEqual(control_marker(resumed.forwarded_body), initial_marker)

    def test_control_marker_changes_only_instructions_prefix(self):
        body = request_body("stable")
        marker = "a" * 48
        before = json.loads(body)
        after = json.loads(relay.apply_control_marker(body, marker))
        self.assertEqual(relay.cache_control_proof(relay.apply_control_marker(body, marker))["control_marker_location"], "instructions")
        self.assertTrue(relay._remove_control_marker(after, marker))
        self.assertEqual(after, before)
        with self.assertRaises(relay.RelaySafetyError):
            relay.apply_control_marker(
                relay.apply_control_marker(body, marker), "b" * 48
            )
        with self.assertRaises(relay.RelaySafetyError):
            relay.apply_control_marker(body, "not-fixed-size")

    def test_control_marker_synthesizes_safe_developer_prefix_when_absent(self):
        value = json.loads(request_body("stable"))
        value.pop("instructions")
        body = json.dumps(value, separators=(",", ":")).encode()
        marker = "a" * 48
        marked = json.loads(relay.apply_control_marker(body, marker))
        self.assertEqual(
            relay.cache_control_proof(json.dumps(marked).encode())["control_marker_location"],
            "input.developer",
        )
        self.assertTrue(relay._remove_control_marker(marked, marker))
        self.assertEqual(marked, value)

    def test_cache_control_proof_confirms_prefix_marker(self):
        value = json.loads(request_body("stable"))
        value["prompt_cache_options"] = {"mode": "explicit", "ttl": "30m"}
        value["input"][0]["content"] = [
            {
                "type": "input_text",
                "text": "stable prefix",
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }
        ]
        marked = relay.apply_control_marker(
            json.dumps(value, separators=(",", ":")).encode(), "a" * 48
        )
        proof = relay.cache_control_proof(marked)
        self.assertTrue(proof["prompt_cache_key_present"])
        self.assertEqual(proof["prompt_cache_options_mode"], "explicit")
        self.assertEqual(proof["prompt_cache_options_ttl"], "30m")
        self.assertEqual(proof["prompt_cache_breakpoint_count"], 1)
        self.assertEqual(proof["control_marker_location"], "instructions")
        self.assertTrue(proof["control_marker_present"])
        self.assertEqual(proof["control_marker_byte_length"], proof["control_marker_token_length"])
        self.assertFalse(proof["suffix_marker_present"])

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
            "schema_version": 2,
            "safe_for_outcomes": True,
            "policy": "always",
            "cash_burst_session_identity_preserved": True,
            "retained_request_bodies": False,
            "retained_response_bodies": False,
            "retained_headers": False,
            "boundary_signals": [{"sequence": 1}],
            "events": [
                {
                    "sequence": 1,
                    "classification": "foreground_initial",
                    "rewritten": False,
                    "control_marker_applied": True,
                    "session_tag": "opaque",
                    "boundary_sequence": None,
                    "complete": True,
                    "upstream_status": 200,
                },
                {
                    "sequence": 2,
                    "classification": "foreground_resume_after_idle",
                    "rewritten": True,
                    "control_marker_applied": True,
                    "session_tag": "opaque",
                    "boundary_sequence": 1,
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

    def test_per_boundary_proof_allows_initial_phase_a(self):
        def event(
            sequence: int,
            classification: str,
            phase: str,
            changed: bool,
            boundary_sequence: int | None = None,
        ) -> dict:
            return {
                "sequence": sequence,
                "classification": classification,
                "rewritten": classification == "foreground_resume_after_idle",
                "control_marker_applied": True,
                "control_marker_changed": changed,
                "control_marker_phase": phase,
                "control_marker_digest": "a" * 16 if phase == "A" else "b" * 16,
                "control_marker_location": "input.developer",
                "control_marker_byte_length": 187,
                "control_marker_token_length": 187,
                "control_marker_token_length_method": "fixed_ascii_codepoint_length",
                "task_payload_digest": f"task-{sequence}",
                "tool_relationship_digest": f"tools-{sequence}",
                "prompt_content_preserved": True,
                "prompt_cache_key_digest": "stable-key",
                "prompt_cache_key_rotated": False,
                "prompt_cache_key_phase": "A",
                "session_tag": "opaque",
                "boundary_sequence": boundary_sequence,
                "complete": True,
                "upstream_status": 200,
            }

        ledger = {
            "schema_version": 4,
            "safe_for_outcomes": True,
            "policy": "none",
            "marker_phase_mode": "per_boundary",
            "cash_burst_session_identity_preserved": True,
            "retained_request_bodies": False,
            "retained_response_bodies": False,
            "retained_headers": False,
            "boundary_signals": [{"sequence": 1}],
            "events": [
                event(1, "foreground_initial", "A", False),
                event(2, "foreground_resume_before_idle", "A", False),
                event(3, "foreground_resume_after_idle", "P001", True, 1),
            ],
        }
        metrics = {
            "events": [
                {"event_kind": "request", "outcome": "success", "input_tokens": 4096, "cache_read_tokens": 0, "cache_write_tokens": 0},
                {"event_kind": "request", "outcome": "cache_hit", "input_tokens": 4096, "cache_read_tokens": 1024, "cache_write_tokens": 0},
                {"event_kind": "request", "outcome": "verified_cache_burst", "input_tokens": 4096, "cache_read_tokens": 0, "cache_write_tokens": 0},
            ]
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ledger.json"
            path.write_text(json.dumps(ledger))
            proof = campaign.relay_proof(path, 1, metrics)
        self.assertEqual(proof["unsafe_event_count"], 0)
        self.assertTrue(proof["control_marker_phase_stable"])
        self.assertTrue(proof["control_marker_flip_verified"])

    def test_keep_warm_requires_retained_session_cache_on_resume(self):
        def event(sequence, classification, rewritten, boundary_sequence=None):
            return {
                "sequence": sequence,
                "classification": classification,
                "rewritten": rewritten,
                "control_marker_applied": True,
                "session_tag": "opaque",
                "boundary_sequence": boundary_sequence,
                "complete": True,
                "upstream_status": 200,
            }

        ledger = {
            "schema_version": 2,
            "safe_for_outcomes": True,
            "policy": "keep_warm",
            "cash_burst_session_identity_preserved": True,
            "retained_request_bodies": False,
            "retained_response_bodies": False,
            "retained_headers": False,
            "boundary_signals": [{"sequence": 1}],
            "events": [
                event(1, "foreground_initial", False),
                event(2, "background_keep_warm", False),
                event(3, "foreground_resume_after_idle", False, 1),
            ],
        }
        metrics = {
            "events": [
                {"event_kind": "request", "outcome": "success", "cache_read_tokens": 0},
                {
                    "event_kind": "keep_warm",
                    "outcome": "success",
                    "cache_read_tokens": 1024,
                },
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
            passed = campaign.relay_proof(path, 1, metrics)
            metrics["events"][2]["cache_read_tokens"] = 0
            failed = campaign.relay_proof(path, 1, metrics)
        self.assertTrue(passed["provider_cache_retention_verified"])
        self.assertTrue(passed["safe_for_outcomes"])
        self.assertFalse(failed["provider_cache_retention_verified"])
        self.assertFalse(failed["safe_for_outcomes"])

    def test_validator_rejects_unsignaled_or_replayed_boundary_proof(self):
        proof = {
            "boundary_signal_count": 3,
            "boundary_sequences": [1, 2, 3],
            "after_idle_boundary_sequences": [1, 2, 3],
            "unsignaled_after_idle_count": 0,
        }
        errors: list[str] = []
        validator.validate_explicit_boundary(
            proof, {"boundary_signal_count": 3}, 3, errors, "trajectory"
        )
        self.assertEqual(errors, [])
        proof["after_idle_boundary_sequences"] = [1, None, 3]
        proof["unsignaled_after_idle_count"] = 1
        validator.validate_explicit_boundary(
            proof, {"boundary_signal_count": 3}, 3, errors, "trajectory"
        )
        self.assertTrue(any("unsignaled" in error for error in errors))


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
        self.assertEqual(value["post_initial_raw_total_input_plus_output_tokens"], 35)
        self.assertEqual(value["post_initial_charged_cost_nano_usd"], 153_125)
        self.assertEqual(value["post_initial_event_count"], 1)
        self.assertEqual(value["foreground_event_count"], 1)
        self.assertEqual(value["background_event_count"], 1)


class CampaignAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.prereg = json.loads((HERE / "preregistration.json").read_text())
        self.prereg["analysis"]["paired_bootstrap_samples"] = 500

    def test_registered_plan_is_6_paired_long_context_trajectories(self):
        plan = campaign.registered_plan(self.prereg)
        self.assertEqual(len(plan), 6)
        self.assertEqual(len({item["trajectory_id"] for item in plan}), 6)
        counts = {
            (condition, policy): sum(
                item["condition"] == condition and item["policy"] == policy
                for item in plan
            )
            for condition in (item["name"] for item in self.prereg["conditions"])
            for policy in self.prereg["policies"]
        }
        self.assertEqual(set(counts.values()), {3})
        mechanism = self.prereg["idle_mechanism"]
        self.assertEqual(mechanism["cash_burst_ttl_seconds"], 60)
        self.assertEqual(mechanism["idle_seconds"], 61)
        self.assertGreater(mechanism["idle_seconds"], 42)
        self.assertEqual(mechanism["background_settle_seconds"], 60)
        self.assertEqual(self.prereg["schema_version"], 8)
        self.assertEqual(
            self.prereg["explicit_boundary_control"]["expected_signals"],
            {"bfcl_v4_multi_turn_long_context": 6},
        )

    def test_paired_policy_decision_uses_success_and_charged_cost(self):
        records = []
        for condition in (item["name"] for item in self.prereg["conditions"]):
            for suite in [item["name"] for item in self.prereg["suites"]]:
                for repeat in range(3):
                    for policy in self.prereg["policies"]:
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
                        if policy == "adaptive" and repeat < 2:
                            records[-1]["provider_metrics"]["events"] = [
                                {"event_kind": "checkpoint", "outcome": "success"}
                            ]
        aggregate = campaign.analyze(records, self.prereg, full_campaign=True)
        adaptive = next(
            item
            for item in aggregate["comparisons"]
            if item["condition"] == "forced_cache_burst"
            and item["policy"] == "adaptive"
        )
        self.assertEqual(adaptive["complete_pairs"], 3)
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
        self.assertIn("6-trajectory", aggregate["decision"])

    def test_schema12_analysis_uses_legacy_pair_requirement(self):
        preregistration = json.loads(
            (HERE / "preregistration.oauth.schema12.json").read_text()
        )
        aggregate = campaign.analyze([], preregistration, full_campaign=False)
        self.assertEqual(
            aggregate["comparisons"][0]["expected_pairs"],
            preregistration["analysis"]["required_complete_pairs"],
        )

    def test_schema13_registration_is_seven_turn_immutable_empirical_attempt(self):
        preregistration = json.loads(
            (HERE / "preregistration.oauth.schema13.json").read_text()
        )
        source_lock = json.loads((HERE / "official_sources.lock.json").read_text())
        campaign.verify_registration(preregistration, source_lock)
        plan = campaign.registered_plan(preregistration)
        self.assertEqual(len(plan), 6)
        self.assertEqual({item["campaign_schema_version"] for item in plan}, {13})
        self.assertEqual({item["expected_turn_count"] for item in plan}, {7})
        self.assertEqual({item["expected_boundary_count"] for item in plan}, {6})
        self.assertEqual(
            preregistration["idle_mechanism"]["boundary_wait_seconds"],
            [65, 65, 4200, 65, 20, 20],
        )
        self.assertEqual(preregistration["extension"]["new_repeat_indices"], [1, 2])

    def test_schema11_smoke_pair_selects_registered_repeat_zero_arms(self):
        prereg = json.loads((HERE / "preregistration.oauth.schema11.json").read_text())
        plan = campaign.registered_plan(prereg)
        args = type(
            "SmokePairArgs",
            (),
            {
                "smoke_pair": True,
                "adaptive_pilot": False,
                "repeat_index": [0],
                "suite": ["bfcl_v4_multi_turn_long_horizon"],
                "condition": ["forced_cache_burst"],
                "policy": ["none", "adaptive"],
                "repeat_limit": 1,
                "trajectory_limit": None,
                "smoke": True,
            },
        )()
        selected = campaign.selected_plan(plan, args)
        self.assertEqual([item["policy"] for item in selected], ["none", "adaptive"])
        self.assertEqual({item["repeat"] for item in selected}, {0})
        self.assertEqual(
            {(item["suite"], item["condition"]) for item in selected},
            {("bfcl_v4_multi_turn_long_horizon", "forced_cache_burst")},
        )

    def test_schema11_validator_requires_both_smoke_pair_members(self):
        prereg = json.loads((HERE / "preregistration.oauth.schema11.json").read_text())
        self.assertEqual(
            oauth_validator.expected_trajectory_ids(prereg, "smoke"),
            {
                "bfcl_v4_multi_turn_long_horizon.r0.forced_cache_burst.none",
                "bfcl_v4_multi_turn_long_horizon.r0.forced_cache_burst.adaptive",
            },
        )

    def test_schema12_registration_is_immutable_natural_expiry_probe(self):
        prereg = json.loads((HERE / "preregistration.oauth.schema12.json").read_text())
        lock = json.loads((HERE / "official_sources.lock.json").read_text())
        campaign.verify_registration(prereg, lock)
        plan = campaign.registered_plan(prereg)
        self.assertEqual(len(plan), 6)
        self.assertTrue(all(item["condition"] == "natural_expiry_probe" for item in plan))
        self.assertEqual(
            prereg["idle_mechanism"]["boundary_wait_seconds"],
            [65, 65, 660, 65, 20, 20, 20, 20, 20, 20, 20, 20, 20],
        )
        minimum_safe_wait = (
            prereg["idle_mechanism"]["cash_burst_ttl_seconds"]
            + prereg["idle_mechanism"]["cash_burst_safety_margin_seconds"]
            + prereg["idle_mechanism"]["scheduler_jitter_margin_seconds"]
        )
        for sequence in (1, 2, 4):
            self.assertGreaterEqual(
                prereg["idle_mechanism"]["boundary_wait_seconds"][sequence - 1],
                minimum_safe_wait,
            )
        self.assertEqual(prereg["controlled_cache_burst"]["marker_phase_mode"], "stable")
        self.assertEqual(
            oauth_schema12_validator.expected_trajectory_ids(prereg, "smoke"),
            {
                "bfcl_v4_multi_turn_long_horizon.r0.natural_expiry_probe.none",
                "bfcl_v4_multi_turn_long_horizon.r0.natural_expiry_probe.adaptive",
            },
        )


class AdaptiveGateTests(unittest.TestCase):
    def test_schema8_registration_rejects_wrong_category_flag(self):
        prereg = json.loads((HERE / "preregistration.json").read_text())
        lock = json.loads((HERE / "official_sources.lock.json").read_text())
        prereg["suites"][0]["task_category"] = "multi_turn_base"
        with self.assertRaises(ValueError):
            campaign.verify_registration(prereg, lock)

    def test_validator_rejects_missing_provider_counters(self):
        errors: list[str] = []
        validator.validate_metrics(
            {
                "available": True,
                "events": [{"event_kind": "request", "outcome": "success"}],
            },
            json.loads((HERE / "preregistration.json").read_text()),
            errors,
            "trajectory",
        )
        self.assertTrue(any("provider counters missing" in error for error in errors))

    def test_validator_rejects_missing_checkpoint_usage_partial_pairs_and_retries(self):
        records = []
        for repeat in range(3):
            records.append(
                complete_record(
                    suite="bfcl_v4_multi_turn_long_context",
                    repeat=repeat,
                    condition="forced_cache_burst",
                    policy="none",
                    tokens=100,
                    cost=1000,
                )
            )
            records.append(
                complete_record(
                    suite="bfcl_v4_multi_turn_long_context",
                    repeat=repeat,
                    condition="forced_cache_burst",
                    policy="adaptive",
                    tokens=70,
                    cost=700,
                )
            )
        errors: list[str] = []
        validator.validate_adaptive_pairs(records, errors)
        self.assertTrue(any("checkpoint usage" in error for error in errors))
        errors.clear()
        validator.validate_adaptive_pairs(records[:-1], errors)
        self.assertTrue(any("partial" in error for error in errors))
        errors.clear()
        validator.validate_adaptive_pairs(records + [records[0]], errors)
        self.assertTrue(any("duplicate" in error for error in errors))

    def test_paired_validator_requires_same_result_and_lower_total_cost(self):
        records = []
        for suite in ("bfcl_v4_multi_turn_long_context",):
            for repeat in range(3):
                for policy, cost in (("none", 1000), ("adaptive", 900)):
                    records.append(
                        {
                            **complete_record(
                                suite=suite,
                                repeat=repeat,
                                condition="forced_cache_burst",
                                policy=policy,
                                tokens=100,
                                cost=cost,
                            ),
                            "official_score": 1.0,
                        }
                    )
                    if policy == "adaptive" and repeat < 2:
                        records[-1]["provider_metrics"]["events"] = [
                            {"event_kind": "checkpoint", "outcome": "success"}
                        ]
        errors: list[str] = []
        validator.validate_adaptive_pairs(records, errors)
        self.assertEqual(errors, [])
        records[-1]["official_score"] = 0.0
        validator.validate_adaptive_pairs(records, errors)
        self.assertTrue(any("official score differs" in error for error in errors))

    def test_successful_checkpoint_counts_only_charged_successes(self):
        record = {
            "provider_metrics": {
                "events": [
                    {"event_kind": "checkpoint", "outcome": "success"},
                    {"event_kind": "checkpoint", "outcome": "schema_error"},
                    {"event_kind": "request", "outcome": "success"},
                ]
            }
        }
        self.assertEqual(validator.successful_checkpoints(record), 1)


class ProcessIsolationTests(unittest.TestCase):
    DESKTOP_APP_SERVER = (
        "48175 /Applications/ChatGPT.app/Contents/Resources/codex "
        "app-server --listen stdio://"
    )

    def test_stable_preexisting_desktop_app_server_passes(self):
        result = campaign.reconcile_process_snapshots(
            [self.DESKTOP_APP_SERVER], [self.DESKTOP_APP_SERVER]
        )
        self.assertTrue(result["complete"])
        self.assertEqual(result["residual_processes"], [])
        self.assertEqual(result["ambiguous_processes"], [])

    def test_unowned_campaign_app_server_churn_is_ignored(self):
        introduced = (
            "51234 /Users/test/.codex/bin/codex app-server --listen stdio://"
        )
        result = campaign.reconcile_process_snapshots(
            [self.DESKTOP_APP_SERVER], [self.DESKTOP_APP_SERVER, introduced]
        )
        self.assertTrue(result["complete"])
        self.assertEqual(result["new_processes"], [])
        self.assertEqual(result["residual_processes"], [])
        self.assertEqual(
            result["ignored_external_processes"]["after"],
            [self.DESKTOP_APP_SERVER, introduced],
        )

    def test_unowned_app_server_restart_is_ignored(self):
        changed = (
            "48175 /Applications/ChatGPT.app/Contents/Resources/codex "
            "app-server --listen tcp://127.0.0.1:1234"
        )
        result = campaign.reconcile_process_snapshots(
            [self.DESKTOP_APP_SERVER], [changed]
        )
        self.assertTrue(result["complete"])
        self.assertEqual(result["ambiguous_processes"], [])

        restarted = campaign.reconcile_process_snapshots(
            [self.DESKTOP_APP_SERVER], [
                "51234 /Applications/ChatGPT.app/Contents/Resources/codex "
                "app-server --listen stdio://"
            ]
        )
        self.assertTrue(restarted["complete"])
        self.assertEqual(restarted["ambiguous_processes"], [])

    def test_campaign_owned_process_drift_fails_closed(self):
        daemon = f"51234 {campaign.BIN} daemon"
        result = campaign.reconcile_process_snapshots([], [daemon])
        self.assertFalse(result["complete"])
        self.assertEqual(result["new_processes"], [daemon])
        self.assertEqual(result["residual_processes"], [daemon])

    def test_unavailable_snapshot_fails_closed(self):
        result = campaign.reconcile_process_snapshots(
            [campaign.PROCESS_SNAPSHOT_UNAVAILABLE], []
        )
        self.assertFalse(result["complete"])
        self.assertEqual(
            result["ambiguous_processes"],
            [{"reason": campaign.PROCESS_SNAPSHOT_UNAVAILABLE}],
        )
        self.assertEqual(
            campaign.exact_campaign_processes([campaign.PROCESS_SNAPSHOT_UNAVAILABLE]),
            [campaign.PROCESS_SNAPSHOT_UNAVAILABLE],
        )

    def test_daemon_preflight_remains_blocking(self):
        preregistration = json.loads((HERE / "preregistration.json").read_text())
        daemon = f"12345 {campaign.BIN} daemon"
        with tempfile.TemporaryDirectory() as temporary:
            calls = []

            def fake_runner(argv, **kwargs):
                calls.append(argv)
                return {"returncode": 0, "stdout": "", "stderr": ""}

            lifecycle, evidence = campaign.provision(
                Path(temporary),
                policy="none",
                condition="forced_cache_burst",
                preregistration=preregistration,
                process_baseline=[daemon],
                runner=fake_runner,
            )
        self.assertIsNone(lifecycle.daemon)
        self.assertEqual(calls, [])
        self.assertEqual(
            evidence["blocker"], "matching Cash Burst campaign process already exists"
        )


class BinaryFreshnessTests(unittest.TestCase):
    def _fixture(self) -> tuple[tempfile.TemporaryDirectory[str], Path, Path, Path]:
        temporary = tempfile.TemporaryDirectory()
        repo = Path(temporary.name)
        source = repo / "src" / "main.rs"
        binary = repo / "target" / "debug" / "cash-burst"
        source.parent.mkdir(parents=True)
        binary.parent.mkdir(parents=True)
        source.write_text("fn main() {}\n")
        binary.write_bytes(b"binary")
        return temporary, repo, source, binary

    def test_stale_binary_is_rejected_with_remediation(self):
        temporary, repo, source, binary = self._fixture()
        try:
            os.utime(source, ns=(2_000_000_000, 2_000_000_000))
            os.utime(binary, ns=(1_000_000_000, 1_000_000_000))
            evidence = campaign.binary_freshness(
                repo, binary, build_inputs=[source]
            )
        finally:
            temporary.cleanup()
        self.assertTrue(evidence["checked"])
        self.assertFalse(evidence["fresh"])
        self.assertIn("older than", evidence["blocker"])
        self.assertIn("cargo build --bin cash-burst", evidence["remediation"])

    def test_tracked_input_discovery_is_deterministic_and_repo_relative(self):
        result = campaign.subprocess.CompletedProcess(
            ["git", "ls-files"],
            0,
            stdout=(
                b"src/z.rs\0Cargo.toml\0build.rs\0Cargo.lock\0src/a.rs\0"
                b"tests/proxy_integration.rs\0"
            ),
            stderr=b"",
        )
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            campaign.subprocess, "run", return_value=result
        ):
            repo = Path(temporary)
            paths = campaign.tracked_rust_build_inputs(repo)
        self.assertEqual(
            [path.relative_to(repo).as_posix() for path in paths],
            ["Cargo.lock", "Cargo.toml", "build.rs", "src/a.rs", "src/z.rs"],
        )

    def test_current_binary_passes_without_touching_real_artifacts(self):
        temporary, repo, source, binary = self._fixture()
        try:
            os.utime(source, ns=(1_000_000_000, 1_000_000_000))
            os.utime(binary, ns=(2_000_000_000, 2_000_000_000))
            before = (source.stat().st_mtime_ns, binary.stat().st_mtime_ns)
            evidence = campaign.binary_freshness(
                repo, binary, build_inputs=[source]
            )
            after = (source.stat().st_mtime_ns, binary.stat().st_mtime_ns)
        finally:
            temporary.cleanup()
        self.assertTrue(evidence["checked"])
        self.assertTrue(evidence["fresh"])
        self.assertEqual(before, after)


class LifecycleTests(unittest.TestCase):
    def test_cleanup_accepts_stable_preexisting_app_server_baseline(self):
        baseline = [ProcessIsolationTests.DESKTOP_APP_SERVER]
        with tempfile.TemporaryDirectory() as temporary:
            lifecycle = campaign.Lifecycle(
                root=Path(temporary),
                env={"HOME": str(Path(temporary) / "home")},
                installed=False,
            )

            def fake_runner(argv, **kwargs):
                return {"returncode": 0, "stdout": "", "stderr": ""}

            with (
                patch.object(
                    campaign,
                    "launchd_status",
                    return_value={"returncode": 113, "stdout": "", "stderr": ""},
                ),
                patch.object(campaign, "process_snapshot", return_value=baseline),
            ):
                result = campaign.cleanup(
                    lifecycle,
                    process_baseline=baseline,
                    runner=fake_runner,
                )
        self.assertTrue(result["complete"])
        self.assertTrue(result["process_isolation"]["complete"])
        self.assertEqual(result["processes_after"], [])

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
