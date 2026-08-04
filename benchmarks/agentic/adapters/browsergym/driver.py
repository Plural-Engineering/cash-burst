"""Execute the official BrowserGym environment inside its isolated runtime."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from protocol import (
    BROWSERGYM_COMMIT,
    LONG_HORIZON_BOUNDARY_COUNT,
    LONG_HORIZON_SEED,
    LONG_HORIZON_TASK_HTML_PATH,
    LONG_HORIZON_TASK_HTML_SHA256,
    LONG_HORIZON_TASK_STEPS,
    LONG_HORIZON_TASKS,
    LONG_HORIZON_TOTAL_STEPS,
    MINIWOB_COMMIT,
    PLAYWRIGHT_VERSION,
    TASK_NAME,
    ProtocolError,
    official_result,
    parse_action,
    parse_plan,
    sha256_file,
    verify_provenance,
    verify_long_horizon_provenance,
)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("smoke", "run", "long"))
    parser.add_argument("--request", required=True)
    parser.add_argument("--artifacts", required=True)
    parser.add_argument("--browsergym-source", required=True)
    parser.add_argument("--miniwob-source", required=True)
    args = parser.parse_args(argv)
    artifacts = Path(args.artifacts).resolve()
    request = json.loads(Path(args.request).read_text())
    browsergym_source = Path(args.browsergym_source)
    miniwob_source = Path(args.miniwob_source)
    provenance = (
        collect_long_horizon_provenance(browsergym_source, miniwob_source)
        if args.mode == "long"
        else collect_provenance(browsergym_source, miniwob_source)
    )
    (artifacts / "provenance.json").write_text(
        json.dumps(provenance, indent=2, sort_keys=True) + "\n"
    )
    try:
        if args.mode != "long" and request.get("task") != TASK_NAME:
            raise ProtocolError("only the preregistered miniwob.click-test is accepted")
        if args.mode == "long" and request.get("tasks") != [*LONG_HORIZON_TASKS]:
            raise ProtocolError("long-horizon task order is not the registration")
        result = (
            run_smoke(request, artifacts)
            if args.mode == "smoke"
            else run_agent(request, artifacts)
            if args.mode == "run"
            else run_long_horizon(request, artifacts)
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


LONG_ACTION_SCHEMA = {
    "type": "object",
    "properties": {"action": {"type": "string"}},
    "required": ["action"],
    "additionalProperties": False,
}
APP_SERVER_RUNTIME_ISOLATION_OVERRIDES = (
    "mcp_servers={}",
    "plugins={}",
    "analytics.enabled=false",
)


class DriverError(RuntimeError):
    """The official long-horizon environment or Codex bridge failed closed."""


def _app_server_argv(codex_bin: Path, endpoint: str) -> list[str]:
    provider = json.dumps(_validated_endpoint(endpoint))
    argv = [
        str(codex_bin),
        "app-server",
        "--listen",
        "stdio://",
        "-c",
        'model_provider="cash_burst"',
        "-c",
        'model_providers.cash_burst.name="Cash Burst"',
        "-c",
        f"model_providers.cash_burst.base_url={provider}",
        "-c",
        'model_providers.cash_burst.wire_api="responses"',
        "-c",
        "model_providers.cash_burst.requires_openai_auth=true",
        "-c",
        "model_providers.cash_burst.supports_websockets=false",
    ]
    for override in APP_SERVER_RUNTIME_ISOLATION_OVERRIDES:
        argv.extend(("-c", override))
    return argv


def _app_server_runtime_provenance() -> dict[str, Any]:
    return {
        "argv_overrides": list(APP_SERVER_RUNTIME_ISOLATION_OVERRIDES),
        "mcp_servers": {},
        "plugins": {},
        "analytics_enabled": False,
        "inherited_user_services": False,
        "credential_handling": {
            "copies_credentials": False,
            "mutates_codex_home": False,
            "uses_existing_auth_lookup": True,
        },
    }


class _LongAppServer:
    """Minimal provider-only app-server client for one persistent thread."""

    def __init__(
        self,
        *,
        codex_bin: Path,
        endpoint: str,
        model: str,
        cwd: Path,
        codex_home: Path,
        log_path: Path,
    ) -> None:
        self.endpoint = _validated_endpoint(endpoint)
        self.model = model
        self.cwd = cwd
        self.log_path = log_path
        self._next_id = 1
        self._stdout: queue.Queue[str | None] = queue.Queue()
        self._stderr: list[str] = []
        self.proc = subprocess.Popen(
            _app_server_argv(codex_bin, self.endpoint),
            cwd=cwd,
            env=_app_server_environment(codex_home),
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=1,
        )
        assert self.proc.stdout is not None and self.proc.stderr is not None
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        self._request(
            "initialize",
            {
                "clientInfo": {
                    "name": "cash-burst-browsergym-adapter",
                    "title": "Cash Burst BrowserGym adapter",
                    "version": "1",
                },
                "capabilities": {"experimentalApi": True},
            },
            timeout=30,
        )
        self._send({"method": "initialized", "params": {}})
        self.thread_id = self._start_thread()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._stdout.put(line)
        self._stdout.put(None)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self._stderr.append(line)
            if sum(map(len, self._stderr)) > 64_000:
                self._stderr = self._stderr[-200:]

    def _send(self, value: dict[str, Any]) -> None:
        if self.proc.poll() is not None:
            raise DriverError(
                f"Codex app-server exited with {self.proc.returncode}: "
                f"{_scrub(''.join(self._stderr))}"
            )
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(value, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()

    def _next_message(self, timeout: float) -> dict[str, Any]:
        try:
            line = self._stdout.get(timeout=timeout)
        except queue.Empty as exc:
            raise DriverError("timed out waiting for Codex app-server") from exc
        if line is None:
            raise DriverError(
                f"Codex app-server closed stdout: {_scrub(''.join(self._stderr))}"
            )
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DriverError("Codex app-server emitted malformed JSONL") from exc
        if not isinstance(value, dict):
            raise DriverError("Codex app-server emitted a non-object message")
        return value

    def _request(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        request_id = self._next_id
        self._next_id += 1
        self._send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DriverError(f"timed out waiting for {method} response")
            message = self._next_message(remaining)
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise DriverError(f"{method} failed: {message['error']}")
                if "result" not in message:
                    raise DriverError(f"{method} response lacks result")
                return message["result"]
            self._reject_server_request(message)

    def _reject_server_request(self, message: dict[str, Any]) -> None:
        if "method" in message and "id" in message:
            self._send(
                {
                    "id": message["id"],
                    "error": {
                        "code": -32000,
                        "message": "BrowserGym adapter denies all Codex tool requests",
                    },
                }
            )
            raise DriverError(f"unexpected Codex server request {message['method']}")

    def _start_thread(self) -> str:
        instructions = f"""You are the UI agent for the pinned official BrowserGym MiniWoB++ long-horizon task set.
The harness will reset one official task at a time and provide its live accessibility tree.
Return exactly one JSON object with an action field containing one click(<bid>) expression.
Do not return a plan, summary, keepalive, done marker, or any other text.
Do not invoke shell, filesystem, network, MCP, browser, or other Codex tools; the harness executes clicks.
The only permitted action syntax is click(\"<accessibility-bid>\").
Registered tasks, in order, are: {', '.join(LONG_HORIZON_TASKS)}.
"""
        config = {
            "model_provider": "cash_burst",
            "model_providers": {
                "cash_burst": {
                    "name": "Cash Burst",
                    "base_url": self.endpoint,
                    "wire_api": "responses",
                    "requires_openai_auth": True,
                    "supports_websockets": False,
                }
            },
            "mcp_servers": {},
            "plugins": {},
            "analytics": {"enabled": False},
        }
        result = self._request(
            "thread/start",
            {
                "model": self.model,
                "modelProvider": "cash_burst",
                "cwd": str(self.cwd),
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "baseInstructions": instructions,
                "developerInstructions": (
                    "Return only the JSON object required by the supplied output schema."
                ),
                "ephemeral": True,
                "environments": [],
                "dynamicTools": [],
                "serviceName": "cash-burst-browsergym",
                "config": config,
            },
            timeout=30,
        )
        try:
            thread_id = result["thread"]["id"]
        except (KeyError, TypeError) as exc:
            raise DriverError("thread/start response lacks thread id") from exc
        if not isinstance(thread_id, str) or not thread_id:
            raise DriverError("thread/start returned an invalid thread id")
        return thread_id

    def turn(self, prompt: str) -> dict[str, Any]:
        result = self._request(
            "turn/start",
            {
                "threadId": self.thread_id,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
                "outputSchema": LONG_ACTION_SCHEMA,
                "approvalPolicy": "never",
                "environments": [],
            },
            timeout=30,
        )
        try:
            turn_id = result["turn"]["id"]
        except (KeyError, TypeError) as exc:
            raise DriverError("turn/start response lacks turn id") from exc
        final_text: str | None = None
        started = time.monotonic()
        deadline = started + 300
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DriverError("Codex BrowserGym turn timed out")
            message = self._next_message(remaining)
            if "method" in message and "id" in message:
                self._reject_server_request(message)
            method = message.get("method")
            params = message.get("params", {})
            if method == "item/completed" and params.get("turnId") == turn_id:
                item = params.get("item", {})
                if item.get("type") == "agentMessage":
                    final_text = item.get("text")
            elif method == "error" and params.get("turnId") == turn_id:
                if params.get("willRetry") is True:
                    continue
                error = params.get("error", {})
                raise DriverError(
                    f"Codex turn error: {error.get('message', 'unknown error')}"
                )
            elif (
                method == "turn/completed"
                and params.get("turn", {}).get("id") == turn_id
            ):
                if params["turn"].get("status") != "completed":
                    raise DriverError(
                        f"Codex turn ended with status {params['turn'].get('status')}"
                    )
                break
        if not isinstance(final_text, str):
            raise DriverError("Codex turn completed without a final agent message")
        try:
            parsed = json.loads(final_text)
        except json.JSONDecodeError as exc:
            raise ProtocolError("Codex final BrowserGym action is not JSON") from exc
        return {
            "raw": final_text,
            "parsed": parsed,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }

    def session_fingerprint(self) -> str:
        return hashlib.sha256(self.thread_id.encode()).hexdigest()[:20]

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.write_text(_scrub("".join(self._stderr)))


def _app_server_environment(codex_home: Path | None = None) -> dict[str, str]:
    value = os.environ.copy()
    if codex_home is not None:
        value["CODEX_HOME"] = str(codex_home)
    value.pop("CASH_BURST_EVAL_BOUNDARY_URL", None)
    value.pop("CASH_BURST_EVAL_BOUNDARY_SECRET", None)
    return value


def _signal_idle_boundary(sequence: int) -> bool:
    """Authenticate one explicit driver-controlled user-idle boundary."""

    endpoint = os.environ.get("CASH_BURST_EVAL_BOUNDARY_URL")
    secret = os.environ.get("CASH_BURST_EVAL_BOUNDARY_SECRET")
    if endpoint is None and secret is None:
        return False
    if not endpoint or not secret:
        raise DriverError("boundary control environment is incomplete")
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or not parsed.path.startswith("/control/")
        or parsed.query
        or parsed.fragment
    ):
        raise DriverError("boundary control endpoint is not loopback")
    body = json.dumps({"sequence": sequence}, separators=(",", ":")).encode()
    request = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "X-Cash-Burst-Boundary-Secret": secret,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status != 204 or response.read(1):
                raise DriverError("relay rejected boundary signal")
    except (OSError, urllib.error.URLError) as error:
        raise DriverError("relay boundary signal failed") from error
    return True


def _long_prompt(
    obs: dict[str, Any], task: str, task_step: int, expected_steps: int
) -> str:
    from browsergym.utils.obs import flatten_axtree_to_str

    return f"""You are completing official BrowserGym MiniWoB++ task {task}.
This is action {task_step + 1} of exactly {expected_steps} for this task.
Return exactly one JSON object with the next click action now. Do not return a plan,
summary, keepalive, or done marker. The harness executes the click and then resets
the task when its official episode terminates.

Goal:
{_goal(obs)}

Current accessibility tree:
{flatten_axtree_to_str(obs['axtree_object'])}

Allowed action:
click(\"<accessibility-bid>\")

Last action error:
{obs.get('last_action_error', '')}
"""


def _progress(path: Path, event: str, **fields: Any) -> None:
    _append_jsonl(path, {"event": event, **fields})


def run_long_horizon(request: dict[str, Any], artifacts: Path) -> dict[str, Any]:
    """Run three official MiniWoB tasks in one persistent Codex conversation."""

    endpoint = _validated_endpoint(request.get("endpoint"))
    codex_home = Path(request["codex_home"])
    codex_bin = Path(request["codex_bin"])
    if not codex_home.is_dir() or not codex_bin.is_file():
        raise ProtocolError("Codex authentication home or binary is unavailable")
    tasks = request.get("tasks")
    if tasks != [*LONG_HORIZON_TASKS]:
        raise ProtocolError("long-horizon tasks must match the exact registered order")
    seed = request.get("seed")
    if seed != LONG_HORIZON_SEED:
        raise ProtocolError("long-horizon seed must be exactly 42")
    idle_seconds = float(request.get("idle_seconds", 0))
    checkpoint_settle_seconds = float(request.get("checkpoint_settle_seconds", 0))
    if idle_seconds < 0 or not 0 <= checkpoint_settle_seconds <= 120:
        raise ProtocolError("invalid long-horizon idle or settle interval")

    raw_output = artifacts / "raw_model_output.jsonl"
    trajectory = artifacts / "trajectory.jsonl"
    progress = artifacts / "progress.ndjson"
    raw_output.write_text("")
    trajectory.write_text("")
    progress.write_text("")
    bridge: _LongAppServer | None = None
    task_scores: list[dict[str, Any]] = []
    idle_observations: list[float] = []
    boundary_signal_count = 0
    action_turn_count = 0
    task_index = 0
    try:
        bridge = _LongAppServer(
            codex_bin=codex_bin,
            endpoint=endpoint,
            model=request["model"],
            cwd=artifacts,
            codex_home=codex_home,
            log_path=artifacts / "codex_app_server.stderr.log",
        )
        fingerprint = bridge.session_fingerprint()
        for task in tasks:
            expected_steps = LONG_HORIZON_TASK_STEPS[task]
            env, obs, reset_info = _open_environment(seed, task)
            task_actions: list[str] = []
            task_rewards: list[float] = []
            task_idle: list[float] = []
            try:
                _save_screenshot(obs, artifacts / "screenshots" / f"{task_index:02d}-000-reset.png")
                _append_jsonl(
                    trajectory,
                    {
                        "kind": "reset",
                        "task": task,
                        "task_index": task_index,
                        "goal": _goal(obs),
                        "info": _json_safe(reset_info),
                    },
                )
                terminated = False
                truncated = False
                reward: float | None = None
                for task_step in range(expected_steps):
                    observed_idle = 0.0
                    if action_turn_count:
                        idle_started = time.monotonic()
                        time.sleep(idle_seconds)
                        if checkpoint_settle_seconds:
                            time.sleep(checkpoint_settle_seconds)
                        observed_idle = time.monotonic() - idle_started
                        idle_observations.append(round(observed_idle, 6))
                        if not _signal_idle_boundary(action_turn_count):
                            raise DriverError(
                                "long-horizon boundary was not authenticated by the relay"
                            )
                        boundary_signal_count += 1
                    else:
                        idle_observations.append(observed_idle)
                    task_idle.append(round(observed_idle, 6))
                    global_turn = action_turn_count
                    _progress(
                        progress,
                        "official_turn_started",
                        task=task,
                        task_step=task_step,
                        global_turn=global_turn,
                    )
                    _progress(
                        progress,
                        "provider_call_started",
                        task=task,
                        task_step=task_step,
                        global_turn=global_turn,
                    )
                    call_started = time.monotonic()
                    try:
                        response = bridge.turn(
                            _long_prompt(obs, task, task_step, expected_steps)
                        )
                        action = parse_action(json.dumps(response["parsed"]))
                    except Exception:
                        _progress(
                            progress,
                            "provider_call_finished",
                            task=task,
                            task_step=task_step,
                            global_turn=global_turn,
                            outcome="error",
                            elapsed_seconds=round(time.monotonic() - call_started, 6),
                        )
                        raise
                    _progress(
                        progress,
                        "provider_call_finished",
                        task=task,
                        task_step=task_step,
                        global_turn=global_turn,
                        outcome="success",
                        elapsed_seconds=round(time.monotonic() - call_started, 6),
                    )
                    _append_jsonl(
                        raw_output,
                        {
                            "task": task,
                            "task_step": task_step,
                            "global_turn": global_turn,
                            "raw_final_model_output": response["raw"],
                            "action": action,
                            "elapsed_seconds": response["elapsed_seconds"],
                        },
                    )
                    obs, reward, terminated, truncated, info = env.step(action)
                    reward_value = float(reward)
                    task_rewards.append(reward_value)
                    task_actions.append(action)
                    _save_screenshot(
                        obs,
                        artifacts
                        / "screenshots"
                        / f"{task_index:02d}-{task_step + 1:03d}-step.png",
                    )
                    _append_jsonl(
                        trajectory,
                        {
                            "kind": "official_action_step",
                            "task": task,
                            "task_step": task_step,
                            "global_turn": global_turn,
                            "action": action,
                            "reward": reward_value,
                            "terminated": bool(terminated),
                            "truncated": bool(truncated),
                            "info": _json_safe(info),
                            "observed_idle_seconds": round(observed_idle, 6),
                            "last_action_error": str(obs.get("last_action_error", "")),
                        },
                    )
                    _progress(
                        progress,
                        "official_turn_completed",
                        task=task,
                        task_step=task_step,
                        global_turn=global_turn,
                    )
                    action_turn_count += 1
                    if (terminated or truncated) and task_step + 1 != expected_steps:
                        raise ProtocolError(
                            f"official task {task} terminated before its registered step count"
                        )
                if not (terminated or truncated):
                    raise ProtocolError(
                        f"official task {task} did not terminate at its registered step count"
                    )
                if reward is None or float(reward) != 1.0:
                    raise ProtocolError(
                        f"official task {task} reward was not exactly 1.0: {reward!r}"
                    )
                task_scores.append(
                    {
                        "task": task,
                        "official_success": True,
                        "official_reward": 1.0,
                        "steps": expected_steps,
                        "terminated": bool(terminated),
                        "truncated": bool(truncated),
                        "rewards": task_rewards,
                        "actions": task_actions,
                        "observed_idle_seconds": task_idle,
                    }
                )
            finally:
                env.close()
            task_index += 1
        if action_turn_count != LONG_HORIZON_TOTAL_STEPS:
            raise ProtocolError("long-horizon action turn count drifted")
        if boundary_signal_count != LONG_HORIZON_BOUNDARY_COUNT:
            raise ProtocolError("long-horizon boundary signal count drifted")
        provenance_path = artifacts / "provenance.json"
        provenance = json.loads(provenance_path.read_text())
        provenance.update(
            {
                "session_fingerprint": fingerprint,
                "persistent_thread": True,
                "provider_turn_count": action_turn_count,
                "boundary_signal_count": boundary_signal_count,
                "synthetic_turn_count": 0,
                "observed_idle_seconds": idle_observations,
                "task_scores": task_scores,
                "app_server_runtime_isolation": _app_server_runtime_provenance(),
            }
        )
        verify_long_horizon_provenance(provenance)
        provenance_path.write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n")
        return {
            "status": "complete_official_long_horizon",
            "official_reward": 1.0,
            "official_success": True,
            "score_source": "BrowserGym MiniWoB++ environment reward",
            "tasks": [*tasks],
            "task_scores": task_scores,
            "registered_action_turn_count": LONG_HORIZON_TOTAL_STEPS,
            "registered_boundary_count": LONG_HORIZON_BOUNDARY_COUNT,
            "provider_turn_count": action_turn_count,
            "boundary_signal_count": boundary_signal_count,
            "synthetic_turn_count": 0,
            "session_fingerprint": fingerprint,
            "persistent_thread": True,
            "model_traffic": True,
            "all_model_traffic_route": "cash_burst",
            "app_server_runtime_isolation": _app_server_runtime_provenance(),
            "seed": seed,
        }
    finally:
        if bridge is not None:
            bridge.close()


def _open_environment(seed: int, task_name: str = TASK_NAME):
    import gymnasium as gym

    import browsergym.miniwob  # noqa: F401

    if task_name != TASK_NAME and task_name not in LONG_HORIZON_TASKS:
        raise ProtocolError(f"unregistered BrowserGym task: {task_name}")
    env = gym.make(f"browsergym/{task_name}", headless=True)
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


def collect_long_horizon_provenance(
    browsergym_source: Path, miniwob_source: Path
) -> dict[str, Any]:
    """Collect and verify exact upstream identity for the 17-action lane."""

    packages = sorted(
        f"{distribution.metadata['Name']}=={distribution.version}"
        for distribution in importlib.metadata.distributions()
        if distribution.metadata["Name"]
    )
    task_records: list[dict[str, Any]] = []
    for task in LONG_HORIZON_TASKS:
        relative = LONG_HORIZON_TASK_HTML_PATH[task]
        path = miniwob_source / relative
        if not path.is_file():
            raise ProtocolError(f"official MiniWoB task payload is missing: {relative}")
        observed = sha256_file(path)
        expected = LONG_HORIZON_TASK_HTML_SHA256[task]
        if observed != expected:
            raise ProtocolError(
                f"official MiniWoB task payload hash mismatch for {task}: {observed}"
            )
        task_records.append(
            {
                "task": task,
                "html_path": relative,
                "html_sha256": observed,
                "expected_steps": LONG_HORIZON_TASK_STEPS[task],
            }
        )
    value = {
        "schema_version": 1,
        "browsergym": _source_provenance(browsergym_source),
        "miniwob": _source_provenance(miniwob_source),
        "tasks": [*LONG_HORIZON_TASKS],
        "seed": LONG_HORIZON_SEED,
        "python": f"{platform.python_implementation()} {platform.python_version()}",
        "packages": packages,
        "playwright_browsers_path": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
        "official_scorer": "BrowserGym MiniWoB++ environment reward",
        "registered_action_turn_count": LONG_HORIZON_TOTAL_STEPS,
        "registered_boundary_count": LONG_HORIZON_BOUNDARY_COUNT,
        "task_records": task_records,
    }
    return verify_long_horizon_provenance(value)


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
