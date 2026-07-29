"""Harbor external agent that keeps one Codex thread routed through Cash Burst."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
from pathlib import Path
from urllib.parse import urlsplit

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext


class CashBurstCodexAgent(BaseAgent):
    SUPPORTS_ATIF = False

    @staticmethod
    def name() -> str:
        return "cash-burst-codex-external"

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        endpoint: str | None = None,
        session_label: str | None = None,
        codex_home: str | None = None,
        codex_binary: str = "/opt/homebrew/bin/codex",
        idle_seconds: float = 16.0,
        max_steps: int = 4,
        codex_timeout_seconds: float = 300.0,
        **kwargs,
    ):
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        self.endpoint = self._validate_endpoint(endpoint or "")
        self.session_label = session_label or ""
        if not self.session_label or len(self.session_label) > 128:
            raise ValueError(
                "session_label is required and must be at most 128 characters"
            )
        self.codex_home = Path(codex_home or "").resolve()
        self.codex_binary = Path(codex_binary).resolve()
        self.idle_seconds = float(idle_seconds)
        self.max_steps = int(max_steps)
        self.codex_timeout_seconds = float(codex_timeout_seconds)
        if (
            not self.codex_home.is_dir()
            or not (self.codex_home / "auth.json").is_file()
        ):
            raise ValueError("host Codex authentication metadata is unavailable")
        if not self.codex_binary.is_file():
            raise ValueError("Codex executable is unavailable")
        if not math.isfinite(self.idle_seconds) or not 0 <= self.idle_seconds <= 90:
            raise ValueError("idle_seconds must be finite and between 0 and 90")
        if not 1 <= self.max_steps <= 12:
            raise ValueError("max_steps must be between 1 and 12")
        if (
            not math.isfinite(self.codex_timeout_seconds)
            or not 1 <= self.codex_timeout_seconds <= 600
        ):
            raise ValueError(
                "codex_timeout_seconds must be finite and between 1 and 600"
            )

    @staticmethod
    def _validate_endpoint(endpoint: str) -> str:
        parsed = urlsplit(endpoint)
        try:
            host = ipaddress.ip_address(parsed.hostname or "")
        except ValueError as error:
            raise ValueError("endpoint hostname must be a loopback IP") from error
        try:
            port = parsed.port
        except ValueError as error:
            raise ValueError("endpoint port is invalid") from error
        if (
            parsed.scheme != "http"
            or not host.is_loopback
            or port is None
            or parsed.path.rstrip("/") != "/v1"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "endpoint must be an unauthenticated loopback Cash Burst /v1 URL"
            )
        return endpoint.rstrip("/")

    def version(self) -> str:
        return "1.0.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    def _schema(self) -> Path:
        path = self.logs_dir / "decision-schema.json"
        path.write_text(
            json.dumps(
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["kind", "command", "explanation"],
                    "properties": {
                        "kind": {"type": "string", "enum": ["command", "finish"]},
                        "command": {"type": "string"},
                        "explanation": {"type": "string"},
                    },
                },
                sort_keys=True,
            )
            + "\n"
        )
        return path

    def _options(self, schema: Path, decision: Path) -> list[str]:
        model = self.model_name or "gpt-5.6-terra"
        return [
            "--json",
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "-m",
            model,
            "-c",
            'model_provider="cash_burst"',
            "-c",
            'model_providers.cash_burst.name="Cash Burst"',
            "-c",
            f'model_providers.cash_burst.base_url="{self.endpoint}"',
            "-c",
            'model_providers.cash_burst.wire_api="responses"',
            "-c",
            "model_providers.cash_burst.requires_openai_auth=true",
            "-c",
            "model_providers.cash_burst.supports_websockets=false",
            "-c",
            'sandbox_mode="read-only"',
            "--output-schema",
            str(schema),
            "--output-last-message",
            str(decision),
        ]

    async def _invoke(
        self, argv: list[str], step: int, workspace: Path
    ) -> tuple[str, dict]:
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.codex_home)
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=workspace,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_raw, stderr_raw = await asyncio.wait_for(
                process.communicate(), timeout=self.codex_timeout_seconds
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise RuntimeError("Codex planning call timed out")
        stdout = stdout_raw.decode(errors="replace")
        stderr = stderr_raw.decode(errors="replace")
        (self.logs_dir / f"codex-step-{step:02d}.stdout.jsonl").write_text(stdout)
        (self.logs_dir / f"codex-step-{step:02d}.stderr.txt").write_text(stderr)
        if process.returncode != 0:
            raise RuntimeError(f"Codex planning call exited {process.returncode}")
        thread_id = ""
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "thread.started" and isinstance(
                event.get("thread_id"), str
            ):
                thread_id = event["thread_id"]
            item = event.get("item")
            item_type = item.get("type", "") if isinstance(item, dict) else ""
            if item_type and any(
                token in item_type
                for token in ("command", "file_change", "mcp", "tool", "web_search")
            ):
                raise RuntimeError(
                    f"Codex attempted a host-side tool action: {item_type}"
                )
        decision_path = self.logs_dir / f"decision-{step:02d}.json"
        try:
            decision = json.loads(decision_path.read_text())
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(
                "Codex did not emit a valid structured decision"
            ) from error
        if set(decision) != {"kind", "command", "explanation"}:
            raise RuntimeError("Codex decision has an unexpected shape")
        if decision["kind"] not in ("command", "finish"):
            raise RuntimeError("Codex decision kind is invalid")
        if not all(
            isinstance(decision[key], str) for key in ("kind", "command", "explanation")
        ):
            raise RuntimeError("Codex decision fields must be strings")
        return thread_id, decision

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        schema = self._schema()
        workspace = self.logs_dir / "host-readonly-workspace"
        workspace.mkdir()
        initial = (
            "Act as an external terminal agent for an official Harbor task. "
            "You have no tools in this planning call and must not attempt any host-side tool use. "
            "Return one structured decision. For kind=command, provide exactly one POSIX shell "
            "command to run inside the isolated task container. After observations show the task "
            "is complete, return kind=finish with an empty command. Never request credentials.\n\n"
            f"Official task instruction:\n{instruction}"
        )
        thread_id = ""
        observation = initial
        commands = 0
        transcript: list[dict] = []
        for step in range(self.max_steps + 1):
            decision_path = self.logs_dir / f"decision-{step:02d}.json"
            options = self._options(schema, decision_path)
            if step == 0:
                argv = [str(self.codex_binary), "exec", *options, observation]
            else:
                argv = [
                    str(self.codex_binary),
                    "exec",
                    "resume",
                    *options,
                    thread_id,
                    observation,
                ]
            new_thread_id, decision = await self._invoke(argv, step, workspace)
            if step == 0:
                if not new_thread_id:
                    raise RuntimeError(
                        "Codex did not emit a resumable thread identifier"
                    )
                thread_id = new_thread_id
            elif new_thread_id and new_thread_id != thread_id:
                raise RuntimeError("Codex resume changed thread identity")
            if decision["kind"] == "finish":
                if decision["command"]:
                    raise RuntimeError("finish decision must have an empty command")
                if commands == 0:
                    raise RuntimeError(
                        "agent finished without acting in the task container"
                    )
                transcript.append({"step": step, "decision": decision})
                context.metadata = {
                    "codex_thread_id": thread_id,
                    "cash_burst_session_label": self.session_label,
                    "container_commands": commands,
                    "idle_seconds_between_turns": self.idle_seconds,
                    "all_model_calls_via_cash_burst": True,
                }
                (self.logs_dir / "external-agent-transcript.json").write_text(
                    json.dumps(transcript, indent=2, sort_keys=True) + "\n"
                )
                return
            command = decision["command"]
            if not command or "\x00" in command or len(command.encode()) > 8192:
                raise RuntimeError(
                    "container command is empty, contains NUL, or exceeds 8192 bytes"
                )
            if commands >= self.max_steps:
                raise RuntimeError(
                    "agent exceeded the configured container-command limit"
                )
            result = await environment.exec(command=command)
            commands += 1
            entry = {
                "step": step,
                "decision": decision,
                "environment": {
                    "return_code": result.return_code,
                    "stdout": result.stdout or "",
                    "stderr": result.stderr or "",
                },
            }
            transcript.append(entry)
            (self.logs_dir / f"environment-step-{step:02d}.json").write_text(
                json.dumps(entry["environment"], indent=2, sort_keys=True) + "\n"
            )
            if self.idle_seconds:
                await asyncio.sleep(self.idle_seconds)
            stdout = (result.stdout or "")[-20000:]
            stderr = (result.stderr or "")[-20000:]
            observation = (
                "The prior command ran inside the official isolated task container.\n"
                f"return_code={result.return_code}\n"
                f"stdout:\n{stdout}\n"
                f"stderr:\n{stderr}\n"
                "Return the next structured command decision or finish."
            )
        raise RuntimeError("agent exhausted its decision budget")
