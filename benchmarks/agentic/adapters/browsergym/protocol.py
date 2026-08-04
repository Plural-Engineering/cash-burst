"""Pure validation helpers for official BrowserGym results and model actions."""

from __future__ import annotations

import ast
import hashlib
import json
import math
from pathlib import Path
from typing import Any

BROWSERGYM_COMMIT = "eac373ce1434a317d640e730fe4222eb2082e13c"
MINIWOB_COMMIT = "7fd85d71a4b60325c6585396ec4f48377d049838"
TASK_NAME = "miniwob.click-test"
# The long-horizon lane deliberately uses only three deterministic MiniWoB++
# tasks.  Keep the order and action counts in one immutable protocol module so
# the driver, runner, and proof code cannot silently drift apart.
LONG_HORIZON_TASKS = (
    "miniwob.click-button-sequence",
    "miniwob.click-checkboxes-large",
    "miniwob.click-menu-2",
)
LONG_HORIZON_TASK_STEPS = {
    "miniwob.click-button-sequence": 2,
    "miniwob.click-checkboxes-large": 13,
    "miniwob.click-menu-2": 2,
}
LONG_HORIZON_TOTAL_STEPS = sum(LONG_HORIZON_TASK_STEPS.values())
LONG_HORIZON_BOUNDARY_COUNT = LONG_HORIZON_TOTAL_STEPS - 1
LONG_HORIZON_SEED = 42
# These are hashes of the exact upstream task payloads at the registered
# BrowserGym/MiniWoB revisions.  They are checked at runtime and persisted in
# provenance, rather than relying on a task name alone.
LONG_HORIZON_TASK_HTML_SHA256 = {
    "miniwob.click-button-sequence":
        "6e47da84af1abd96b52866b3547725f9256d89ae5a349230858a59fb70cb2d06",
    "miniwob.click-checkboxes-large":
        "f7a500a6466bfe8650f8090187c9f798857fc9d61cbd3be08c52931cfe756cba",
    "miniwob.click-menu-2":
        "c6002c55f68d649395e05a94187de23d73ec62eeec981cc3a1b6cf851735f845",
}
LONG_HORIZON_TASK_HTML_PATH = {
    task: f"miniwob/html/miniwob/{task.removeprefix('miniwob.')}.html"
    for task in LONG_HORIZON_TASKS
}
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


def verify_long_horizon_provenance(value: dict[str, Any]) -> dict[str, Any]:
    """Validate the immutable identity contract for the 17-action lane.

    This validator is intentionally independent from the short click-test
    schema.  It rejects missing task order, source revisions, exact HTML
    hashes, package pins, or action/boundary counts before a score can be used.
    """

    required = {
        "schema_version",
        "browsergym",
        "miniwob",
        "tasks",
        "seed",
        "python",
        "packages",
        "playwright_browsers_path",
        "official_scorer",
        "registered_action_turn_count",
        "registered_boundary_count",
        "task_records",
    }
    optional = {
        "session_fingerprint",
        "persistent_thread",
        "provider_turn_count",
        "boundary_signal_count",
        "synthetic_turn_count",
        "observed_idle_seconds",
        "task_scores",
        "app_server_runtime_isolation",
    }
    if not required <= set(value) or set(value) - required - optional:
        raise ProtocolError(
            "long-horizon provenance fields are incomplete or unexpected"
        )
    if value["schema_version"] != 1:
        raise ProtocolError("long-horizon provenance schema mismatch")
    if value["seed"] != LONG_HORIZON_SEED:
        raise ProtocolError("long-horizon seed drifted from the registration")
    if value["tasks"] != [*LONG_HORIZON_TASKS]:
        raise ProtocolError("long-horizon task order drifted from the registration")
    if value["registered_action_turn_count"] != LONG_HORIZON_TOTAL_STEPS:
        raise ProtocolError("long-horizon action count is not exactly 17")
    if value["registered_boundary_count"] != LONG_HORIZON_BOUNDARY_COUNT:
        raise ProtocolError("long-horizon boundary count is not exactly 16")
    if value["official_scorer"] != "BrowserGym MiniWoB++ environment reward":
        raise ProtocolError("long-horizon scorer is not the official environment")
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
        raise ProtocolError("long-horizon package provenance does not match pins")
    if not isinstance(value["playwright_browsers_path"], str) or not value[
        "playwright_browsers_path"
    ]:
        raise ProtocolError("missing Playwright browser provenance")
    task_records = value["task_records"]
    if not isinstance(task_records, list) or len(task_records) != len(LONG_HORIZON_TASKS):
        raise ProtocolError("long-horizon task records are malformed")
    for record, task in zip(task_records, LONG_HORIZON_TASKS, strict=True):
        if not isinstance(record, dict) or record.get("task") != task:
            raise ProtocolError("long-horizon task record order drifted")
        if record.get("html_sha256") != LONG_HORIZON_TASK_HTML_SHA256[task]:
            raise ProtocolError("long-horizon task HTML hash mismatch")
        if record.get("expected_steps") != LONG_HORIZON_TASK_STEPS[task]:
            raise ProtocolError("long-horizon task step count mismatch")
    if "session_fingerprint" in value and (
        not isinstance(value["session_fingerprint"], str)
        or not value["session_fingerprint"]
    ):
        raise ProtocolError("long-horizon session fingerprint is missing")
    for key in (
        "provider_turn_count",
        "boundary_signal_count",
        "synthetic_turn_count",
    ):
        if key in value and (
            not isinstance(value[key], int) or isinstance(value[key], bool) or value[key] < 0
        ):
            raise ProtocolError(f"long-horizon {key} is malformed")
    if "provider_turn_count" in value and value["provider_turn_count"] != LONG_HORIZON_TOTAL_STEPS:
        raise ProtocolError("long-horizon provider turn count drifted")
    if "boundary_signal_count" in value and value["boundary_signal_count"] != LONG_HORIZON_BOUNDARY_COUNT:
        raise ProtocolError("long-horizon boundary signal count drifted")
    if "synthetic_turn_count" in value and value["synthetic_turn_count"] != 0:
        raise ProtocolError("long-horizon synthetic turns are forbidden")
    if "persistent_thread" in value and value["persistent_thread"] is not True:
        raise ProtocolError("long-horizon Codex thread was not persistent")
    return value


def sha256_file(path: Path) -> str:
    """Hash one official task payload without retaining its contents."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
