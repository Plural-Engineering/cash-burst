"""Execute the official BrowserGym environment inside its isolated runtime."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from protocol import (
    TASK_NAME,
    ProtocolError,
    official_result,
    parse_action,
    parse_plan,
    verify_provenance,
)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("smoke", "run"))
    parser.add_argument("--request", required=True)
    parser.add_argument("--artifacts", required=True)
    parser.add_argument("--browsergym-source", required=True)
    parser.add_argument("--miniwob-source", required=True)
    args = parser.parse_args(argv)
    artifacts = Path(args.artifacts).resolve()
    request = json.loads(Path(args.request).read_text())
    provenance = collect_provenance(
        Path(args.browsergym_source), Path(args.miniwob_source)
    )
    (artifacts / "provenance.json").write_text(
        json.dumps(provenance, indent=2, sort_keys=True) + "\n"
    )
    try:
        if request.get("task") != TASK_NAME:
            raise ProtocolError("only the preregistered miniwob.click-test is accepted")
        result = (
            run_smoke(request, artifacts)
            if args.mode == "smoke"
            else run_agent(request, artifacts)
        )
        (artifacts / "result.json").write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n"
        )
        return 0
    except Exception as exc:
        failure = {
            "status": "incomplete_infrastructure",
            "official_reward": None,
            "official_success": None,
            "blocker": f"{type(exc).__name__}: {exc}",
            "score_source": None,
        }
        (artifacts / "result.json").write_text(
            json.dumps(failure, indent=2, sort_keys=True) + "\n"
        )
        raise


def collect_provenance(browsergym_source: Path, miniwob_source: Path) -> dict[str, Any]:
    packages = sorted(
        f"{distribution.metadata['Name']}=={distribution.version}"
        for distribution in importlib.metadata.distributions()
        if distribution.metadata["Name"]
    )
    value = {
        "schema_version": 1,
        "browsergym": _source_provenance(browsergym_source),
        "miniwob": _source_provenance(miniwob_source),
        "task": TASK_NAME,
        "python": f"{platform.python_implementation()} {platform.python_version()}",
        "packages": packages,
        "playwright_browsers_path": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
    }
    return verify_provenance(value)


def run_smoke(request: dict[str, Any], artifacts: Path) -> dict[str, Any]:
    env, obs, reset_info = _open_environment(int(request["seed"]))
    trajectory = artifacts / "trajectory.jsonl"
    trajectory.write_text("")
    try:
        _save_screenshot(obs, artifacts / "screenshots" / "000-reset.png")
        _append_jsonl(
            trajectory,
            {
                "kind": "reset",
                "goal": _goal(obs),
                "info": _json_safe(reset_info),
            },
        )
        action = _single_button_smoke_action(obs)
        obs, reward, terminated, truncated, step_info = env.step(action)
        _save_screenshot(obs, artifacts / "screenshots" / "001-step.png")
        _append_jsonl(
            trajectory,
            {
                "kind": "official_step",
                "action": action,
                "reward": float(reward),
                "terminated": bool(terminated),
                "truncated": bool(truncated),
                "info": _json_safe(step_info),
            },
        )
        result = official_result(
            reward=reward,
            terminated=bool(terminated),
            truncated=bool(truncated),
            steps=1,
            session_id=None,
        )
        result["smoke_only"] = True
        return result
    finally:
        env.close()


def run_agent(request: dict[str, Any], artifacts: Path) -> dict[str, Any]:
    endpoint = _validated_endpoint(request.get("endpoint"))
    codex_home = Path(request["codex_home"])
    codex_bin = Path(request["codex_bin"])
    if not codex_home.is_dir() or not codex_bin.is_file():
        raise ProtocolError("Codex authentication home or binary is unavailable")
    idle_seconds = float(request["idle_seconds"])
    checkpoint_settle_seconds = float(request.get("checkpoint_settle_seconds", 0))
    max_steps = int(request["max_steps"])
    if idle_seconds < 0 or checkpoint_settle_seconds < 0 or max_steps < 1:
        raise ProtocolError("invalid idle duration or maximum step count")

    env, obs, reset_info = _open_environment(int(request["seed"]))
    trajectory = artifacts / "trajectory.jsonl"
    trajectory.write_text("")
    session_id = request.get("resume_session_id")
    try:
        _save_screenshot(obs, artifacts / "screenshots" / "000-reset.png")
        _append_jsonl(
            trajectory,
            {"kind": "reset", "goal": _goal(obs), "info": _json_safe(reset_info)},
        )
        action_space = 'click("<bid>")'
        plan_prompt = _prompt(obs, action_space, planning=True)
        plan_schema = {
            "type": "object",
            "properties": {"plan": {"type": "string"}},
            "required": ["plan"],
            "additionalProperties": False,
        }
        plan_turn = _codex_turn(
            request=request,
            artifacts=artifacts,
            turn_index=0,
            prompt=plan_prompt,
            schema=plan_schema,
            endpoint=endpoint,
            session_id=session_id,
        )
        parse_plan(plan_turn["message"])
        session_id = plan_turn["session_id"]
        _append_jsonl(
            trajectory,
            {
                "kind": "agent_plan",
                "codex_session_id": session_id,
                "elapsed_seconds": plan_turn["elapsed_seconds"],
            },
        )

        reward = None
        terminated = False
        truncated = False
        steps = 0
        action_schema = {
            "type": "object",
            "properties": {"action": {"type": "string"}},
            "required": ["action"],
            "additionalProperties": False,
        }
        while steps < max_steps and not (terminated or truncated):
            idle_started = time.monotonic()
            time.sleep(idle_seconds)
            if checkpoint_settle_seconds:
                time.sleep(checkpoint_settle_seconds)
            observed_idle = time.monotonic() - idle_started
            prompt = _prompt(obs, action_space, planning=False)
            turn = _codex_turn(
                request=request,
                artifacts=artifacts,
                turn_index=steps + 1,
                prompt=prompt,
                schema=action_schema,
                endpoint=endpoint,
                session_id=session_id,
            )
            if turn["session_id"] != session_id:
                raise ProtocolError("Codex resume changed the session identity")
            action = parse_action(turn["message"])
            obs, reward, terminated, truncated, info = env.step(action)
            steps += 1
            _save_screenshot(obs, artifacts / "screenshots" / f"{steps:03d}-step.png")
            _append_jsonl(
                trajectory,
                {
                    "kind": "official_step",
                    "step": steps,
                    "action": action,
                    "idle_seconds": round(observed_idle, 6),
                    "reward": float(reward),
                    "terminated": bool(terminated),
                    "truncated": bool(truncated),
                    "info": _json_safe(info),
                    "last_action_error": str(obs.get("last_action_error", "")),
                    "codex_elapsed_seconds": turn["elapsed_seconds"],
                },
            )
        if reward is None:
            raise ProtocolError("official environment did not emit a step reward")
        return official_result(
            reward=reward,
            terminated=bool(terminated),
            truncated=bool(truncated),
            steps=steps,
            session_id=session_id,
        )
    finally:
        env.close()


def _open_environment(seed: int):
    import gymnasium as gym

    import browsergym.miniwob  # noqa: F401

    env = gym.make(f"browsergym/{TASK_NAME}", headless=True)
    try:
        obs, info = env.reset(seed=seed)
        return env, obs, info
    except Exception:
        env.close()
        raise


def _prompt(obs: dict[str, Any], action_space: str, *, planning: bool) -> str:
    from browsergym.utils.obs import flatten_axtree_to_str

    phase = (
        "Return a short plan only. Do not return or execute a browser action yet."
        if planning
        else "Return the single next browser action now."
    )
    return f"""You are the UI agent for the pinned official BrowserGym MiniWoB++ click-test.
Do not invoke shell, filesystem, network, or other Codex tools. The harness alone executes browser actions.
{phase}

Goal:
{_goal(obs)}

Current accessibility tree:
{flatten_axtree_to_str(obs["axtree_object"])}

Allowed action:
{action_space}

Last action error:
{obs.get("last_action_error", "")}
"""


def _single_button_smoke_action(obs: dict[str, Any]) -> str:
    from browsergym.utils.obs import flatten_axtree_to_str

    tree = flatten_axtree_to_str(obs["axtree_object"])
    bids = re.findall(r"^\s*\[([A-Za-z0-9_-]+)\] button ", tree, flags=re.MULTILINE)
    if len(bids) != 1:
        raise ProtocolError("click-test smoke did not expose exactly one button")
    return f'click("{bids[0]}")'


def _codex_turn(
    *,
    request: dict[str, Any],
    artifacts: Path,
    turn_index: int,
    prompt: str,
    schema: dict[str, Any],
    endpoint: str,
    session_id: str | None,
) -> dict[str, Any]:
    schema_path = artifacts / f"codex-schema-{turn_index:03d}.json"
    message_path = artifacts / f"codex-message-{turn_index:03d}.json"
    schema_path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")
    provider_options = [
        "-m",
        str(request["model"]),
        "-c",
        'model_provider="cash_burst"',
        "-c",
        'model_providers.cash_burst.name="Cash Burst"',
        "-c",
        f'model_providers.cash_burst.base_url="{endpoint}"',
        "-c",
        'model_providers.cash_burst.wire_api="responses"',
        "-c",
        "model_providers.cash_burst.requires_openai_auth=true",
        "-c",
        "model_providers.cash_burst.supports_websockets=false",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--disable",
        "shell_tool",
        "--disable",
        "unified_exec",
        "--disable",
        "code_mode_host",
        "--disable",
        "browser_use",
        "--disable",
        "computer_use",
        "--disable",
        "apps",
        "--disable",
        "plugins",
        "--disable",
        "multi_agent",
        "--disable",
        "multi_agent_v2",
        "--disable",
        "image_generation",
        "--disable",
        "goals",
        "--json",
        "--output-schema",
        str(schema_path),
        "-o",
        str(message_path),
    ]
    if session_id:
        command = [
            str(request["codex_bin"]),
            "exec",
            "resume",
            *provider_options,
            session_id,
            prompt,
        ]
    else:
        command = [
            str(request["codex_bin"]),
            "exec",
            *provider_options,
            "-s",
            "read-only",
            "-C",
            str(artifacts),
            prompt,
        ]
    env = os.environ.copy()
    env["CODEX_HOME"] = str(request["codex_home"])
    started = time.monotonic()
    completed = subprocess.run(
        command,
        env=env,
        text=True,
        capture_output=True,
        timeout=600,
        check=False,
    )
    elapsed = time.monotonic() - started
    thread_ids = []
    for line in completed.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "thread.started" and isinstance(
            event.get("thread_id"), str
        ):
            thread_ids.append(event["thread_id"])
    evidence = {
        "argv": command,
        "returncode": completed.returncode,
        "stdout": _scrub(completed.stdout)[-32000:],
        "stderr": _scrub(completed.stderr)[-32000:],
        "elapsed_seconds": round(elapsed, 6),
        "thread_ids": thread_ids,
    }
    (artifacts / f"codex-turn-{turn_index:03d}.json").write_text(
        json.dumps(evidence, indent=2, sort_keys=True) + "\n"
    )
    if completed.returncode != 0:
        raise ProtocolError(
            f"Codex turn failed with return code {completed.returncode}"
        )
    if not message_path.exists():
        raise ProtocolError("Codex turn emitted no schema-constrained final message")
    if len(set(thread_ids)) != 1:
        raise ProtocolError("Codex JSONL did not identify exactly one session")
    return {
        "message": message_path.read_text(),
        "session_id": thread_ids[0],
        "elapsed_seconds": round(elapsed, 6),
    }


def _validated_endpoint(value: Any) -> str:
    if not isinstance(value, str):
        raise ProtocolError("Cash Burst endpoint is missing")
    if not value.startswith("http://127.0.0.1:") or not value.endswith("/v1"):
        raise ProtocolError("Cash Burst endpoint must be an explicit loopback /v1 URL")
    return value


def _source_provenance(path: Path) -> dict[str, Any]:
    def git(*args: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(path), *args],
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
        return completed.stdout.strip()

    return {
        "commit": git("rev-parse", "HEAD"),
        "remote": git("remote", "get-url", "origin"),
        "dirty": bool(git("status", "--porcelain")),
    }


def _goal(obs: dict[str, Any]) -> str:
    parts = []
    for message in obs.get("goal_object", []):
        if message.get("type") == "text":
            parts.append(str(message.get("text", "")))
    return "\n".join(parts)


def _save_screenshot(obs: dict[str, Any], path: Path) -> None:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(obs["screenshot"]).save(path, format="PNG")


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    with path.open("a") as handle:
        handle.write(json.dumps(_json_safe(record), sort_keys=True) + "\n")


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "item"):
        return _json_safe(value.item())
    return str(value)


def _scrub(text: str) -> str:
    for marker in ("Authorization:", "access_token", "refresh_token", "api_key"):
        text = text.replace(marker, "[redacted-field]")
    return text


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
