from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


HERE = Path(__file__).resolve().parent
adapter = load_module("cash_burst_tau2_adapter", HERE.parent / "tau2_adapter.py")
driver = load_module("cash_burst_tau2_driver", HERE / "driver.py")


class Tau2AdapterContractTests(unittest.TestCase):
    def test_clone_commands_fetch_only_exact_revision(self):
        repo = Path("/tmp/isolated-tau2")
        revision = "a" * 40
        self.assertEqual(
            adapter.clone_commands(repo, revision),
            [
                ["git", "init", str(repo)],
                [
                    "git",
                    "-C",
                    str(repo),
                    "remote",
                    "add",
                    "origin",
                    adapter.SOURCE_URL,
                ],
                [
                    "git",
                    "-C",
                    str(repo),
                    "fetch",
                    "--depth",
                    "1",
                    "origin",
                    revision,
                ],
                ["git", "-C", str(repo), "checkout", "--detach", "FETCH_HEAD"],
            ],
        )

    def test_revision_and_endpoint_fail_closed(self):
        with self.assertRaises(adapter.AdapterFailure):
            adapter.validate_revision("v1.0.1")
        with self.assertRaises(adapter.AdapterFailure):
            adapter.validate_endpoint("https://example.com/v1")
        with self.assertRaises(adapter.AdapterFailure):
            adapter.validate_endpoint("http://127.0.0.1/v1")
        self.assertEqual(
            adapter.validate_endpoint("http://127.0.0.1:21000/v1"),
            "http://127.0.0.1:21000/v1",
        )

    def test_session_provenance_is_one_way_and_auth_is_scrubbed(self):
        raw = "trajectory-secret"
        fingerprint = adapter.session_fingerprint(raw)
        self.assertEqual(fingerprint, hashlib.sha256(raw.encode()).hexdigest()[:20])
        self.assertNotIn(raw, fingerprint)
        scrubbed = adapter.scrub(
            "Authorization: Bearer-secret access_token=token refresh_token='again' api_key:key"
        )
        self.assertNotIn("Bearer-secret", scrubbed)
        self.assertNotIn("=token", scrubbed)
        self.assertNotIn("again", scrubbed)
        self.assertNotIn(":key", scrubbed)

    def test_result_contract_cannot_infer_score(self):
        args = argparse.Namespace(revision="b" * 40)
        result = adapter._empty_result(args, "fingerprint")
        self.assertIsNone(result["official_success"])
        self.assertIsNone(result["task_reward"])
        self.assertEqual(result["official_scorer"], adapter.OFFICIAL_SCORER)
        self.assertEqual(result["task_selector"], adapter.TASK_SELECTOR)

    def test_cli_help_documents_caller_contract(self):
        help_text = adapter.make_parser().format_help()
        self.assertIn("--endpoint", help_text)
        self.assertIn("--session-id", help_text)
        self.assertIn("unchanged fresh-task scorer", help_text)

    def test_invalid_revision_writes_machine_readable_incomplete_result(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "artifacts"
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = adapter.main(
                    [
                        "--artifact-dir",
                        str(out),
                        "--endpoint",
                        "http://127.0.0.1:21000/v1",
                        "--session-id",
                        "trajectory",
                        "--revision",
                        "not-a-commit",
                    ]
                )
            self.assertEqual(code, 2)
            payload = json.loads((out / "adapter_result.json").read_text())
            self.assertEqual(payload["status"], "incomplete_invalid_input")
            self.assertIsNone(payload["official_success"])
            self.assertEqual(json.loads(stdout.getvalue())["status"], payload["status"])


class Tau2DriverParsingTests(unittest.TestCase):
    def test_enum_value_uses_wire_value(self):
        class Reason:
            value = "user_stop"

        self.assertEqual(driver.enum_value(Reason()), "user_stop")

    def test_message_action_is_strict(self):
        value = {
            "kind": "message",
            "content": "Hello",
            "tool_name": "",
            "arguments_json": "",
        }
        self.assertEqual(
            driver.validate_action(value, {"create_task"}),
            {"kind": "message", "content": "Hello"},
        )
        value["tool_name"] = "create_task"
        with self.assertRaises(driver.DriverFailure):
            driver.validate_action(value, {"create_task"})

    def test_tool_action_parses_only_available_tool_and_object_arguments(self):
        value = {
            "kind": "tool",
            "content": "",
            "tool_name": "create_task",
            "arguments_json": '{"title":"test"}',
        }
        self.assertEqual(
            driver.validate_action(value, {"create_task"}),
            {
                "kind": "tool",
                "tool_name": "create_task",
                "arguments": {"title": "test"},
            },
        )
        with self.assertRaises(driver.DriverFailure):
            driver.validate_action(value, {"other"})
        value["arguments_json"] = "[]"
        with self.assertRaises(driver.DriverFailure):
            driver.validate_action(value, {"create_task"})

    def test_compact_message_omits_raw_provider_metadata(self):
        class Role:
            value = "tool"

        class Message:
            role = Role()
            id = "call-1"
            content = "ok"
            requestor = "assistant"
            error = False

            def __init__(self):
                self.raw_data = {"authorization": "must-not-serialize"}

        payload = driver.compact_message(Message())
        self.assertEqual(
            payload,
            {
                "role": "tool",
                "id": "call-1",
                "content": "ok",
                "requestor": "assistant",
            },
        )
        self.assertNotIn("raw_data", payload)

    def test_retriable_turn_errors_are_not_terminal_and_ids_are_not_reported(self):
        retry = {
            "willRetry": True,
            "threadId": "raw-thread",
            "turnId": "raw-turn",
            "error": {"message": "reconnecting"},
        }
        self.assertIsNone(driver.terminal_turn_error(retry))
        terminal = {
            "willRetry": False,
            "threadId": "raw-thread",
            "turnId": "raw-turn",
            "error": {
                "message": "connection failed",
                "codexErrorInfo": {"responseStreamDisconnected": {}},
            },
        }
        rendered = driver.terminal_turn_error(terminal)
        self.assertIn("connection failed", rendered)
        self.assertNotIn("raw-thread", rendered)
        self.assertNotIn("raw-turn", rendered)


if __name__ == "__main__":
    unittest.main()
