from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from adapters.bfcl.protocol import (
    BFCL_RELEASE,
    BFCL_WHEEL_SHA256,
    SOURCE_REVISION,
    TASK_ID,
    TASK_SELECTOR,
    LEGACY_TASK_SELECTOR,
    task_spec,
    ProtocolError,
    action_to_official_call,
    canonical_json_sha256,
    load_jsonl_entry,
    scrub,
    validate_action,
    validate_endpoint,
    validate_idle_seconds,
)
from adapters.bfcl_adapter import clone_commands


TOOLS = {
    "ls": {
        "name": "ls",
        "parameters": {
            "type": "dict",
            "properties": {
                "a": {"type": "boolean", "default": False},
            },
            "required": [],
        },
    },
    "tail": {
        "name": "tail",
        "parameters": {
            "type": "dict",
            "properties": {
                "file_name": {"type": "string"},
                "lines": {"type": "integer", "default": 10},
            },
            "required": ["file_name"],
        },
    },
}


class ProtocolTests(unittest.TestCase):
    def test_release_and_task_are_exactly_pinned(self) -> None:
        self.assertEqual(BFCL_RELEASE, "2026.3.23")
        self.assertRegex(SOURCE_REVISION, r"^[0-9a-f]{40}$")
        self.assertRegex(BFCL_WHEEL_SHA256, r"^[0-9a-f]{64}$")
        self.assertEqual(TASK_ID, "multi_turn_long_context_109")
        self.assertEqual(TASK_SELECTOR, "multi_turn_long_context/multi_turn_long_context_109")
        long = task_spec(TASK_SELECTOR)
        self.assertEqual(long["task_id"], "multi_turn_long_context_109")
        self.assertEqual(long["turn_count"], 7)
        self.assertEqual(long["classes"], ("TwitterAPI", "TradingBot"))
        self.assertTrue(long["long_context"])
        self.assertEqual(task_spec(LEGACY_TASK_SELECTOR)["long_context"], False)
        with self.assertRaises(ProtocolError):
            task_spec("multi_turn_base/not-registered")

    def test_loopback_endpoint_is_required(self) -> None:
        self.assertEqual(
            validate_endpoint("http://127.0.0.1:21111/v1"),
            "http://127.0.0.1:21111/v1",
        )
        self.assertEqual(
            validate_endpoint("http://[::1]:21111/v1/"),
            "http://[::1]:21111/v1",
        )
        for invalid in (
            "https://127.0.0.1:21111/v1",
            "http://example.com:21111/v1",
            "http://user:secret@127.0.0.1:21111/v1",
            "http://127.0.0.1/v1",
            "http://127.0.0.1:21111/other",
            "http://127.0.0.1:21111/v1?token=secret",
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ProtocolError):
                    validate_endpoint(invalid)

    def test_idle_duration_is_bounded_and_finite(self) -> None:
        self.assertEqual(validate_idle_seconds(18), 18.0)
        for invalid in (-1, 3601, float("inf"), float("nan"), True, "18"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ProtocolError):
                    validate_idle_seconds(invalid)  # type: ignore[arg-type]

    def test_tool_action_is_strictly_validated_and_converted(self) -> None:
        action = validate_action(
            {
                "kind": "tool",
                "tool_name": "tail",
                "arguments_json": '{"file_name":"log.txt","lines":20}',
            },
            TOOLS,
        )
        self.assertEqual(
            action_to_official_call(action),
            "tail(file_name='log.txt',lines=20)",
        )
        self.assertEqual(
            validate_action(
                {"kind": "done", "tool_name": "", "arguments_json": ""},
                TOOLS,
            ),
            {"kind": "done"},
        )

    def test_malformed_tool_actions_fail_closed(self) -> None:
        invalid = (
            {
                "kind": "tool",
                "tool_name": "unknown",
                "arguments_json": "{}",
            },
            {
                "kind": "tool",
                "tool_name": "tail",
                "arguments_json": '{"lines":20}',
            },
            {
                "kind": "tool",
                "tool_name": "tail",
                "arguments_json": '{"file_name":"log.txt","extra":1}',
            },
            {
                "kind": "tool",
                "tool_name": "tail",
                "arguments_json": '{"file_name":"log.txt","lines":"20"}',
            },
            {
                "kind": "done",
                "tool_name": "ls",
                "arguments_json": "{}",
            },
        )
        for action in invalid:
            with self.subTest(action=action):
                with self.assertRaises(ProtocolError):
                    validate_action(action, TOOLS)

    def test_jsonl_selection_requires_one_exact_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "data.json"
            path.write_text(
                "\n".join(
                    json.dumps(item)
                    for item in (
                        {"id": "other", "value": 1},
                        {"id": TASK_ID, "value": 2},
                    )
                )
                + "\n"
            )
            selected = load_jsonl_entry(path, TASK_ID)
            self.assertEqual(selected, {"id": TASK_ID, "value": 2})
            self.assertEqual(
                canonical_json_sha256(selected),
                canonical_json_sha256({"value": 2, "id": TASK_ID}),
            )
            with self.assertRaises(ProtocolError):
                load_jsonl_entry(path, "missing")

    def test_clone_contract_fetches_only_the_exact_commit(self) -> None:
        commands = clone_commands(Path("/tmp/registered-bfcl"))
        self.assertEqual(commands[0], ["git", "init", "/tmp/registered-bfcl"])
        self.assertIn(SOURCE_REVISION, commands[2])
        self.assertEqual(commands[-1][-1], "FETCH_HEAD")

    def test_scrubber_redacts_credentials_and_bounds_output(self) -> None:
        value = scrub("password=fixture-secret api_key:other-secret")
        self.assertNotIn("fixture-secret", value)
        self.assertNotIn("other-secret", value)
        self.assertLessEqual(len(scrub("x" * 100_000)), 32_000)


if __name__ == "__main__":
    unittest.main()
