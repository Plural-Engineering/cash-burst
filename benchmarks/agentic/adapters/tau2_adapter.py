#!/usr/bin/env python3
"""Pinned official Tau² adapter for the Cash Burst agentic policy pilot.

Integration contract
--------------------
The caller owns the Cash Burst daemon lifecycle and passes its loopback
``--endpoint`` plus an opaque per-trajectory ``--session-id``.  This adapter:

* verifies host Codex authentication without reading or copying credentials;
* clones and checks out exactly ``--revision``;
* installs the upstream lockfile with ``uv sync --frozen``;
* runs ``mock/create_task_1/base`` through persistent, ephemeral Codex
  app-server threads routed to the supplied endpoint;
* invokes upstream ``tau2 evaluate-trajs --fresh-tasks`` unchanged; and
* writes ``adapter_result.json`` with the upstream reward and upstream
  ``is_successful`` decision.

No probe, inferred reward, replacement task, or substitute scorer can become
``official_success``.  Any missing prerequisite or malformed artifact fails
closed with ``official_success: null`` and a non-zero exit status.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SUITE = "tau2_mock"
SOURCE_URL = "https://github.com/sierra-research/tau2-bench.git"
DEFAULT_REVISION = "fc0055dc4e0a316c3f83133267fbd6faaa770992"
TASK_SELECTOR = "mock/create_task_1/base"
OFFICIAL_SCORER = "tau2 evaluate-trajs --fresh-tasks"
HERE = Path(__file__).resolve().parent
DRIVER = HERE / "tau2" / "driver.py"
HEX40 = re.compile(r"^[0-9a-f]{40}$")
REDACT_FIELDS = ("authorization", "access_token", "refresh_token", "api_key")


class AdapterFailure(RuntimeError):
    """A fail-closed adapter error safe to include in local artifacts."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class CommandRecord:
    argv: list[str]
    returncode: int
    elapsed_seconds: float
    stdout: str
    stderr: str
    timed_out: bool = False


def scrub(text: str) -> str:
    """Redact auth-shaped fields without ever inspecting credential files."""
    result = text
    for marker in REDACT_FIELDS:
        result = re.sub(
            rf"(?i)({re.escape(marker)}[\"'\s:=]+)[^\s,\"']+",
            r"\1[redacted]",
            result,
        )
    return result[-16_000:]


def session_fingerprint(session_id: str) -> str:
    if not session_id or len(session_id) > 256 or any(c.isspace() for c in session_id):
        raise AdapterFailure(
            "incomplete_invalid_input",
            "session id must be nonblank, at most 256 characters, and contain no whitespace",
        )
    return hashlib.sha256(session_id.encode()).hexdigest()[:20]


def validate_revision(revision: str) -> str:
    if not HEX40.fullmatch(revision):
        raise AdapterFailure(
            "incomplete_invalid_input",
            "revision must be a lowercase 40-character Git object id",
        )
    return revision


def validate_endpoint(endpoint: str) -> str:
    parsed = urlparse(endpoint)
    if parsed.scheme != "http" or parsed.hostname not in {
        "127.0.0.1",
        "::1",
        "localhost",
    }:
        raise AdapterFailure(
            "incomplete_invalid_input", "endpoint must be an HTTP loopback URL"
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise AdapterFailure(
            "incomplete_invalid_input",
            "endpoint cannot contain credentials, query, or fragment",
        )
    if not parsed.port:
        raise AdapterFailure(
            "incomplete_invalid_input", "endpoint must include an explicit port"
        )
    return endpoint.rstrip("/")


def clone_commands(repo: Path, revision: str) -> list[list[str]]:
    """Return the exact, reviewable source-acquisition command contract."""
    return [
        ["git", "init", str(repo)],
        ["git", "-C", str(repo), "remote", "add", "origin", SOURCE_URL],
        [
            "git",
            "-C",
            str(repo),
            "fetch",
            "--depth",
            "1",
            "origin",
            revision,
        ],
        ["git", "-C", str(repo), "checkout", "--detach", "FETCH_HEAD"],
    ]


def _run(
    argv: Sequence[os.PathLike[str] | str],
    records: list[CommandRecord],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> CommandRecord:
    safe_argv = [str(value) for value in argv]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            safe_argv,
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        record = CommandRecord(
            argv=safe_argv,
            returncode=proc.returncode,
            elapsed_seconds=round(time.monotonic() - started, 3),
            stdout=scrub(proc.stdout),
            stderr=scrub(proc.stderr),
        )
    except subprocess.TimeoutExpired as exc:
        stdout = (
            exc.stdout.decode(errors="replace")
            if isinstance(exc.stdout, bytes)
            else exc.stdout
        )
        stderr = (
            exc.stderr.decode(errors="replace")
            if isinstance(exc.stderr, bytes)
            else exc.stderr
        )
        record = CommandRecord(
            argv=safe_argv,
            returncode=124,
            elapsed_seconds=round(time.monotonic() - started, 3),
            stdout=scrub(stdout or ""),
            stderr=scrub(stderr or ""),
            timed_out=True,
        )
    records.append(record)
    return record


def _require_success(record: CommandRecord, status: str, message: str) -> CommandRecord:
    if record.returncode != 0:
        detail = record.stderr.strip().splitlines()
        suffix = f": {detail[-1]}" if detail else ""
        raise AdapterFailure(status, message + suffix)
    return record


def _require_executable(name_or_path: str, description: str) -> str:
    resolved = (
        str(Path(name_or_path).resolve())
        if Path(name_or_path).is_file()
        else shutil.which(name_or_path)
    )
    if not resolved:
        raise AdapterFailure(
            "incomplete_missing_dependency", f"{description} executable is unavailable"
        )
    return resolved


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _empty_result(args: argparse.Namespace, session_hash: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "suite": SUITE,
        "task_selector": TASK_SELECTOR,
        "official_scorer": OFFICIAL_SCORER,
        "source": {
            "url": SOURCE_URL,
            "requested_revision": args.revision,
            "resolved_revision": None,
        },
        "session_fingerprint": session_hash,
        "status": "incomplete",
        "official_success": None,
        "task_reward": None,
        "blocker": None,
        "artifacts": {
            "raw_results": "raw_results.json",
            "fresh_scored_results": "scored/updated_raw_results.json",
            "driver_summary": "driver_summary.json",
            "commands": "commands.json",
        },
    }


def execute(
    args: argparse.Namespace,
    records: list[CommandRecord],
    result: dict[str, Any],
) -> None:
    revision = validate_revision(args.revision)
    endpoint = validate_endpoint(args.endpoint)
    session_hash = session_fingerprint(args.session_id)
    artifact_dir = args.artifact_dir.resolve()
    if artifact_dir.exists() and any(artifact_dir.iterdir()):
        raise AdapterFailure(
            "incomplete_invalid_input",
            f"refusing to overwrite non-empty artifact directory {artifact_dir}",
        )
    artifact_dir.mkdir(parents=True, exist_ok=True)
    if result["session_fingerprint"] != session_hash:
        raise AdapterFailure(
            "incomplete_invalid_input", "internal session fingerprint mismatch"
        )
    git = _require_executable("git", "Git")
    uv = _require_executable(args.uv_bin, "uv")
    docker = _require_executable(args.docker_bin, "Docker")
    codex = _require_executable(args.codex_bin, "Codex")
    if not DRIVER.is_file():
        raise AdapterFailure(
            "incomplete_missing_dependency", f"driver is unavailable at {DRIVER}"
        )
    if not args.codex_home.is_dir():
        raise AdapterFailure(
            "incomplete_missing_auth", "host CODEX_HOME directory is unavailable"
        )

    docker_check = _run(
        [docker, "info", "--format", "{{.ServerVersion}} {{.OSType}}"],
        records,
        timeout=30,
    )
    _require_success(
        docker_check,
        "incomplete_missing_docker",
        "Docker daemon is required by the registered official-suite lane",
    )
    login_env = os.environ.copy()
    login_env["CODEX_HOME"] = str(args.codex_home.resolve())
    auth_check = _run([codex, "login", "status"], records, env=login_env, timeout=30)
    _require_success(
        auth_check,
        "incomplete_missing_auth",
        "Codex host authentication is unavailable",
    )
    # Do not retain authentication method output; success is the only provenance.
    records[-1] = CommandRecord(
        argv=auth_check.argv,
        returncode=auth_check.returncode,
        elapsed_seconds=auth_check.elapsed_seconds,
        stdout="[authenticated]\n",
        stderr="",
    )

    with tempfile.TemporaryDirectory(prefix="cash-burst-tau2-") as temp:
        checkout = Path(temp) / "tau2"
        commands = clone_commands(checkout, revision)
        for command in commands:
            command[0] = git
        for command in commands:
            record = _run(command, records, timeout=180)
            if record.returncode != 0:
                status = (
                    "blocked_source_revision_unresolvable"
                    if "fetch" in command
                    else "incomplete_source_checkout"
                )
                raise AdapterFailure(
                    status,
                    f"pinned upstream revision {revision} could not be checked out",
                )
        resolved = _require_success(
            _run([git, "-C", str(checkout), "rev-parse", "HEAD"], records, timeout=30),
            "incomplete_source_checkout",
            "unable to verify checked-out revision",
        ).stdout.strip()
        if resolved != revision:
            raise AdapterFailure(
                "incomplete_source_checkout",
                f"resolved revision {resolved!r} does not equal requested revision",
            )
        result["source"]["resolved_revision"] = resolved
        result["source"]["uv_lock_sha256"] = hashlib.sha256(
            (checkout / "uv.lock").read_bytes()
        ).hexdigest()
        result["source"]["driver_sha256"] = hashlib.sha256(
            DRIVER.read_bytes()
        ).hexdigest()

        _require_success(
            _run([uv, "sync", "--frozen"], records, cwd=checkout, timeout=900),
            "incomplete_dependency_install",
            "pinned Tau² environment installation failed",
        )
        _require_success(
            _run(
                [uv, "run", "--frozen", "tau2", "evaluate-trajs", "--help"],
                records,
                cwd=checkout,
                timeout=60,
            ),
            "incomplete_missing_scorer",
            "official Tau² scorer is unavailable after locked installation",
        )

        raw_results = artifact_dir / "raw_results.json"
        driver_summary = artifact_dir / "driver_summary.json"
        app_server_log = artifact_dir / "codex_app_server.stderr.log"
        driver_env = os.environ.copy()
        driver_env["CODEX_HOME"] = str(args.codex_home.resolve())
        session_label = f"tau2-{session_hash}"
        driver_run = _run(
            [
                uv,
                "run",
                "--frozen",
                "python",
                str(DRIVER),
                "run",
                "--repo",
                str(checkout),
                "--endpoint",
                endpoint,
                "--session-label",
                session_label,
                "--codex-bin",
                codex,
                "--model",
                args.model,
                "--idle-seconds",
                str(args.idle_seconds),
                "--seed",
                str(args.seed),
                "--raw-results",
                str(raw_results),
                "--summary",
                str(driver_summary),
                "--app-server-log",
                str(app_server_log),
            ],
            records,
            cwd=checkout,
            env=driver_env,
            timeout=args.task_timeout,
        )
        _require_success(
            driver_run,
            "incomplete_agent_or_environment",
            "official Tau² task did not complete through host Codex",
        )
        if not raw_results.is_file():
            raise AdapterFailure(
                "incomplete_malformed_output",
                "driver did not emit raw official Results",
            )

        scored_dir = artifact_dir / "scored"
        scorer = _run(
            [
                uv,
                "run",
                "--frozen",
                "tau2",
                "evaluate-trajs",
                str(raw_results),
                "--output-dir",
                str(scored_dir),
                "--fresh-tasks",
            ],
            records,
            cwd=checkout,
            timeout=300,
        )
        _require_success(
            scorer,
            "incomplete_scorer_failed",
            "unchanged upstream fresh-task scorer failed",
        )
        scored = scored_dir / f"updated_{raw_results.name}"
        parsed = artifact_dir / "official_score.json"
        parse_run = _run(
            [
                uv,
                "run",
                "--frozen",
                "python",
                str(DRIVER),
                "parse",
                "--scored-results",
                str(scored),
                "--output",
                str(parsed),
            ],
            records,
            cwd=checkout,
            timeout=60,
        )
        _require_success(
            parse_run,
            "incomplete_malformed_output",
            "fresh-task scorer artifact could not be parsed by upstream Tau² types",
        )
        try:
            official = json.loads(parsed.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise AdapterFailure(
                "incomplete_malformed_output", f"invalid official score artifact: {exc}"
            ) from exc
        if (
            official.get("task_id") != "create_task_1"
            or not isinstance(official.get("official_success"), bool)
            or not isinstance(official.get("task_reward"), (int, float))
        ):
            raise AdapterFailure(
                "incomplete_malformed_output",
                "official score artifact violates adapter contract",
            )
        result.update(
            {
                "status": "complete",
                "official_success": official["official_success"],
                "task_reward": official["task_reward"],
                "termination_reason": official["termination_reason"],
                "blocker": None,
            }
        )


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run pinned official Tau² mock/create_task_1/base through a caller-managed "
            "Cash Burst endpoint and emit only the unchanged fresh-task scorer result."
        )
    )
    parser.add_argument("--artifact-dir", required=True, type=Path)
    parser.add_argument(
        "--endpoint",
        required=True,
        help="Cash Burst loopback base URL, e.g. http://127.0.0.1:21000/v1",
    )
    parser.add_argument(
        "--session-id",
        required=True,
        help="Opaque per-trajectory identity; only a SHA-256 prefix is retained",
    )
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    parser.add_argument("--codex-bin", default="/opt/homebrew/bin/codex")
    parser.add_argument(
        "--codex-home", type=Path, default=Path("/Users/tusharchopra/.codex")
    )
    parser.add_argument("--model", default="gpt-5.6-terra")
    parser.add_argument("--uv-bin", default="uv")
    parser.add_argument("--docker-bin", default="docker")
    parser.add_argument("--task-timeout", type=int, default=1_200)
    parser.add_argument("--idle-seconds", type=float, default=16.0)
    parser.add_argument("--seed", type=int, default=42)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    artifact_dir = args.artifact_dir.resolve()
    records: list[CommandRecord] = []
    try:
        fingerprint = session_fingerprint(args.session_id)
    except AdapterFailure:
        fingerprint = "invalid"
    result = _empty_result(args, fingerprint)
    try:
        execute(args, records, result)
        exit_code = 0
    except AdapterFailure as exc:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        result["status"] = exc.status
        result["blocker"] = str(exc)
        exit_code = 2
    except Exception as exc:  # noqa: BLE001 - every adapter bug must fail closed
        artifact_dir.mkdir(parents=True, exist_ok=True)
        result["status"] = "incomplete_adapter_error"
        result["blocker"] = f"{type(exc).__name__}: {exc}"
        exit_code = 2
    _write_json(artifact_dir / "commands.json", [asdict(record) for record in records])
    _write_json(artifact_dir / "adapter_result.json", result)
    print(json.dumps(result, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
