#!/usr/bin/env python3
"""Fail-closed adapter for Harbor v0.9.0's unchanged hello-world verifier."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SOURCE_URL = "https://github.com/laude-institute/harbor.git"
REVISION = "1b1dbc43729edff705071a797bb0f98a90cf62f5"
RELEASE = "v0.9.0"
TASK_SELECTOR = "examples/tasks/hello-world"
OFFICIAL_SCORER = "Harbor Terminal-Bench verifier"
AGENT_IMPORT_PATH = "cash_burst_harbor_agent:CashBurstCodexAgent"
HERE = Path(__file__).resolve().parent
AGENT_SOURCE = HERE / "harbor" / "cash_burst_agent.py"


class AdapterError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _dump(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 300,
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )
        return {
            "argv": argv,
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    except subprocess.TimeoutExpired as error:
        stdout = (
            error.stdout.decode(errors="replace")
            if isinstance(error.stdout, bytes)
            else error.stdout
        )
        stderr = (
            error.stderr.decode(errors="replace")
            if isinstance(error.stderr, bytes)
            else error.stderr
        )
        return {
            "argv": argv,
            "returncode": 124,
            "stdout": stdout or "",
            "stderr": stderr or "",
            "timeout": True,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }


def _require_success(result: dict[str, Any], code: str) -> None:
    if result["returncode"] != 0:
        raise AdapterError(
            code, f"{Path(result['argv'][0]).name} exited {result['returncode']}"
        )


def _write_command_artifacts(raw_dir: Path, name: str, result: dict[str, Any]) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / f"{name}.stdout.txt").write_text(result["stdout"])
    (raw_dir / f"{name}.stderr.txt").write_text(result["stderr"])
    _dump(
        raw_dir / f"{name}.command.json",
        {
            "argv": result["argv"],
            "returncode": result["returncode"],
            "elapsed_seconds": result["elapsed_seconds"],
            "timeout": result.get("timeout", False),
        },
    )


def validate_endpoint(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "http"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise AdapterError(
            "invalid_endpoint",
            "Cash Burst endpoint must be an unauthenticated loopback HTTP URL",
        )
    try:
        address = ipaddress.ip_address(parsed.hostname or "")
    except ValueError as error:
        raise AdapterError(
            "invalid_endpoint", "Cash Burst endpoint hostname must be a loopback IP"
        ) from error
    try:
        port = parsed.port
    except ValueError as error:
        raise AdapterError(
            "invalid_endpoint", "Cash Burst endpoint port is invalid"
        ) from error
    if not address.is_loopback or port is None or parsed.path.rstrip("/") != "/v1":
        raise AdapterError(
            "invalid_endpoint",
            "Cash Burst endpoint must be http://<loopback-ip>:<port>/v1",
        )
    return endpoint.rstrip("/")


def _health_url(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    address = ipaddress.ip_address(parsed.hostname or "")
    host = f"[{address}]" if address.version == 6 else str(address)
    return f"{parsed.scheme}://{host}:{parsed.port}/health"


def _endpoint_health(endpoint: str) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(_health_url(endpoint), timeout=5) as response:
            if response.status != 200:
                raise AdapterError(
                    "cash_burst_unavailable",
                    f"Cash Burst health returned HTTP {response.status}",
                )
            value = json.loads(response.read())
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
        raise AdapterError(
            "cash_burst_unavailable", "Cash Burst health check failed"
        ) from error
    if value.get("ready") is not True or value.get("persistence") is not True:
        raise AdapterError("cash_burst_unready", "Cash Burst is not persistence-ready")
    return {
        "ready": True,
        "persistence": True,
        "schema_version": value.get("schema_version"),
        "version": value.get("version"),
        "config_fingerprint": value.get("config_fingerprint"),
    }


def _tree_manifest(root: Path) -> dict[str, Any]:
    if not root.is_dir():
        raise AdapterError("missing_official_task", f"official task is missing: {root}")
    files = {
        path.relative_to(root).as_posix(): _sha256(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return {"files": files, "tree_sha256": hashlib.sha256(encoded).hexdigest()}


def build_harbor_command(
    *,
    harbor_binary: Path,
    source: Path,
    jobs_dir: Path,
    endpoint: str,
    session_label: str,
    codex_home: Path,
    codex_binary: Path,
    model: str,
    idle_seconds: float,
    max_steps: int,
) -> list[str]:
    endpoint = validate_endpoint(endpoint)
    if (
        not session_label
        or len(session_label) > 128
        or any(
            ch
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
            for ch in session_label
        )
    ):
        raise AdapterError(
            "invalid_session_label",
            "session label must contain only letters, digits, dot, underscore, or dash",
        )
    if not math.isfinite(idle_seconds) or idle_seconds < 0 or idle_seconds > 90:
        raise AdapterError(
            "invalid_idle_seconds", "idle_seconds must be finite and between 0 and 90"
        )
    if max_steps < 1 or max_steps > 12:
        raise AdapterError("invalid_max_steps", "max_steps must be between 1 and 12")
    return [
        str(harbor_binary),
        "run",
        "--path",
        str(source / TASK_SELECTOR),
        "--jobs-dir",
        str(jobs_dir),
        "--job-name",
        "cash-burst-harbor-hello-world",
        "--n-attempts",
        "1",
        "--n-concurrent",
        "1",
        "--max-retries",
        "0",
        "--agent-import-path",
        AGENT_IMPORT_PATH,
        "--model",
        model,
        "--agent-kwarg",
        f"endpoint={endpoint}",
        "--agent-kwarg",
        f"session_label={session_label}",
        "--agent-kwarg",
        f"codex_home={codex_home}",
        "--agent-kwarg",
        f"codex_binary={codex_binary}",
        "--agent-kwarg",
        f"idle_seconds={idle_seconds}",
        "--agent-kwarg",
        f"max_steps={max_steps}",
        "--artifact",
        "/app/hello.txt",
        "--quiet",
        "--yes",
    ]


def _reward_from_raw(verifier_dir: Path) -> tuple[float, Path]:
    candidates = [
        path
        for path in (verifier_dir / "reward.txt", verifier_dir / "reward.json")
        if path.is_file()
    ]
    if len(candidates) != 1:
        raise AdapterError(
            "malformed_official_output",
            "official verifier must preserve exactly one raw reward file",
        )
    path = candidates[0]
    try:
        if path.suffix == ".txt":
            reward = float(path.read_text().strip())
        else:
            value = json.loads(path.read_text())
            if not isinstance(value, dict) or set(value) != {"reward"}:
                raise ValueError("unexpected reward mapping")
            reward = float(value["reward"])
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        raise AdapterError(
            "malformed_official_output",
            "official raw reward is not a single numeric reward",
        ) from error
    if not math.isfinite(reward) or reward not in (0.0, 1.0):
        raise AdapterError(
            "malformed_official_output", "hello-world verifier reward must be binary"
        )
    return reward, path


def parse_official_result(job_dir: Path) -> dict[str, Any]:
    job_result_path = job_dir / "result.json"
    try:
        job_result = json.loads(job_result_path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise AdapterError(
            "missing_official_scorer", "Harbor job result is absent or malformed"
        ) from error
    stats = job_result.get("stats")
    if (
        not isinstance(stats, dict)
        or stats.get("n_completed_trials") != 1
        or stats.get("n_errored_trials") != 0
        or not job_result.get("finished_at")
    ):
        raise AdapterError(
            "incomplete_official_trial",
            "Harbor job did not finish exactly one non-errored trial",
        )
    trial_result_paths = sorted(job_dir.glob("*/result.json"))
    if len(trial_result_paths) != 1:
        raise AdapterError(
            "malformed_official_output",
            "Harbor job must preserve exactly one raw trial result",
        )
    trial_result_path = trial_result_paths[0]
    try:
        trial = json.loads(trial_result_path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise AdapterError(
            "malformed_official_output",
            "raw Harbor trial result is absent or malformed",
        ) from error
    trial_name = trial.get("trial_name")
    if (
        not isinstance(trial_name, str)
        or not trial_name
        or Path(trial_name).name != trial_name
    ):
        raise AdapterError(
            "malformed_official_output", "Harbor trial name is unsafe or missing"
        )
    if trial.get("exception_info") is not None or not trial.get("finished_at"):
        raise AdapterError(
            "incomplete_official_trial", "Harbor trial did not finish cleanly"
        )
    config = trial.get("config")
    agent_config = config.get("agent") if isinstance(config, dict) else None
    agent_info = trial.get("agent_info")
    if (
        not isinstance(agent_config, dict)
        or agent_config.get("import_path") != AGENT_IMPORT_PATH
        or not isinstance(agent_info, dict)
        or agent_info.get("name") != "cash-burst-codex-external"
    ):
        raise AdapterError(
            "malformed_official_output",
            "Harbor trial did not use the registered Cash Burst external agent",
        )
    agent_result = trial.get("agent_result")
    metadata = agent_result.get("metadata") if isinstance(agent_result, dict) else None
    thread_id = metadata.get("codex_thread_id") if isinstance(metadata, dict) else None
    if (
        not isinstance(thread_id, str)
        or not thread_id
        or metadata.get("all_model_calls_via_cash_burst") is not True
        or not isinstance(metadata.get("container_commands"), int)
        or metadata["container_commands"] < 1
    ):
        raise AdapterError(
            "malformed_official_output",
            "Harbor agent result lacks a single routed Codex-thread proof",
        )
    verifier_result = trial.get("verifier_result")
    rewards = (
        verifier_result.get("rewards") if isinstance(verifier_result, dict) else None
    )
    if not isinstance(rewards, dict) or set(rewards) != {"reward"}:
        raise AdapterError(
            "missing_official_scorer", "Harbor verifier did not emit its reward"
        )
    try:
        result_reward = float(rewards["reward"])
    except (TypeError, ValueError) as error:
        raise AdapterError(
            "malformed_official_output", "Harbor result reward is not numeric"
        ) from error
    trial_dir = job_dir / trial_name
    if trial_result_path != trial_dir / "result.json":
        raise AdapterError(
            "malformed_official_output",
            "raw Harbor trial directory disagrees with its result",
        )
    verifier_dir = trial_dir / "verifier"
    raw_reward, reward_path = _reward_from_raw(verifier_dir)
    if result_reward != raw_reward:
        raise AdapterError(
            "malformed_official_output",
            "Harbor result and raw verifier reward disagree",
        )
    # Harbor omits test-stderr.txt when the verifier writes no stderr.
    for required in ("test-stdout.txt", "ctrf.json"):
        if not (verifier_dir / required).is_file():
            raise AdapterError(
                "malformed_official_output",
                f"official verifier artifact is missing: {required}",
            )
    artifact = trial_dir / "artifacts" / "hello.txt"
    return {
        "official_success": raw_reward == 1.0,
        "reward": raw_reward,
        "job_result": str(job_result_path),
        "trial_result": str(trial_result_path),
        "verifier_dir": str(verifier_dir),
        "raw_reward": str(reward_path),
        "task_artifact": str(artifact) if artifact.is_file() else None,
        "trial_name": trial_name,
        "codex_thread_id": thread_id,
        "cash_burst_session_label": metadata.get("cash_burst_session_label"),
        "container_commands": metadata["container_commands"],
    }


def _preflight_binary(name: str, explicit: Path | None = None) -> Path:
    resolved = str(explicit) if explicit else shutil.which(name)
    if not resolved or not Path(resolved).is_file():
        raise AdapterError(
            "missing_dependency", f"required executable is unavailable: {name}"
        )
    return Path(resolved).resolve()


def _compose_plugin() -> Path:
    candidates = (
        Path.home() / ".docker" / "cli-plugins" / "docker-compose",
        Path("/Applications/Docker.app/Contents/Resources/cli-plugins/docker-compose"),
        Path("/usr/local/lib/docker/cli-plugins/docker-compose"),
        Path("/usr/local/libexec/docker/cli-plugins/docker-compose"),
        Path("/opt/homebrew/lib/docker/cli-plugins/docker-compose"),
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    raise AdapterError(
        "missing_dependency", "required Docker Compose CLI plugin is unavailable"
    )


def run_harbor(
    *,
    endpoint: str,
    session_label: str,
    output_dir: Path | str,
    codex_home: Path | str,
    idle_seconds: float = 16.0,
    max_steps: int = 4,
    model: str = "gpt-5.6-terra",
    timeout_seconds: float = 1800,
    codex_binary: Path | str | None = None,
) -> dict[str, Any]:
    """Run one pinned official trajectory and return its unchanged verifier score."""

    output = Path(output_dir).resolve()
    if output.exists() and any(output.iterdir()):
        raise AdapterError(
            "output_exists",
            f"refusing to overwrite non-empty output directory: {output}",
        )
    output.mkdir(parents=True, exist_ok=True)
    raw_dir = output / "raw"
    provenance: dict[str, Any] = {
        "schema_version": 1,
        "suite": "terminal_bench_harbor",
        "release": RELEASE,
        "source_url": SOURCE_URL,
        "requested_revision": REVISION,
        "task_selector": TASK_SELECTOR,
        "official_scorer": OFFICIAL_SCORER,
        "session_label": session_label,
        "started_at_unix": time.time(),
        "agent_source_sha256": _sha256(AGENT_SOURCE),
    }
    record: dict[str, Any] = {
        "schema_version": 1,
        "suite": "terminal_bench_harbor",
        "task_selector": TASK_SELECTOR,
        "official_scorer": OFFICIAL_SCORER,
        "status": "incomplete_infrastructure",
        "official_success": None,
        "reward": None,
    }
    try:
        endpoint = validate_endpoint(endpoint)
        codex_home_path = Path(codex_home).resolve()
        if (
            not codex_home_path.is_dir()
            or not (codex_home_path / "auth.json").is_file()
        ):
            raise AdapterError(
                "missing_auth",
                "Codex authentication metadata is unavailable on the host",
            )
        git = _preflight_binary("git")
        uv = _preflight_binary("uv")
        docker = _preflight_binary("docker")
        compose = _compose_plugin()
        codex = _preflight_binary(
            "codex", Path(codex_binary).expanduser() if codex_binary else None
        )
        health = _endpoint_health(endpoint)
        provenance["cash_burst_health"] = health

        with tempfile.TemporaryDirectory(prefix="cash-burst-harbor-") as temporary:
            temp = Path(temporary)
            source = temp / "source"
            env = os.environ.copy()
            env.update(
                {
                    "HOME": str(temp / "home"),
                    "CODEX_HOME": str(codex_home_path),
                    "UV_CACHE_DIR": str(temp / "uv-cache"),
                    "UV_PROJECT_ENVIRONMENT": str(temp / "venv"),
                    "UV_NO_PROGRESS": "1",
                    "XDG_CACHE_HOME": str(temp / "cache"),
                }
            )
            for directory in ("home", "cache"):
                (temp / directory).mkdir()
            docker_plugins = temp / "home" / ".docker" / "cli-plugins"
            docker_plugins.mkdir(parents=True)
            (docker_plugins / "docker-compose").symlink_to(compose)
            provenance["docker_compose_plugin"] = str(compose)

            docker_info = _run(
                [str(docker), "info", "--format", "{{json .ServerVersion}}"],
                env=env,
                timeout=20,
            )
            _write_command_artifacts(raw_dir, "docker-info", docker_info)
            _require_success(docker_info, "docker_unavailable")
            compose_info = _run(
                [str(docker), "compose", "version", "--short"],
                env=env,
                timeout=20,
            )
            _write_command_artifacts(raw_dir, "docker-compose-version", compose_info)
            _require_success(compose_info, "docker_compose_unavailable")
            login = _run([str(codex), "login", "status"], env=env, timeout=20)
            _write_command_artifacts(
                raw_dir, "codex-login-status", {**login, "stdout": "", "stderr": ""}
            )
            _require_success(login, "missing_auth")

            clone = _run([str(git), "init", str(source)], env=env, timeout=30)
            _write_command_artifacts(raw_dir, "git-init", clone)
            _require_success(clone, "upstream_clone_failed")
            remote = _run(
                [str(git), "-C", str(source), "remote", "add", "origin", SOURCE_URL],
                env=env,
                timeout=10,
            )
            _write_command_artifacts(raw_dir, "git-remote", remote)
            _require_success(remote, "upstream_clone_failed")
            fetch = _run(
                [str(git), "-C", str(source), "fetch", "--depth=1", "origin", REVISION],
                env=env,
                timeout=180,
            )
            _write_command_artifacts(raw_dir, "git-fetch", fetch)
            _require_success(fetch, "upstream_clone_failed")
            checkout = _run(
                [str(git), "-C", str(source), "checkout", "--detach", "FETCH_HEAD"],
                env=env,
                timeout=30,
            )
            _write_command_artifacts(raw_dir, "git-checkout", checkout)
            _require_success(checkout, "upstream_clone_failed")
            resolved = _run(
                [str(git), "-C", str(source), "rev-parse", "HEAD"], env=env, timeout=10
            )
            _require_success(resolved, "upstream_revision_mismatch")
            resolved_revision = resolved["stdout"].strip()
            if resolved_revision != REVISION:
                raise AdapterError(
                    "upstream_revision_mismatch",
                    "resolved Harbor revision differs from preregistration",
                )
            provenance["resolved_revision"] = resolved_revision
            provenance["official_task_manifest"] = _tree_manifest(
                source / TASK_SELECTOR
            )
            provenance["harbor_lock_sha256"] = _sha256(source / "uv.lock")

            sync = _run(
                [str(uv), "sync", "--frozen", "--no-dev"],
                cwd=source,
                env=env,
                timeout=900,
            )
            _write_command_artifacts(raw_dir, "uv-sync", sync)
            _require_success(sync, "upstream_install_failed")
            harbor = temp / "venv" / "bin" / "harbor"
            if not harbor.is_file():
                raise AdapterError(
                    "upstream_install_failed",
                    "pinned Harbor executable was not installed",
                )

            plugin = temp / "agent-plugin"
            plugin.mkdir()
            shutil.copy2(AGENT_SOURCE, plugin / "cash_burst_harbor_agent.py")
            env["PYTHONPATH"] = str(plugin)
            jobs_dir = output / "upstream-jobs"
            command = build_harbor_command(
                harbor_binary=harbor,
                source=source,
                jobs_dir=jobs_dir,
                endpoint=endpoint,
                session_label=session_label,
                codex_home=codex_home_path,
                codex_binary=codex,
                model=model,
                idle_seconds=idle_seconds,
                max_steps=max_steps,
            )
            provenance["harbor_argv"] = command
            provenance["provider_route"] = {
                "endpoint": endpoint,
                "host_external_agent": True,
                "task_container_received_auth": False,
                "all_model_calls_use_cash_burst_provider": True,
            }
            harbor_run = _run(command, cwd=source, env=env, timeout=timeout_seconds)
            _write_command_artifacts(raw_dir, "harbor-run", harbor_run)
            _require_success(harbor_run, "harbor_run_failed")

            tracked = _run(
                [
                    str(git),
                    "-C",
                    str(source),
                    "status",
                    "--porcelain",
                    "--untracked-files=no",
                ],
                env=env,
                timeout=10,
            )
            _require_success(tracked, "upstream_provenance_failed")
            if tracked["stdout"].strip():
                raise AdapterError(
                    "upstream_source_modified",
                    "Harbor changed tracked upstream source during evaluation",
                )
            provenance["source_tracked_clean_after"] = True
            parsed = parse_official_result(jobs_dir / "cash-burst-harbor-hello-world")
            record.update(parsed)
            record["status"] = "completed_official"
            record["source_revision"] = REVISION
            record["provider_route"] = provenance["provider_route"]
    except AdapterError as error:
        record["blocker"] = {"code": error.code, "message": str(error)}
    except Exception as error:
        record["blocker"] = {
            "code": "unexpected_adapter_failure",
            "message": f"{type(error).__name__}: {error}",
        }
    finally:
        provenance["finished_at_unix"] = time.time()
        provenance["status"] = record["status"]
        provenance["official_success"] = record["official_success"]
        _dump(output / "provenance.json", provenance)
        _dump(output / "official-result.json", record)
    return record


__all__ = [
    "AdapterError",
    "OFFICIAL_SCORER",
    "RELEASE",
    "REVISION",
    "SOURCE_URL",
    "TASK_SELECTOR",
    "build_harbor_command",
    "parse_official_result",
    "run_harbor",
    "validate_endpoint",
]
