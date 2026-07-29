"""Pure validation helpers for official BrowserGym results and model actions."""

from __future__ import annotations

import ast
import json
import math
from typing import Any

BROWSERGYM_COMMIT = "eac373ce1434a317d640e730fe4222eb2082e13c"
MINIWOB_COMMIT = "7fd85d71a4b60325c6585396ec4f48377d049838"
TASK_NAME = "miniwob.click-test"
# BrowserGym v0.9.0 declares playwright~=1.39 (the compatible 1.x range).
# The old 1.39 Chromium exits with SIGTRAP on macOS 26, so this exact current
# compatible release is pinned instead of allowing resolver drift.
PLAYWRIGHT_VERSION = "1.61.0"


class ProtocolError(ValueError):
    """Raised when an upstream or model result cannot be used safely."""


def parse_plan(raw: str) -> str:
    value = _json_object(raw, {"plan"})
    plan = value["plan"]
    if not isinstance(plan, str) or not plan.strip() or len(plan) > 512:
        raise ProtocolError("plan must be a non-empty string of at most 512 characters")
    return plan.strip()


def parse_action(raw: str) -> str:
    value = _json_object(raw, {"action"})
    action = value["action"]
    if not isinstance(action, str) or len(action) > 256:
        raise ProtocolError("action must be a string of at most 256 characters")
    try:
        node = ast.parse(action, mode="eval")
    except SyntaxError as exc:
        raise ProtocolError("action is not a Python expression") from exc
    call = node.body
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        raise ProtocolError("action must be one function call")
    if call.func.id != "click" or call.keywords or len(call.args) != 1:
        raise ProtocolError("click-test permits exactly click(<bid>)")
    bid = call.args[0]
    if not isinstance(bid, ast.Constant) or not isinstance(bid.value, str):
        raise ProtocolError("click bid must be a string literal")
    if not bid.value or len(bid.value) > 128:
        raise ProtocolError("click bid must be a non-empty bounded string")
    if any(not (char.isalnum() or char in "_-") for char in bid.value):
        raise ProtocolError("click bid contains unsupported characters")
    return action


def official_result(
    *,
    reward: Any,
    terminated: Any,
    truncated: Any,
    steps: int,
    session_id: str | None,
) -> dict[str, Any]:
    try:
        value = float(reward)
    except (TypeError, ValueError) as exc:
        raise ProtocolError("official environment reward is not numeric") from exc
    if not math.isfinite(value) or value not in (0.0, 1.0):
        raise ProtocolError("click-test official reward must be binary")
    if type(terminated) is not bool or type(truncated) is not bool:
        raise ProtocolError("environment terminal flags must be booleans")
    if not isinstance(steps, int) or steps < 1:
        raise ProtocolError("at least one official environment step is required")
    return {
        "status": "complete_official_reward",
        "official_reward": value,
        # BrowserGym MiniWoB maps RAW_REWARD_GLOBAL > 0 directly to this
        # binary reward. No DOM state or model answer is used as a scorer.
        "official_success": value == 1.0,
        "terminated": terminated,
        "truncated": truncated,
        "steps": steps,
        "codex_session_id": session_id,
        "score_source": "BrowserGym MiniWoB++ environment reward",
    }


def verify_provenance(value: dict[str, Any]) -> dict[str, Any]:
    required = {
        "schema_version",
        "browsergym",
        "miniwob",
        "task",
        "python",
        "packages",
        "playwright_browsers_path",
    }
    if set(value) != required:
        raise ProtocolError("provenance fields are incomplete or unexpected")
    if value["schema_version"] != 1 or value["task"] != TASK_NAME:
        raise ProtocolError("provenance schema or task mismatch")
    _verify_source(value["browsergym"], BROWSERGYM_COMMIT, "BrowserGym")
    _verify_source(value["miniwob"], MINIWOB_COMMIT, "MiniWoB++")
    if not isinstance(value["python"], str) or not value["python"]:
        raise ProtocolError("missing Python provenance")
    if not isinstance(value["packages"], list) or not value["packages"]:
        raise ProtocolError("missing package freeze provenance")
    expected_packages = {
        "browsergym-core==0.9.0",
        "browsergym-miniwob==0.9.0",
        f"playwright=={PLAYWRIGHT_VERSION}",
    }
    if not expected_packages <= set(value["packages"]):
        raise ProtocolError(
            "runtime package provenance does not match the adapter pins"
        )
    if not isinstance(value["playwright_browsers_path"], str):
        raise ProtocolError("missing Playwright browser provenance")
    return value


def _verify_source(value: Any, commit: str, label: str) -> None:
    if not isinstance(value, dict):
        raise ProtocolError(f"{label} provenance is not an object")
    if value.get("commit") != commit or value.get("dirty") is not False:
        raise ProtocolError(f"{label} source is not the exact clean pinned revision")
    if not isinstance(value.get("remote"), str) or not value["remote"]:
        raise ProtocolError(f"{label} remote provenance is missing")


def _json_object(raw: str, keys: set[str]) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError("model output is not one JSON object") from exc
    if not isinstance(value, dict) or set(value) != keys:
        raise ProtocolError(f"model output must contain exactly {sorted(keys)}")
    return value
