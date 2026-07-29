#!/usr/bin/env python3
"""Upstream-environment driver for the official Tau² adapter.

``run`` is executed by ``uv run --frozen`` inside the pinned upstream
checkout.  It registers a Tau² agent and user simulator backed by persistent,
ephemeral Codex app-server threads.  The app-server's native thread identity is
stable across Tau² turns, so Cash Burst observes one real conversation per
participant without a throwaway keepalive or copied authentication material.

``parse`` loads the fresh-task scorer output through upstream Tau² models and
uses upstream ``tau2.metrics.agent_metrics.is_successful``.  The outer adapter
therefore never invents a success threshold.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

TASK_ID = "create_task_1"
TASK_SPLIT = "base"
DOMAIN = "mock"
ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["message", "tool"]},
        "content": {"type": "string"},
        "tool_name": {"type": "string"},
        "arguments_json": {"type": "string"},
    },
    "required": ["kind", "content", "tool_name", "arguments_json"],
    "additionalProperties": False,
}
REDACT_FIELDS = ("authorization", "access_token", "refresh_token", "api_key")


class DriverFailure(RuntimeError):
    pass


def scrub(text: str) -> str:
    result = text
    for marker in REDACT_FIELDS:
        result = re.sub(
            rf"(?i)({re.escape(marker)}[\"'\s:=]+)[^\s,\"']+",
            r"\1[redacted]",
            result,
        )
    return result[-32_000:]


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def enum_value(value: Any) -> str:
    native = getattr(value, "value", value)
    return str(native)


def validate_action(value: Any, tool_names: set[str]) -> dict[str, Any]:
    """Strictly validate one structured Codex response."""
    if not isinstance(value, dict) or set(value) != {
        "kind",
        "content",
        "tool_name",
        "arguments_json",
    }:
        raise DriverFailure("Codex action does not match the closed response schema")
    if not all(isinstance(value[key], str) for key in value):
        raise DriverFailure("Codex action fields must all be strings")
    if value["kind"] == "message":
        if (
            not value["content"].strip()
            or value["tool_name"]
            or value["arguments_json"]
        ):
            raise DriverFailure("message action requires only nonblank content")
        return {"kind": "message", "content": value["content"]}
    if value["kind"] != "tool":
        raise DriverFailure("unknown Codex action kind")
    if value["content"] or value["tool_name"] not in tool_names:
        raise DriverFailure("tool action names an unavailable tool or includes content")
    try:
        arguments = json.loads(value["arguments_json"])
    except json.JSONDecodeError as exc:
        raise DriverFailure(f"tool arguments_json is invalid JSON: {exc}") from exc
    if not isinstance(arguments, dict):
        raise DriverFailure("tool arguments must decode to a JSON object")
    return {
        "kind": "tool",
        "tool_name": value["tool_name"],
        "arguments": arguments,
    }


def compact_message(message: Any) -> dict[str, Any]:
    """Serialize only Tau² protocol fields needed by the next participant."""
    if hasattr(message, "tool_messages"):
        return {
            "role": "tool",
            "tool_messages": [compact_message(item) for item in message.tool_messages],
        }
    payload: dict[str, Any] = {"role": str(getattr(message, "role", "unknown"))}
    role = getattr(message, "role", None)
    if hasattr(role, "value"):
        payload["role"] = role.value
    content = getattr(message, "content", None)
    if content is not None:
        payload["content"] = content
    calls = getattr(message, "tool_calls", None)
    if calls:
        payload["tool_calls"] = [
            {
                "id": call.id,
                "name": call.name,
                "arguments": call.arguments,
                "requestor": call.requestor,
            }
            for call in calls
        ]
    if hasattr(message, "id"):
        payload["id"] = message.id
    if hasattr(message, "requestor"):
        payload["requestor"] = message.requestor
    if getattr(message, "error", False):
        payload["error"] = True
    return payload


def tools_prompt(tools: Sequence[Any] | None) -> tuple[str, set[str]]:
    schemas = [tool.openai_schema for tool in (tools or [])]
    names = {schema["function"]["name"] for schema in schemas}
    return json.dumps(schemas, sort_keys=True, separators=(",", ":")), names


def terminal_turn_error(params: dict[str, Any]) -> str | None:
    """Return a safe terminal error, ignoring retry notifications and ids."""
    if params.get("willRetry") is True:
        return None
    error = params.get("error", {})
    return (
        "Codex turn error: "
        f"{error.get('message', 'unknown error')} "
        f"({error.get('codexErrorInfo', 'no provider error details')})"
    )


class AppServer:
    """Minimal fail-closed JSONL client for Codex app-server protocol v2."""

    def __init__(
        self,
        codex_bin: str,
        endpoint: str,
        model: str,
        repo: Path,
        session_label: str,
        log_path: Path,
        idle_seconds: float,
    ):
        self.endpoint = endpoint
        self.model = model
        self.repo = repo
        self.session_label = session_label
        self.log_path = log_path
        if not math.isfinite(idle_seconds) or not 0 <= idle_seconds <= 90:
            raise DriverFailure("idle_seconds must be finite and between 0 and 90")
        self.idle_seconds = idle_seconds
        self._thread_turns: dict[str, int] = {}
        self._next_id = 1
        self._stdout: queue.Queue[str | None] = queue.Queue()
        self._stderr: list[str] = []
        provider = json.dumps(endpoint)
        argv = [
            codex_bin,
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
        self.proc = subprocess.Popen(
            argv,
            cwd=repo,
            env=os.environ.copy(),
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
                    "name": "cash-burst-tau2-adapter",
                    "title": "Cash Burst Tau2 adapter",
                    "version": "1",
                },
                "capabilities": {"experimentalApi": True},
            },
            timeout=30,
        )
        self._send({"method": "initialized", "params": {}})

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
            raise DriverFailure(
                f"Codex app-server exited with {self.proc.returncode}: {scrub(''.join(self._stderr))}"
            )
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(value, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()

    def _next_message(self, timeout: float) -> dict[str, Any]:
        try:
            line = self._stdout.get(timeout=timeout)
        except queue.Empty as exc:
            raise DriverFailure("timed out waiting for Codex app-server") from exc
        if line is None:
            raise DriverFailure(
                f"Codex app-server closed stdout: {scrub(''.join(self._stderr))}"
            )
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DriverFailure("Codex app-server emitted malformed JSONL") from exc
        if not isinstance(message, dict):
            raise DriverFailure("Codex app-server emitted a non-object message")
        return message

    def _request(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        request_id = self._next_id
        self._next_id += 1
        self._send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DriverFailure(f"timed out waiting for {method} response")
            message = self._next_message(remaining)
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise DriverFailure(f"{method} failed: {message['error']}")
                if "result" not in message:
                    raise DriverFailure(f"{method} response lacks result")
                return message["result"]
            self._reject_server_request(message)

    def _reject_server_request(self, message: dict[str, Any]) -> None:
        if "method" in message and "id" in message:
            self._send(
                {
                    "id": message["id"],
                    "error": {
                        "code": -32000,
                        "message": "Tau2 adapter denies all Codex tool and approval requests",
                    },
                }
            )
            raise DriverFailure(f"unexpected Codex server request {message['method']}")
        # Notifications are consumed by turn(), not request(); initialize and
        # thread/start may legitimately emit unrelated lifecycle notifications.

    def start_thread(
        self, role: str, base_instructions: str, tools: Sequence[Any] | None
    ) -> tuple[str, set[str]]:
        schema_text, tool_names = tools_prompt(tools)
        instructions = (
            f"{base_instructions}\n\n"
            "You are participating in the pinned official Tau2 benchmark. "
            "Do not call Codex shell, file, web, MCP, or collaboration tools. "
            "For each turn choose exactly one benchmark action. A message action "
            "sets content and leaves tool_name/arguments_json empty. A tool action "
            "sets an exact listed tool_name and a JSON-object string in "
            "arguments_json, while content is empty.\n\n"
            f"Benchmark role: {role}\nAvailable Tau2 tools: {schema_text}"
        )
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
        }
        result = self._request(
            "thread/start",
            {
                "model": self.model,
                "modelProvider": "cash_burst",
                "cwd": str(self.repo),
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "baseInstructions": instructions,
                "developerInstructions": (
                    "Return only the JSON object required by the supplied output schema. "
                    "Never invoke a Codex tool."
                ),
                "ephemeral": True,
                "environments": [],
                "dynamicTools": [],
                "serviceName": f"{self.session_label}:{role}",
                "config": config,
            },
            timeout=30,
        )
        try:
            thread_id = result["thread"]["id"]
        except (KeyError, TypeError) as exc:
            raise DriverFailure("thread/start response lacks thread id") from exc
        if not isinstance(thread_id, str) or not thread_id:
            raise DriverFailure("thread/start returned invalid thread id")
        return thread_id, tool_names

    def turn(
        self, thread_id: str, incoming: Any, tool_names: set[str]
    ) -> dict[str, Any]:
        prior_turns = self._thread_turns.get(thread_id, 0)
        if prior_turns and self.idle_seconds:
            time.sleep(self.idle_seconds)
        prompt = (
            "Produce the next Tau2 action in response to this incoming protocol message:\n"
            + json.dumps(
                compact_message(incoming), sort_keys=True, separators=(",", ":")
            )
        )
        result = self._request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
                "outputSchema": ACTION_SCHEMA,
                "approvalPolicy": "never",
                "environments": [],
            },
            timeout=30,
        )
        try:
            turn_id = result["turn"]["id"]
        except (KeyError, TypeError) as exc:
            raise DriverFailure("turn/start response lacks turn id") from exc
        final_text: str | None = None
        deadline = time.monotonic() + 300
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DriverFailure("Codex turn timed out")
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
                terminal_error = terminal_turn_error(params)
                if terminal_error is None:
                    continue
                raise DriverFailure(terminal_error)
            elif (
                method == "turn/completed"
                and params.get("turn", {}).get("id") == turn_id
            ):
                turn = params["turn"]
                if turn.get("status") != "completed":
                    raise DriverFailure(
                        f"Codex turn ended with status {turn.get('status')}"
                    )
                break
        if not isinstance(final_text, str):
            raise DriverFailure("Codex turn completed without a final agent message")
        try:
            raw_action = json.loads(final_text)
        except json.JSONDecodeError as exc:
            raise DriverFailure("Codex final response is not JSON") from exc
        self._thread_turns[thread_id] = prior_turns + 1
        return validate_action(raw_action, tool_names)

    def thread_fingerprints(self, thread_ids: Sequence[str]) -> list[str]:
        return [hashlib.sha256(value.encode()).hexdigest()[:20] for value in thread_ids]

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.write_text(scrub("".join(self._stderr)))


def run_official(args: argparse.Namespace) -> None:
    # Imports intentionally happen only inside the pinned uv environment.
    from tau2.agent.base_agent import HalfDuplexAgent
    from tau2.data_model.message import (
        AssistantMessage,
        MultiToolMessage,
        ToolCall,
        ToolMessage,
    )
    from tau2.data_model.simulation import Results, TextRunConfig
    from tau2.registry import registry
    from tau2.runner import get_info, get_tasks, run_single_task
    from tau2.user.user_simulator import UserSimulator

    bridge = AppServer(
        args.codex_bin,
        args.endpoint,
        args.model,
        args.repo,
        args.session_label,
        args.app_server_log,
        args.idle_seconds,
    )
    thread_ids: list[str] = []

    class CodexTau2Agent(HalfDuplexAgent[list[Any]]):
        def __init__(self, tools, domain_policy, **_kwargs):
            super().__init__(tools=tools, domain_policy=domain_policy)
            thread_id, names = bridge.start_thread(
                "customer-service agent",
                (
                    "You are the customer-service agent. Follow this domain policy exactly:\n"
                    + domain_policy
                ),
                tools,
            )
            self.thread_id = thread_id
            self.tool_names = names
            self.tool_map = {tool.name: tool for tool in tools}
            self.call_count = 0
            thread_ids.append(thread_id)

        def get_init_state(self, message_history=None):
            return list(message_history or [])

        def generate_next_message(self, message, state):
            state.append(message)
            action = bridge.turn(self.thread_id, message, self.tool_names)
            self.call_count += 1
            if action["kind"] == "message":
                response = AssistantMessage(role="assistant", content=action["content"])
            else:
                tool = self.tool_map[action["tool_name"]]
                normalized = tool.params.model_validate(
                    action["arguments"]
                ).model_dump()
                response = AssistantMessage(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id=f"agent-{self.call_count}",
                            name=action["tool_name"],
                            arguments=normalized,
                            requestor="assistant",
                        )
                    ],
                )
            state.append(response)
            return response, state

    class CodexTau2User(UserSimulator):
        def __init__(self, *user_args, **user_kwargs):
            super().__init__(*user_args, **user_kwargs)
            thread_id, names = bridge.start_thread(
                "simulated user", self.system_prompt, self.tools
            )
            self.thread_id = thread_id
            self.tool_names = names
            self.tool_map = {tool.name: tool for tool in (self.tools or [])}
            self.call_count = 0
            thread_ids.append(thread_id)

        def generate_next_message(self, message, state):
            if isinstance(message, MultiToolMessage):
                state.messages.extend(message.tool_messages)
            elif (
                isinstance(message, ToolMessage)
                or message.has_content()
                or message.is_tool_call()
            ):
                state.messages.append(message)
            action = bridge.turn(self.thread_id, message, self.tool_names)
            self.call_count += 1
            if action["kind"] == "message":
                response = __import__(
                    "tau2.data_model.message", fromlist=["UserMessage"]
                ).UserMessage(role="user", content=action["content"])
            else:
                tool = self.tool_map[action["tool_name"]]
                normalized = tool.params.model_validate(
                    action["arguments"]
                ).model_dump()
                response = __import__(
                    "tau2.data_model.message", fromlist=["UserMessage"]
                ).UserMessage(
                    role="user",
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id=f"user-{self.call_count}",
                            name=action["tool_name"],
                            arguments=normalized,
                            requestor="user",
                        )
                    ],
                )
            state.messages.append(response)
            return response, state

    def agent_factory(tools, domain_policy, **kwargs):
        return CodexTau2Agent(tools=tools, domain_policy=domain_policy, **kwargs)

    registry.register_agent_factory(agent_factory, "cash_burst_codex")
    registry.register_user(CodexTau2User, "cash_burst_codex_user")
    config = TextRunConfig(
        domain=DOMAIN,
        task_set_name=DOMAIN,
        task_split_name=TASK_SPLIT,
        task_ids=[TASK_ID],
        agent="cash_burst_codex",
        user="cash_burst_codex_user",
        llm_agent=args.model,
        llm_user=args.model,
        num_trials=1,
        max_steps=20,
        max_errors=5,
        max_concurrency=1,
        seed=args.seed,
        enforce_communication_protocol=True,
        auto_review=False,
        verbose_logs=False,
    )
    tasks = get_tasks(
        DOMAIN, task_split_name=TASK_SPLIT, task_ids=[TASK_ID], num_tasks=1
    )
    try:
        simulation = run_single_task(config, tasks[0], seed=args.seed)
        results = Results(
            info=get_info(config),
            tasks=tasks,
            simulations=[simulation],
        )
        results.save(args.raw_results)
        write_json(
            args.summary,
            {
                "schema_version": 1,
                "task_selector": f"{DOMAIN}/{TASK_ID}/{TASK_SPLIT}",
                "simulation_count": 1,
                "termination_reason": enum_value(simulation.termination_reason),
                "thread_fingerprints": bridge.thread_fingerprints(thread_ids),
                "app_server_ephemeral": True,
                "provider_endpoint": args.endpoint,
            },
        )
    finally:
        bridge.close()


def parse_official(args: argparse.Namespace) -> None:
    from tau2.data_model.simulation import Results
    from tau2.metrics.agent_metrics import is_successful

    if not args.scored_results.is_file():
        raise DriverFailure("fresh-task scorer output is missing")
    results = Results.load(args.scored_results)
    if len(results.simulations) != 1:
        raise DriverFailure(
            "fresh-task scorer output must contain exactly one simulation"
        )
    simulation = results.simulations[0]
    if simulation.task_id != TASK_ID or simulation.reward_info is None:
        raise DriverFailure("fresh-task scorer output has wrong task or missing reward")
    reward = simulation.reward_info.reward
    if (
        not isinstance(reward, (int, float))
        or isinstance(reward, bool)
        or not math.isfinite(reward)
    ):
        raise DriverFailure("fresh-task reward is not a finite number")
    write_json(
        args.output,
        {
            "schema_version": 1,
            "task_id": simulation.task_id,
            "task_reward": float(reward),
            "official_success": bool(is_successful(float(reward))),
            "success_function": "tau2.metrics.agent_metrics.is_successful",
            "termination_reason": enum_value(simulation.termination_reason),
        },
    )


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pinned Tau² adapter uv-environment driver"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser(
        "run", help="run mock/create_task_1/base with persistent Codex threads"
    )
    run.add_argument("--repo", required=True, type=Path)
    run.add_argument("--endpoint", required=True)
    run.add_argument("--session-label", required=True)
    run.add_argument("--codex-bin", required=True)
    run.add_argument("--model", required=True)
    run.add_argument("--idle-seconds", required=True, type=float)
    run.add_argument("--seed", required=True, type=int)
    run.add_argument("--raw-results", required=True, type=Path)
    run.add_argument("--summary", required=True, type=Path)
    run.add_argument("--app-server-log", required=True, type=Path)
    parse = sub.add_parser("parse", help="parse unchanged fresh-task scorer Results")
    parse.add_argument("--scored-results", required=True, type=Path)
    parse.add_argument("--output", required=True, type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    try:
        if args.command == "run":
            run_official(args)
        else:
            parse_official(args)
        return 0
    except Exception as exc:  # noqa: BLE001 - subprocess boundary must fail closed
        print(f"{type(exc).__name__}: {scrub(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
