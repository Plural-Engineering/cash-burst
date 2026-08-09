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
from adapters.bfcl.driver import (
    APP_SERVER_RUNTIME_ISOLATION_OVERRIDES,
    app_server_argv,
    app_server_environment,
    app_server_runtime_provenance,
)
import adapters.bfcl_adapter as bfcl_adapter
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

    def test_long_horizon_preserves_registered_boundary_waits(self) -> None:
        waits = [65, 65, 660, 65] + [20] * 9
        captured: dict[str, object] = {}
        original_invoke = bfcl_adapter._invoke
        try:
            bfcl_adapter._invoke = lambda **kwargs: captured.update(kwargs) or kwargs
            bfcl_adapter.run_long_horizon_official(
                runtime_dir="/tmp/runtime",
                artifact_dir="/tmp/artifacts",
                endpoint="http://127.0.0.1:21111/v1",
                codex_home="/tmp/codex-home",
                boundary_wait_seconds=waits,
                task_selectors=[
                    "multi_turn_long_context/multi_turn_long_context_109",
                    "multi_turn_base/multi_turn_base_131",
                ],
            )
        finally:
            bfcl_adapter._invoke = original_invoke
        self.assertEqual(captured["config"]["boundary_wait_seconds"], waits)  # type: ignore[index]

    def test_long_horizon_accepts_registered_timeout(self) -> None:
        captured: dict[str, object] = {}
        original_invoke = bfcl_adapter._invoke
        try:
            bfcl_adapter._invoke = lambda **kwargs: captured.update(kwargs) or kwargs
            bfcl_adapter.run_long_horizon_official(
                runtime_dir="/tmp/runtime",
                artifact_dir="/tmp/artifacts",
                endpoint="http://127.0.0.1:21111/v1",
                codex_home="/tmp/codex-home",
                timeout_seconds=5875,
                task_selectors=[
                    "multi_turn_long_context/multi_turn_long_context_109",
                ],
            )
        finally:
            bfcl_adapter._invoke = original_invoke
        self.assertEqual(captured["timeout"], 5875)

    def test_scrubber_redacts_credentials_and_bounds_output(self) -> None:
        value = scrub("password=fixture-secret api_key:other-secret")
        self.assertNotIn("fixture-secret", value)
        self.assertNotIn("other-secret", value)
        self.assertLessEqual(len(scrub("x" * 100_000)), 32_000)


class AppServerIsolationTests(unittest.TestCase):
    def test_app_server_argv_is_deterministic_and_provider_only(self) -> None:
        endpoint = "http://127.0.0.1:21111/v1"
        expected = app_server_argv(Path("/opt/codex"), endpoint)
        self.assertEqual(app_server_argv(Path("/opt/codex"), endpoint), expected)
        self.assertEqual(expected[:4], ["/opt/codex", "app-server", "--listen", "stdio://"])
        config_values = [
            expected[index + 1]
            for index, value in enumerate(expected[:-1])
            if value == "-c"
        ]
        self.assertIn('model_provider="cash_burst"', config_values)
        self.assertIn('model_providers.cash_burst.name="Cash Burst"', config_values)
        self.assertIn(
            'model_providers.cash_burst.base_url="http://127.0.0.1:21111/v1"',
            config_values,
        )
        self.assertIn('model_providers.cash_burst.wire_api="responses"', config_values)
        self.assertIn("model_providers.cash_burst.requires_openai_auth=true", config_values)
        self.assertIn("model_providers.cash_burst.supports_websockets=false", config_values)
        for override in APP_SERVER_RUNTIME_ISOLATION_OVERRIDES:
            self.assertIn(override, config_values)
        self.assertNotIn("CODEX_HOME", expected)

    def test_environment_preserves_auth_lookup_without_mutation_or_credential_copy(self) -> None:
        original = {
            "CODEX_HOME": "/existing/auth-home",
            "CASH_BURST_EVAL_BOUNDARY_URL": "http://127.0.0.1:21111/control/secret",
            "CASH_BURST_EVAL_BOUNDARY_SECRET": "fixture-secret",
            "PATH": "/usr/bin",
        }
        environment = app_server_environment(original)
        self.assertEqual(environment["CODEX_HOME"], "/existing/auth-home")
        self.assertEqual(environment["PATH"], "/usr/bin")
        self.assertNotIn("CASH_BURST_EVAL_BOUNDARY_URL", environment)
        self.assertNotIn("CASH_BURST_EVAL_BOUNDARY_SECRET", environment)
        self.assertEqual(
            original["CODEX_HOME"], "/existing/auth-home", "input auth environment mutated"
        )

    def test_provenance_proves_runtime_isolation_and_credential_boundary(self) -> None:
        provenance = app_server_runtime_provenance()
        self.assertEqual(provenance["mcp_servers"], {})
        self.assertEqual(provenance["plugins"], {})
        self.assertFalse(provenance["analytics_enabled"])
        self.assertFalse(provenance["inherited_user_services"])
        self.assertEqual(
            provenance["argv_overrides"], list(APP_SERVER_RUNTIME_ISOLATION_OVERRIDES)
        )
        self.assertEqual(
            provenance["credential_handling"],
            {
                "copies_credentials": False,
                "mutates_codex_home": False,
                "uses_existing_auth_lookup": True,
            },
        )


if __name__ == "__main__":
    unittest.main()
