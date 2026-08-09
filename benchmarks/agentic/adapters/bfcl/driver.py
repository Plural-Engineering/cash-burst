"""Run one exact BFCL V4 task through a resumable Codex app-server thread."""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.metadata
import json
import os
import platform
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from protocol import (
    ACTION_SCHEMA,
    BFCL_RELEASE,
    BFCL_WHEEL,
    BFCL_WHEEL_SHA256,
    OFFICIAL_SCORER,
    SOURCE_REVISION,
    SOURCE_URL,
    source_files_for_task,
    ProtocolError,
    action_to_official_call,
    scrub,
    sha256_file,
    validate_action,
    validate_endpoint,
    validate_idle_seconds,
    verify_official_payloads,
)


class DriverError(RuntimeError):
    """The official BFCL task or Codex bridge failed closed."""


# BFCL is intentionally run in a provider-only app-server process.  These
# overrides are passed on every launch (and repeated in thread/start config)
# so a user's global MCP/plugin/analytics configuration cannot change the
# benchmark or make unrelated network calls.
APP_SERVER_RUNTIME_ISOLATION_OVERRIDES: tuple[str, ...] = (
    "mcp_servers={}",
    "plugins={}",
    "analytics.enabled=false",
)


def app_server_argv(codex_bin: Path, endpoint: str) -> list[str]:
    """Build the deterministic, provider-only Codex app-server command."""

    provider = json.dumps(validate_endpoint(endpoint))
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


def app_server_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy launch environment without mutating auth or credential locations."""

    app_env = dict(os.environ if environ is None else environ)
    # Boundary controls are for the outer benchmark relay only.  Do not pass
    # them into Codex, and deliberately do not set, copy, or rewrite
    # CODEX_HOME: the caller's existing OAuth/auth lookup remains authoritative.
    app_env.pop("CASH_BURST_EVAL_BOUNDARY_URL", None)
    app_env.pop("CASH_BURST_EVAL_BOUNDARY_SECRET", None)
    return app_env


def app_server_runtime_provenance() -> dict[str, Any]:
    """Return a JSON-safe proof of the app-server isolation contract."""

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


class ProgressHeartbeat:
    """Flush a privacy-safe progress stream for long provider calls.

    The long-horizon arm can spend several minutes in one persistent session.
    A small append-only heartbeat is the liveness proof: it records every
    registered official turn and emits periodic events while a provider call
    is outstanding.  It contains no prompts, model output, credentials, or
    provider response bytes.
    """

    def __init__(self, path: Path, *, interval_seconds: float = 5.0):
        if interval_seconds <= 0:
            raise ValueError("heartbeat interval must be positive")
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a", encoding="utf-8")
        self._lock = threading.Lock()
        self._active: dict[str, Any] | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._interval_seconds = interval_seconds
        self._thread.start()

    def emit(self, event: str, **fields: Any) -> None:
        payload = {
            "at_unix_seconds": round(time.time(), 3),
            "event": event,
            **fields,
        }
        line = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._handle.write(line + "\n")
            self._handle.flush()
        # Keep a line-oriented stream available to the outer campaign runner.
        print(f"cash-burst-heartbeat {line}", file=sys.stderr, flush=True)

    def start_provider_call(self, *, task_selector: str, global_turn: int, step: int) -> None:
        self._active = {
            "task_selector": task_selector,
            "global_turn": global_turn,
            "step": step,
        }
        self.emit("provider_call_started", **self._active)

    def finish_provider_call(
        self,
        *,
        task_selector: str,
        global_turn: int,
        step: int,
        outcome: str,
        elapsed_seconds: float | None = None,
    ) -> None:
        self._active = None
        fields: dict[str, Any] = {
            "task_selector": task_selector,
            "global_turn": global_turn,
            "step": step,
            "outcome": outcome,
        }
        if elapsed_seconds is not None:
            fields["elapsed_seconds"] = round(elapsed_seconds, 3)
        self.emit("provider_call_finished", **fields)

    def _run(self) -> None:
        while not self._stop.wait(self._interval_seconds):
            active = self._active
            if active is not None:
                self.emit("provider_call_outstanding", **active)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=max(1.0, self._interval_seconds + 1.0))
        with self._lock:
            self._handle.flush()
            self._handle.close()


def _signal_idle_boundary(sequence: int) -> bool:
    """Signal the relay only after an official outer user-turn boundary."""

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


def _dump(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _append_jsonl(path: Path, value: Any) -> None:
    with path.open("a") as handle:
        handle.write(json.dumps(value, sort_keys=True) + "\n")


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return scrub(repr(value))


def _terminal_turn_error(params: dict[str, Any]) -> str | None:
    if params.get("willRetry") is True:
        return None
    error = params.get("error", {})
    return (
        "Codex turn error: "
        f"{error.get('message', 'unknown error')} "
        f"({error.get('codexErrorInfo', 'no provider details')})"
    )


class AppServer:
    """Minimal JSONL client that denies every non-BFCL Codex tool request."""

    def __init__(
        self,
        *,
        codex_bin: Path,
        endpoint: str,
        model: str,
        cwd: Path,
        log_path: Path,
        tool_docs: list[dict[str, Any]],
        task_id: str,
    ) -> None:
        self.endpoint = validate_endpoint(endpoint)
        self.model = model
        self.cwd = cwd
        self.log_path = log_path
        self._next_id = 1
        self._stdout: queue.Queue[str | None] = queue.Queue()
        self._stderr: list[str] = []
        argv = app_server_argv(codex_bin, self.endpoint)
        app_env = app_server_environment()
        self.proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=app_env,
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
                    "name": "cash-burst-bfcl-adapter",
                    "title": "Cash Burst BFCL adapter",
                    "version": "1",
                },
                "capabilities": {"experimentalApi": True},
            },
            timeout=30,
        )
        self._send({"method": "initialized", "params": {}})
        self.thread_id = self._start_thread(tool_docs, task_id)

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
                f"{scrub(''.join(self._stderr))}"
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
                f"Codex app-server closed stdout: {scrub(''.join(self._stderr))}"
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
                        "message": "BFCL adapter denies all Codex tool requests",
                    },
                }
            )
            raise DriverError(f"unexpected Codex server request {message['method']}")

    def _start_thread(self, tool_docs: list[dict[str, Any]], task_id: str) -> str:
        tools_json = json.dumps(
            tool_docs, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        instructions = f"""You are the agent for the pinned official Berkeley Function Calling Leaderboard V4 task {task_id}.
At each benchmark user turn, repeatedly choose one listed BFCL function until that turn's request is fully satisfied, then choose done.
Do not call shell, filesystem, web, MCP, collaboration, or any other Codex tool. The harness alone executes BFCL functions and returns their outputs.
A tool action sets an exact official tool_name and a JSON object encoded in arguments_json.
A done action leaves tool_name and arguments_json empty.
Never invent a tool or parameter. Use only this unchanged official BFCL function documentation:
{tools_json}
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
                    "Return only the JSON object required by the supplied output "
                    "schema. Never invoke a Codex tool."
                ),
                "ephemeral": True,
                "environments": [],
                "dynamicTools": [],
                "serviceName": "cash-burst-bfcl",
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
                "outputSchema": ACTION_SCHEMA,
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
                raise DriverError("Codex BFCL turn timed out")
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
                terminal = _terminal_turn_error(params)
                if terminal is None:
                    continue
                raise DriverError(terminal)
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
            raise ProtocolError("Codex final BFCL action is not JSON") from exc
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
        self.log_path.write_text(scrub("".join(self._stderr)))


def _load_official(
    source: Path, task_selector: str
) -> tuple[
    Path,
    dict[str, Any],
    dict[str, Any],
    list[dict[str, Any]],
    dict[str, Any],
    dict[str, Any],
]:
    import bfcl_eval

    installed_package = Path(next(iter(bfcl_eval.__path__))).resolve()
    installed = installed_package.parent
    source_task, source_truth, source_docs, spec = verify_official_payloads(
        source, task_selector
    )
    task, truth, docs, installed_spec = verify_official_payloads(
        installed, task_selector
    )
    if (task, truth, docs, installed_spec) != (
        source_task,
        source_truth,
        source_docs,
        spec,
    ):
        raise DriverError("installed BFCL payloads differ from pinned Gorilla source")
    source_files = source_files_for_task(task_selector)
    source_file_hashes = {
        name: sha256_file(source / relative)
        for name, (relative, _expected) in source_files.items()
    }
    installed_file_hashes = {
        name: sha256_file(installed / relative)
        for name, (relative, _expected) in source_files.items()
    }
    source_function_doc_hashes = {
        name: sha256_file(source / "bfcl_eval/data/multi_turn_func_doc" / name)
        for name in spec["function_docs"]
    }
    installed_function_doc_hashes = {
        name: sha256_file(installed / "bfcl_eval/data/multi_turn_func_doc" / name)
        for name in spec["function_docs"]
    }
    runtime_root = source.parent.parent
    wheel = runtime_root / BFCL_WHEEL
    if not wheel.is_file() or sha256_file(wheel) != BFCL_WHEEL_SHA256:
        raise DriverError("installed BFCL wheel is missing or does not match the pin")
    provenance = {
        "schema_version": 1,
        "source": {
            "url": SOURCE_URL,
            "revision": SOURCE_REVISION,
            "path": str(source),
            "file_hashes": source_file_hashes,
        },
        "installed": {
            "release": importlib.metadata.version("bfcl-eval"),
            "package_root": str(installed_package),
            "distribution_root": str(installed),
            "wheel_sha256": BFCL_WHEEL_SHA256,
            "file_hashes": installed_file_hashes,
        },
        "wheel_sha256": BFCL_WHEEL_SHA256,
        "task_selector": task_selector,
        "category": spec["category"],
        "long_context": spec["long_context"],
        "dataset_path": spec["source_files"]["dataset"][0],
        "ground_truth_path": spec["source_files"]["ground_truth"][0],
        "function_doc_hashes": dict(spec["function_docs"]),
        "source_function_doc_hashes": source_function_doc_hashes,
        "installed_function_doc_hashes": installed_function_doc_hashes,
        "task_canonical_sha256": spec["task_sha256"],
        "ground_truth_canonical_sha256": spec["ground_truth_sha256"],
        "turn_count": spec["turn_count"],
        "ground_truth_call_count": spec["ground_truth_call_count"],
        "official_scorer": OFFICIAL_SCORER,
        "executor_semantics": dict(spec["executor_semantics"])
        if "executor_semantics" in spec
        else {
            "function": "bfcl_eval.eval_checker.multi_turn_eval.multi_turn_utils.execute_multi_turn_func_call",
            "argument": "long_context",
            "value": spec["long_context"],
        },
        "adapter": {
            "driver_sha256": sha256_file(Path(__file__).resolve()),
            "protocol_sha256": sha256_file(Path(__file__).with_name("protocol.py")),
            "outer_adapter_sha256": sha256_file(
                Path(__file__).resolve().parents[1] / "bfcl_adapter.py"
            ),
        },
        "app_server_runtime_isolation": app_server_runtime_provenance(),
        "python": f"{platform.python_implementation()} {platform.python_version()}",
    }
    if provenance["installed"]["release"] != BFCL_RELEASE:
        raise DriverError("installed BFCL release changed")
    return installed, task, truth, docs, provenance, spec


def _score(
    *,
    decoded_turns: list[list[list[str]]],
    task: dict[str, Any],
    truth: dict[str, Any],
    model_name: str,
    spec: dict[str, Any],
) -> dict[str, Any]:
    from bfcl_eval.eval_checker.multi_turn_eval.multi_turn_checker import (
        multi_turn_checker,
    )

    result = multi_turn_checker(
        decoded_turns,
        truth["ground_truth"],
        copy.deepcopy(task),
        spec["category"],
        model_name,
    )
    if not isinstance(result, dict) or not isinstance(result.get("valid"), bool):
        raise DriverError("unchanged BFCL scorer returned a malformed result")
    return result


def _write_official_inputs(
    artifacts: Path,
    *,
    task: dict[str, Any],
    truth: dict[str, Any],
    docs: list[dict[str, Any]],
    task_selector: str,
) -> None:
    _dump(
        artifacts / "official_input.json",
        {
            "task": task,
            "function_docs": docs,
            "task_selector": task_selector,
        },
    )
    _dump(artifacts / "official_ground_truth.json", truth)


def run_smoke(
    artifacts: Path,
    source: Path,
    request: dict[str, Any],
) -> dict[str, Any]:
    task_selector = request["task_selector"]
    _installed, task, truth, docs, provenance, _spec = _load_official(source, task_selector)
    _write_official_inputs(
        artifacts, task=task, truth=truth, docs=docs, task_selector=task_selector
    )
    decoded_turns = [[list(turn)] for turn in truth["ground_truth"]]
    score = _score(
        decoded_turns=decoded_turns,
        task=task,
        truth=truth,
        model_name="cash_burst_scorer_smoke_positive",
        spec=_spec,
    )
    negative_decoded_turns = copy.deepcopy(decoded_turns)
    negative_decoded_turns[0] = [["mkdir(dir_name='unexpected')"]]
    negative_score = _score(
        decoded_turns=negative_decoded_turns,
        task=task,
        truth=truth,
        model_name="cash_burst_scorer_smoke_negative",
        spec=_spec,
    )
    if not score["valid"] or negative_score["valid"]:
        raise DriverError(
            "official BFCL scorer controls did not separate valid and invalid calls"
        )
    _dump(
        artifacts / "official_score.json",
        {
            "unchanged_scorer_result": _json_safe(score),
            "decoded_calls": decoded_turns,
            "negative_control": {
                "unchanged_scorer_result": _json_safe(negative_score),
                "decoded_calls": negative_decoded_turns,
            },
        },
    )
    provenance["mode"] = "scorer_smoke"
    provenance["seed"] = request["seed"]
    _dump(artifacts / "provenance.json", provenance)
    return {
        "status": "complete_official_scorer_smoke",
        "official_success": score["valid"],
        "official_reward": float(score["valid"]),
        "score_source": OFFICIAL_SCORER,
        "task_selector": task_selector,
        "category": _spec["category"],
        "long_context": _spec["long_context"],
        "official_score": float(score["valid"]),
        "turn_count": _spec["turn_count"],
        "ground_truth_call_count": _spec["ground_truth_call_count"],
        "executor_semantics": provenance["executor_semantics"],
        "smoke_only": True,
        "model_traffic": False,
        "app_server_runtime_isolation": provenance["app_server_runtime_isolation"],
        "source": provenance["source"],
    }


def _user_turn_prompt(turn_index: int, messages: list[dict[str, Any]]) -> str:
    return (
        f"Begin official BFCL user turn {turn_index + 1}. "
        "Choose the next BFCL action for these unchanged official messages:\n"
        + json.dumps(messages, ensure_ascii=False, sort_keys=True)
    )


def _tool_result_prompt(
    *, turn_index: int, call: str, execution_results: list[str]
) -> str:
    return (
        f"Official BFCL tool execution for user turn {turn_index + 1} completed.\n"
        f"Call: {call}\n"
        "Official execution results: "
        + json.dumps(execution_results, ensure_ascii=False)
        + "\nChoose the next BFCL action for the same user turn."
    )


def run_agent(
    artifacts: Path,
    source: Path,
    request: dict[str, Any],
) -> dict[str, Any]:
    endpoint = validate_endpoint(request.get("endpoint"))
    idle_seconds = validate_idle_seconds(request.get("idle_seconds"))
    checkpoint_settle_seconds = request.get("checkpoint_settle_seconds", 0)
    if (
        not isinstance(checkpoint_settle_seconds, (int, float))
        or isinstance(checkpoint_settle_seconds, bool)
        or checkpoint_settle_seconds < 0
        or checkpoint_settle_seconds > 120
    ):
        raise ProtocolError("checkpoint_settle_seconds must be between 0 and 120")
    codex_bin = Path(request["codex_bin"]).resolve()
    codex_home = Path(request["codex_home"]).resolve()
    if not codex_bin.is_file() or not codex_home.is_dir():
        raise DriverError("Codex executable or authentication home is unavailable")
    max_steps = request.get("max_steps_per_turn")
    if (
        not isinstance(max_steps, int)
        or isinstance(max_steps, bool)
        or not 1 <= max_steps <= 20
    ):
        raise ProtocolError("max_steps_per_turn must be an integer from 1 to 20")

    task_selector = request["task_selector"]
    _installed, task, truth, docs, provenance, spec = _load_official(
        source, task_selector
    )
    _write_official_inputs(
        artifacts, task=task, truth=truth, docs=docs, task_selector=task_selector
    )
    tool_docs = {doc["name"]: doc for doc in docs}
    raw_output = artifacts / "raw_model_output.jsonl"
    trajectory = artifacts / "trajectory.jsonl"
    raw_output.write_text("")
    trajectory.write_text("")
    bridge: AppServer | None = None
    decoded_turns: list[list[list[str]]] = []
    native_result_turns: list[list[list[dict[str, str]]]] = []
    idle_observations: list[float] = []
    total_provider_turns = 0
    boundary_signal_count = 0
    try:
        bridge = AppServer(
            codex_bin=codex_bin,
            endpoint=endpoint,
            model=request["model"],
            cwd=source,
            log_path=artifacts / "codex_app_server.stderr.log",
            tool_docs=docs,
            task_id=spec["task_id"],
        )
        fingerprint = bridge.session_fingerprint()
        for turn_index, messages in enumerate(task["question"]):
            observed_idle = 0.0
            if turn_index:
                idle_started = time.monotonic()
                time.sleep(idle_seconds)
                if checkpoint_settle_seconds:
                    time.sleep(float(checkpoint_settle_seconds))
                observed_idle = time.monotonic() - idle_started
                boundary_signal_count += int(_signal_idle_boundary(turn_index))
            idle_observations.append(observed_idle)
            prompt = _user_turn_prompt(turn_index, messages)
            decoded_steps: list[list[str]] = []
            native_steps: list[list[dict[str, str]]] = []
            completed = False
            for step_index in range(max_steps):
                response = bridge.turn(prompt)
                total_provider_turns += 1
                action = validate_action(response["parsed"], tool_docs)
                _append_jsonl(
                    raw_output,
                    {
                        "turn": turn_index,
                        "step": step_index,
                        "raw_final_model_output": response["raw"],
                        "parsed_action": action,
                        "elapsed_seconds": response["elapsed_seconds"],
                    },
                )
                if action["kind"] == "done":
                    completed = True
                    _append_jsonl(
                        trajectory,
                        {
                            "kind": "turn_complete",
                            "turn": turn_index,
                            "step": step_index,
                            "observed_idle_seconds": round(observed_idle, 6),
                        },
                    )
                    break
                call = action_to_official_call(action)
                from bfcl_eval.eval_checker.multi_turn_eval.multi_turn_utils import (
                    execute_multi_turn_func_call,
                )

                execution_results, _instances = execute_multi_turn_func_call(
                    [call],
                    task["initial_config"],
                    task["involved_classes"],
                    "cash_burst_codex",
                    spec["task_id"],
                    # This flag is supplied only by the exact registered task
                    # metadata. Never infer it from a category substring.
                    long_context=bool(spec["long_context"]),
                    is_evaL_run=False,
                )
                if (
                    not isinstance(execution_results, list)
                    or len(execution_results) != 1
                ):
                    raise DriverError(
                        "official BFCL executor returned malformed output"
                    )
                decoded_steps.append([call])
                native_steps.append([{action["tool_name"]: action["arguments_json"]}])
                _append_jsonl(
                    trajectory,
                    {
                        "kind": "official_tool_step",
                        "turn": turn_index,
                        "step": step_index,
                        "call": call,
                        "execution_results": execution_results,
                        "observed_idle_seconds": round(observed_idle, 6),
                    },
                )
                prompt = _tool_result_prompt(
                    turn_index=turn_index,
                    call=call,
                    execution_results=execution_results,
                )
            if not completed:
                raise ProtocolError(
                    f"Codex did not complete BFCL user turn {turn_index + 1} "
                    f"within {max_steps} steps"
                )
            decoded_turns.append(decoded_steps)
            native_result_turns.append(native_steps)
        score = _score(
            decoded_turns=decoded_turns,
            task=task,
            truth=truth,
            model_name="cash_burst_codex",
            spec=spec,
        )
        _dump(
            artifacts / "official_score.json",
            {
                "unchanged_scorer_result": _json_safe(score),
                "decoded_calls": decoded_turns,
                "native_model_result": {
                    "id": spec["task_id"],
                    "result": native_result_turns,
                },
            },
        )
        provenance.update(
            {
                "mode": "live_cash_burst",
                "model": request["model"],
                "endpoint": endpoint,
                "session_fingerprint": fingerprint,
                "seed": request["seed"],
                "requested_idle_seconds": idle_seconds,
                "checkpoint_settle_seconds": checkpoint_settle_seconds,
                "observed_idle_seconds": [
                    round(value, 6) for value in idle_observations
                ],
                "provider_turn_count": total_provider_turns,
                "boundary_signal_count": boundary_signal_count,
                "all_model_traffic_route": "cash_burst",
                "codex_tools_enabled": False,
            }
        )
        _dump(artifacts / "provenance.json", provenance)
        return {
            "status": "complete_official",
            "official_success": score["valid"],
            "official_reward": float(score["valid"]),
            "score_source": OFFICIAL_SCORER,
            "task_selector": task_selector,
            "category": spec["category"],
            "long_context": spec["long_context"],
            "official_score": float(score["valid"]),
            "turn_count": spec["turn_count"],
            "ground_truth_call_count": spec["ground_truth_call_count"],
            "executor_semantics": provenance["executor_semantics"],
            "model": request["model"],
            "session_fingerprint": fingerprint,
            "provider_turn_count": total_provider_turns,
            "boundary_signal_count": boundary_signal_count,
            "requested_idle_seconds": idle_seconds,
            "observed_idle_seconds": [round(value, 6) for value in idle_observations],
            "model_traffic": True,
            "all_model_traffic_route": "cash_burst",
            "source": provenance["source"],
            "app_server_runtime_isolation": provenance["app_server_runtime_isolation"],
        }
    finally:
        if bridge is not None:
            bridge.close()


def run_long_horizon_agent(
    artifacts: Path,
    source: Path,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Run the registered BFCL tasks in one persistent thread.

    Each task keeps its own official executor state and score, while the
    Codex app-server thread, Cash Burst session, and provider route remain
    continuous across all twenty genuine user turns. No synthetic turns are
    inserted; the only waits are the registered outer user-idle boundaries.
    """
    endpoint = validate_endpoint(request.get("endpoint"))
    idle_seconds = validate_idle_seconds(request.get("idle_seconds"))
    checkpoint_settle_seconds = request.get("checkpoint_settle_seconds", 0)
    if (
        not isinstance(checkpoint_settle_seconds, (int, float))
        or isinstance(checkpoint_settle_seconds, bool)
        or checkpoint_settle_seconds < 0
        or checkpoint_settle_seconds > 120
    ):
        raise ProtocolError("checkpoint_settle_seconds must be between 0 and 120")
    codex_bin = Path(request["codex_bin"]).resolve()
    codex_home = Path(request["codex_home"]).resolve()
    if not codex_bin.is_file() or not codex_home.is_dir():
        raise DriverError("Codex executable or authentication home is unavailable")
    max_steps = request.get("max_steps_per_turn")
    if (
        not isinstance(max_steps, int)
        or isinstance(max_steps, bool)
        or not 1 <= max_steps <= 20
    ):
        raise ProtocolError("max_steps_per_turn must be an integer from 1 to 20")
    selectors = request.get("task_selectors")
    if not isinstance(selectors, list) or not selectors:
        raise ProtocolError("task_selectors must be a non-empty list")
    if len(selectors) != len(set(selectors)):
        raise ProtocolError("task_selectors must not repeat a task")

    loaded: list[tuple[str, dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any], dict[str, Any]]] = []
    all_docs: dict[str, dict[str, Any]] = {}
    for task_selector in selectors:
        if not isinstance(task_selector, str):
            raise ProtocolError("task selectors must be strings")
        _installed, task, truth, docs, provenance, spec = _load_official(
            source, task_selector
        )
        loaded.append((task_selector, task, truth, docs, provenance, spec))
        for doc in docs:
            name = doc.get("name")
            if not isinstance(name, str):
                raise ProtocolError("official function documentation lacks a name")
            prior = all_docs.get(name)
            if prior is not None and prior != doc:
                raise ProtocolError(f"function documentation conflicts across tasks: {name}")
            all_docs[name] = doc
    expected_turns = sum(spec["turn_count"] for *_prefix, spec in loaded)
    expected_boundaries = max(0, expected_turns - 1)
    registered_boundary_waits = request.get("boundary_wait_seconds")
    if registered_boundary_waits is not None:
        if (
            not isinstance(registered_boundary_waits, list)
            or len(registered_boundary_waits) != expected_boundaries
            or any(
                isinstance(wait, bool)
                or not isinstance(wait, (int, float))
                or wait < 0
                or wait > 7200
                for wait in registered_boundary_waits
            )
        ):
            raise ProtocolError(
                "boundary_wait_seconds must contain one bounded nonnegative wait per boundary"
            )
        registered_boundary_waits = [float(wait) for wait in registered_boundary_waits]
    raw_output = artifacts / "raw_model_output.jsonl"
    trajectory = artifacts / "trajectory.jsonl"
    raw_output.write_text("")
    trajectory.write_text("")
    bridge: AppServer | None = None
    task_scores: list[dict[str, Any]] = []
    task_provenance: list[dict[str, Any]] = []
    task_turns: dict[str, Any] = {}
    idle_observations: list[float] = []
    total_provider_turns = 0
    boundary_signal_count = 0
    global_turn = 0
    heartbeat = ProgressHeartbeat(artifacts / "progress.ndjson")
    try:
        bridge = AppServer(
            codex_bin=codex_bin,
            endpoint=endpoint,
            model=request["model"],
            cwd=source,
            log_path=artifacts / "codex_app_server.stderr.log",
            tool_docs=[all_docs[name] for name in sorted(all_docs)],
            task_id="cash-burst-bfcl-long-horizon-"
            + "-".join(selector.rsplit("_", 1)[-1] for selector in selectors),
        )
        fingerprint = bridge.session_fingerprint()
        for task_selector, task, truth, docs, provenance, spec in loaded:
            task_provenance.append(
                {
                    "task_selector": task_selector,
                    "source": provenance["source"],
                    "installed": provenance["installed"],
                    "task_canonical_sha256": provenance["task_canonical_sha256"],
                    "ground_truth_canonical_sha256": provenance[
                        "ground_truth_canonical_sha256"
                    ],
                    "function_doc_hashes": provenance["function_doc_hashes"],
                    "turn_count": provenance["turn_count"],
                    "ground_truth_call_count": provenance["ground_truth_call_count"],
                    "category": provenance["category"],
                    "long_context": provenance["long_context"],
                }
            )
            task_artifacts = artifacts / "tasks" / spec["task_id"]
            _write_official_inputs(
                task_artifacts,
                task=task,
                truth=truth,
                docs=docs,
                task_selector=task_selector,
            )
            decoded_turns: list[list[list[str]]] = []
            native_result_turns: list[list[list[dict[str, str]]]] = []
            task_idle: list[float] = []
            task_config = copy.deepcopy(task["initial_config"])
            for turn_index, messages in enumerate(task["question"]):
                observed_idle = 0.0
                if global_turn:
                    idle_started = time.monotonic()
                    if registered_boundary_waits is None:
                        time.sleep(idle_seconds)
                        if checkpoint_settle_seconds:
                            time.sleep(float(checkpoint_settle_seconds))
                    else:
                        time.sleep(registered_boundary_waits[global_turn - 1])
                    observed_idle = time.monotonic() - idle_started
                    boundary_sequence = global_turn
                    boundary_signal_count += int(_signal_idle_boundary(boundary_sequence))
                idle_observations.append(observed_idle)
                task_idle.append(observed_idle)
                prompt = _user_turn_prompt(turn_index, messages)
                prompt = (
                    f"This is official BFCL task {spec['task_id']} in a persistent "
                    f"multi-task session. Complete only its user turn {turn_index + 1}.\n"
                    + prompt
                )
                heartbeat.emit(
                    "official_turn_started",
                    task_selector=task_selector,
                    task_id=spec["task_id"],
                    task_turn=turn_index,
                    global_turn=global_turn,
                )
                decoded_steps: list[list[str]] = []
                native_steps: list[list[dict[str, str]]] = []
                completed = False
                for step_index in range(max_steps):
                    call_started = time.monotonic()
                    heartbeat.start_provider_call(
                        task_selector=task_selector,
                        global_turn=global_turn,
                        step=step_index,
                    )
                    try:
                        response = bridge.turn(prompt)
                    except Exception:
                        heartbeat.finish_provider_call(
                            task_selector=task_selector,
                            global_turn=global_turn,
                            step=step_index,
                            outcome="error",
                            elapsed_seconds=time.monotonic() - call_started,
                        )
                        raise
                    heartbeat.finish_provider_call(
                        task_selector=task_selector,
                        global_turn=global_turn,
                        step=step_index,
                        outcome="success",
                        elapsed_seconds=time.monotonic() - call_started,
                    )
                    total_provider_turns += 1
                    action = validate_action(response["parsed"], all_docs)
                    _append_jsonl(
                        raw_output,
                        {
                            "task_selector": task_selector,
                            "turn": turn_index,
                            "global_turn": global_turn,
                            "step": step_index,
                            "raw_final_model_output": response["raw"],
                            "parsed_action": action,
                            "elapsed_seconds": response["elapsed_seconds"],
                        },
                    )
                    if action["kind"] == "done":
                        completed = True
                        _append_jsonl(
                            trajectory,
                            {
                                "kind": "turn_complete",
                                "task_selector": task_selector,
                                "turn": turn_index,
                                "global_turn": global_turn,
                                "step": step_index,
                                "observed_idle_seconds": round(observed_idle, 6),
                            },
                        )
                        break
                    call = action_to_official_call(action)
                    from bfcl_eval.eval_checker.multi_turn_eval.multi_turn_utils import (
                        execute_multi_turn_func_call,
                    )

                    execution_results, _instances = execute_multi_turn_func_call(
                        [call],
                        task_config,
                        task["involved_classes"],
                        f"cash_burst_codex_{spec['task_id']}",
                        spec["task_id"],
                        long_context=bool(spec["long_context"]),
                        is_evaL_run=False,
                    )
                    if not isinstance(execution_results, list) or len(execution_results) != 1:
                        raise DriverError("official BFCL executor returned malformed output")
                    decoded_steps.append([call])
                    native_steps.append([{action["tool_name"]: action["arguments_json"]}])
                    _append_jsonl(
                        trajectory,
                        {
                            "kind": "official_tool_step",
                            "task_selector": task_selector,
                            "turn": turn_index,
                            "global_turn": global_turn,
                            "step": step_index,
                            "call": call,
                            "execution_results": execution_results,
                            "observed_idle_seconds": round(observed_idle, 6),
                        },
                    )
                    prompt = _tool_result_prompt(
                        turn_index=turn_index,
                        call=call,
                        execution_results=execution_results,
                    )
                if not completed:
                    raise ProtocolError(
                        f"Codex did not complete BFCL task {spec['task_id']} "
                        f"user turn {turn_index + 1} within {max_steps} steps"
                    )
                decoded_turns.append(decoded_steps)
                native_result_turns.append(native_steps)
                heartbeat.emit(
                    "official_turn_completed",
                    task_selector=task_selector,
                    task_id=spec["task_id"],
                    task_turn=turn_index,
                    global_turn=global_turn,
                )
                global_turn += 1
            score = _score(
                decoded_turns=decoded_turns,
                task=task,
                truth=truth,
                model_name=f"cash_burst_codex_{spec['task_id']}",
                spec=spec,
            )
            _dump(
                task_artifacts / "official_score.json",
                {
                    "unchanged_scorer_result": _json_safe(score),
                    "decoded_calls": decoded_turns,
                    "native_model_result": {
                        "id": spec["task_id"],
                        "result": native_result_turns,
                    },
                },
            )
            task_scores.append(
                {
                    "task_selector": task_selector,
                    "task_id": spec["task_id"],
                    "official_success": bool(score["valid"]),
                    "official_score": float(score["valid"]),
                    "turn_count": spec["turn_count"],
                    "ground_truth_call_count": spec["ground_truth_call_count"],
                }
            )
            task_turns[task_selector] = {
                "turn_count": len(decoded_turns),
                "idle_seconds": [round(value, 6) for value in task_idle],
            }
        if global_turn != expected_turns:
            raise ProtocolError("persistent BFCL session exited before all registered turns")
        if boundary_signal_count not in {0, expected_boundaries}:
            raise ProtocolError("BFCL boundary signal count does not match the registered horizon")
        all_success = all(item["official_success"] for item in task_scores)
        base_provenance = loaded[0][4]
        base_provenance.update(
            {
                "mode": "live_cash_burst_long_horizon",
                "model": request["model"],
                "endpoint": endpoint,
                "session_fingerprint": fingerprint,
                "seed": request["seed"],
                "requested_idle_seconds": idle_seconds,
                "checkpoint_settle_seconds": checkpoint_settle_seconds,
                "registered_boundary_wait_seconds": (
                    None
                    if registered_boundary_waits is None
                    else [round(value, 6) for value in registered_boundary_waits]
                ),
                "task_selectors": list(selectors),
                "task_scores": task_scores,
                "task_provenance": task_provenance,
                "task_turns": task_turns,
                "registered_turn_count": expected_turns,
                "registered_boundary_count": expected_boundaries,
                "observed_idle_seconds": [round(value, 6) for value in idle_observations],
                "provider_turn_count": total_provider_turns,
                "boundary_signal_count": boundary_signal_count,
                "all_model_traffic_route": "cash_burst",
                "persistent_thread": True,
                "codex_tools_enabled": False,
                "app_server_runtime_isolation": app_server_runtime_provenance(),
            }
        )
        _dump(artifacts / "provenance.json", base_provenance)
        return {
            "status": "complete_official_long_horizon",
            "official_success": all_success,
            "official_reward": float(all_success),
            "score_source": OFFICIAL_SCORER,
            "task_selectors": list(selectors),
            "task_scores": task_scores,
            "registered_turn_count": expected_turns,
            "registered_boundary_count": expected_boundaries,
            "provider_turn_count": total_provider_turns,
            "boundary_signal_count": boundary_signal_count,
            "model": request["model"],
            "session_fingerprint": fingerprint,
            "persistent_thread": True,
            "registered_boundary_wait_seconds": (
                None
                if registered_boundary_waits is None
                else [round(value, 6) for value in registered_boundary_waits]
            ),
            "requested_idle_seconds": idle_seconds,
            "checkpoint_settle_seconds": checkpoint_settle_seconds,
            "observed_idle_seconds": [
                round(value, 6) for value in idle_observations
            ],
            "model_traffic": True,
            "all_model_traffic_route": "cash_burst",
            "app_server_runtime_isolation": base_provenance[
                "app_server_runtime_isolation"
            ],
            "source": base_provenance["source"],
        }
    finally:
        heartbeat.close()
        if bridge is not None:
            bridge.close()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("smoke", "run", "long_run"))
    parser.add_argument("--request", required=True)
    parser.add_argument("--artifacts", required=True)
    parser.add_argument("--source", required=True)
    args = parser.parse_args(argv)
    artifacts = Path(args.artifacts).resolve()
    source = Path(args.source).resolve()
    request = json.loads(Path(args.request).read_text())
    try:
        from protocol import task_spec

        if args.mode == "long_run":
            selectors = request.get("task_selectors")
            if not isinstance(selectors, list):
                raise ProtocolError("long_run request lacks task selectors")
            for task_selector in selectors:
                if not isinstance(task_selector, str):
                    raise ProtocolError("long_run task selectors must be strings")
                task_spec(task_selector)
            result = run_long_horizon_agent(artifacts, source, request)
        else:
            task_selector = request.get("task_selector")
            if not isinstance(task_selector, str):
                raise ProtocolError("request lacks BFCL task selector")
            task_spec(task_selector)
            result = (
                run_smoke(artifacts, source, request)
                if args.mode == "smoke"
                else run_agent(artifacts, source, request)
            )
        _dump(artifacts / "adapter_result.json", result)
        return 0
    except Exception as exc:
        failure = {
            "status": "incomplete_infrastructure",
            "official_success": None,
            "official_reward": None,
            "score_source": None,
            "task_selector": request.get("task_selector"),
            "blocker": scrub(f"{type(exc).__name__}: {exc}"),
        }
        _dump(artifacts / "adapter_result.json", failure)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
