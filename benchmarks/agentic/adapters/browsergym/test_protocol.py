from __future__ import annotations

import json
import unittest

from .protocol import (
    BROWSERGYM_COMMIT,
    MINIWOB_COMMIT,
    PLAYWRIGHT_VERSION,
    ProtocolError,
    official_result,
    parse_action,
    parse_plan,
    verify_provenance,
)


class ProtocolTests(unittest.TestCase):
    def test_accepts_schema_constrained_plan_and_click(self):
        self.assertEqual(
            parse_plan('{"plan":"Click the only button."}'), "Click the only button."
        )
        self.assertEqual(parse_action('{"action":"click(\\"42\\")"}'), 'click("42")')

    def test_rejects_markdown_extra_fields_and_non_click_actions(self):
        bad = [
            '```json\n{"action":"click(\\"42\\")"}\n```',
            '{"action":"click(\\"42\\")","success":true}',
            '{"action":"noop()"}',
            '{"action":"click(target)"}',
            '{"action":"click(\\"42\\"); noop()"}',
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                parse_action(value)

    def test_result_uses_only_binary_official_reward(self):
        self.assertEqual(
            official_result(
                reward=1.0,
                terminated=True,
                truncated=False,
                steps=1,
                session_id="session",
            )["official_success"],
            True,
        )
        self.assertEqual(
            official_result(
                reward=0.0,
                terminated=False,
                truncated=False,
                steps=2,
                session_id="session",
            )["official_success"],
            False,
        )
        with self.assertRaises(ProtocolError):
            official_result(
                reward=0.5,
                terminated=True,
                truncated=False,
                steps=1,
                session_id=None,
            )

    def test_provenance_requires_both_clean_exact_revisions(self):
        value = {
            "schema_version": 1,
            "browsergym": {
                "commit": BROWSERGYM_COMMIT,
                "remote": "https://github.com/ServiceNow/BrowserGym.git",
                "dirty": False,
            },
            "miniwob": {
                "commit": MINIWOB_COMMIT,
                "remote": "https://github.com/Farama-Foundation/miniwob-plusplus.git",
                "dirty": False,
            },
            "task": "miniwob.click-test",
            "python": "CPython 3.11.13",
            "packages": [
                "browsergym-core==0.9.0",
                "browsergym-miniwob==0.9.0",
                f"playwright=={PLAYWRIGHT_VERSION}",
            ],
            "playwright_browsers_path": "/isolated/playwright",
        }
        self.assertEqual(verify_provenance(json.loads(json.dumps(value))), value)
        value["browsergym"]["dirty"] = True
        with self.assertRaises(ProtocolError):
            verify_provenance(value)


if __name__ == "__main__":
    unittest.main()
