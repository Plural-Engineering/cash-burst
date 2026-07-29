from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "harbor_adapter.py"
SPEC = importlib.util.spec_from_file_location("cash_burst_harbor_adapter", MODULE_PATH)
assert SPEC and SPEC.loader
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)


class HarborAdapterTests(unittest.TestCase):
    def test_command_pins_external_agent_and_routes_codex_through_endpoint(self):
        command = adapter.build_harbor_command(
            harbor_binary=Path("/tmp/venv/bin/harbor"),
            source=Path("/tmp/source"),
            jobs_dir=Path("/tmp/jobs"),
            endpoint="http://127.0.0.1:21777/v1",
            session_label="terminal-bench.none.0",
            codex_home=Path("/host/codex"),
            codex_binary=Path("/opt/homebrew/bin/codex"),
            model="gpt-5.6-terra",
            idle_seconds=16,
            max_steps=4,
        )
        self.assertEqual(command[:2], ["/tmp/venv/bin/harbor", "run"])
        self.assertIn(adapter.AGENT_IMPORT_PATH, command)
        self.assertIn("/tmp/source/examples/tasks/hello-world", command)
        self.assertIn("endpoint=http://127.0.0.1:21777/v1", command)
        self.assertIn("session_label=terminal-bench.none.0", command)
        self.assertIn("/app/hello.txt", command)
        self.assertNotIn("Authorization", " ".join(command))
        self.assertNotIn("auth.json", " ".join(command))

    def _fixture(self, root: Path, reward: float) -> Path:
        job = root / "job"
        trial_name = "hello-world__cash-burst"
        trial = {
            "trial_name": trial_name,
            "finished_at": "2026-07-29T00:00:00Z",
            "exception_info": None,
            "config": {
                "agent": {
                    "import_path": adapter.AGENT_IMPORT_PATH,
                }
            },
            "agent_info": {"name": "cash-burst-codex-external"},
            "agent_result": {
                "metadata": {
                    "codex_thread_id": "019faefa-0629-7902-88ec-1a8cee0fe391",
                    "cash_burst_session_label": "terminal-bench.test.none",
                    "container_commands": 1,
                    "all_model_calls_via_cash_burst": True,
                }
            },
            "verifier_result": {"rewards": {"reward": reward}},
        }
        (job / trial_name / "verifier").mkdir(parents=True)
        (job / trial_name / "artifacts").mkdir()
        (job / "result.json").write_text(
            json.dumps(
                {
                    "finished_at": "2026-07-29T00:00:00Z",
                    "stats": {
                        "n_completed_trials": 1,
                        "n_errored_trials": 0,
                    },
                }
            )
        )
        (job / trial_name / "result.json").write_text(json.dumps(trial))
        (job / trial_name / "verifier" / "reward.txt").write_text(f"{reward}\n")
        (job / trial_name / "verifier" / "test-stdout.txt").write_text(
            "official test output\n"
        )
        (job / trial_name / "verifier" / "ctrf.json").write_text("{}\n")
        (job / trial_name / "artifacts" / "hello.txt").write_text("Hello, world!\n")
        return job

    def test_parses_unchanged_raw_success_reward(self):
        with tempfile.TemporaryDirectory() as temporary:
            parsed = adapter.parse_official_result(self._fixture(Path(temporary), 1.0))
        self.assertIs(parsed["official_success"], True)
        self.assertEqual(parsed["reward"], 1.0)
        self.assertTrue(parsed["raw_reward"].endswith("reward.txt"))

    def test_preserves_official_failure_as_false(self):
        with tempfile.TemporaryDirectory() as temporary:
            parsed = adapter.parse_official_result(self._fixture(Path(temporary), 0.0))
        self.assertIs(parsed["official_success"], False)
        self.assertEqual(parsed["reward"], 0.0)

    def test_fails_closed_when_raw_and_result_rewards_disagree(self):
        with tempfile.TemporaryDirectory() as temporary:
            job = self._fixture(Path(temporary), 1.0)
            next(job.glob("*/verifier/reward.txt")).write_text("0\n")
            with self.assertRaisesRegex(adapter.AdapterError, "disagree"):
                adapter.parse_official_result(job)

    def test_task_manifest_is_content_addressed_and_deterministic(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "a").write_text("one")
            (root / "nested").mkdir()
            (root / "nested" / "b").write_text("two")
            first = adapter._tree_manifest(root)
            second = adapter._tree_manifest(root)
            self.assertEqual(first, second)
            (root / "nested" / "b").write_text("changed")
            self.assertNotEqual(
                first["tree_sha256"], adapter._tree_manifest(root)["tree_sha256"]
            )

    def test_rejects_non_loopback_or_wrong_api_path(self):
        for endpoint in (
            "https://127.0.0.1:1/v1",
            "http://example.com:1/v1",
            "http://127.0.0.1:1/other",
            "http://user:secret@127.0.0.1:1/v1",
        ):
            with (
                self.subTest(endpoint=endpoint),
                self.assertRaises(adapter.AdapterError),
            ):
                adapter.validate_endpoint(endpoint)


if __name__ == "__main__":
    unittest.main()
