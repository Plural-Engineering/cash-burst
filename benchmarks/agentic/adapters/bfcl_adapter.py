"""Pinned official BFCL V4 multi-turn adapter for Cash Burst campaigns."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from .bfcl.protocol import (
    BFCL_RELEASE,
    BFCL_WHEEL,
    BFCL_WHEEL_SHA256,
    BFCL_WHEEL_URL,
    LEGACY_TASK_SELECTOR,
    OFFICIAL_SCORER,
    SOURCE_FILES,
    SOURCE_REVISION,
    SOURCE_SUBDIR,
    SOURCE_URL,
    TASK_SELECTOR,
    TASK_SPECS,
    ProtocolError,
    scrub,
    sha256_file,
    source_files_for_task,
    validate_endpoint,
    validate_idle_seconds,
    verify_official_payloads,
)

HERE = Path(__file__).resolve().parent
DRIVER = HERE / "bfcl" / "driver.py"
MARKER_NAME = "cash-burst-bfcl-runtime.json"
PYTHON_VERSION = "3.11.13"
LEGACY_DEFAULT_DOC = "bfcl_eval/data/multi_turn_func_doc/gorilla_file_system.json"


class AdapterError(RuntimeError):
    """The pinned runtime or official adapter could not produce a valid score."""


def _dump(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _require_executable(name_or_path: str | Path) -> str:
    candidate = Path(name_or_path)
    resolved = (
        str(candidate.resolve())
        if candidate.is_file()
        else shutil.which(str(name_or_path))
    )
    if not resolved:
        raise AdapterError(f"required executable is unavailable: {name_or_path}")
    return resolved


def _checked(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 300,
) -> dict[str, Any]:
    started = time.monotonic()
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
    record = {
        "argv": argv,
        "returncode": completed.returncode,
        "stdout": scrub(completed.stdout),
        "stderr": scrub(completed.stderr),
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }
    if completed.returncode:
        raise AdapterError(
            f"{Path(argv[0]).name} failed ({completed.returncode}): {record['stderr']}"
        )
    return record


def _git(repo: Path, *args: str) -> str:
    git = _require_executable("git")
    return _checked([git, "-C", str(repo), *args], timeout=60)["stdout"].strip()


def clone_commands(repo: Path) -> list[list[str]]:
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
            SOURCE_REVISION,
        ],
        ["git", "-C", str(repo), "checkout", "--detach", "FETCH_HEAD"],
    ]


def _download_verified_wheel(destination: Path) -> dict[str, Any]:
    partial = destination.with_suffix(destination.suffix + ".part")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(BFCL_WHEEL_URL, timeout=60) as response:
            if response.status != 200:
                raise AdapterError(
                    f"official BFCL wheel returned HTTP {response.status}"
                )
            digest = hashlib.sha256()
            size = 0
            with partial.open("wb") as handle:
                while chunk := response.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                    handle.write(chunk)
        observed = digest.hexdigest()
        if observed != BFCL_WHEEL_SHA256:
            raise AdapterError(
                f"official BFCL wheel hash mismatch: observed {observed}"
            )
        partial.replace(destination)
        return {
            "url": BFCL_WHEEL_URL,
            "sha256": observed,
            "bytes": size,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    finally:
        if partial.exists():
            partial.unlink()


def _installed_provenance(
    python: Path, task_selector: str = LEGACY_TASK_SELECTOR
) -> dict[str, Any]:
    script = (
        "import bfcl_eval,importlib.metadata as m,json,pathlib,platform;"
        "print(json.dumps({'package_root':str(pathlib.Path(bfcl_eval.__path__[0])),"
        "'version':m.version('bfcl-eval'),'python':platform.python_version()},"
        "sort_keys=True))"
    )
    value = json.loads(_checked([str(python), "-c", script], timeout=60)["stdout"])
    if value.get("version") != BFCL_RELEASE:
        raise AdapterError("installed BFCL package version does not match release pin")
    if value.get("python") != PYTHON_VERSION:
        raise AdapterError("isolated Python version does not match runtime pin")
    package_root = Path(value["package_root"])
    distribution_root = package_root.parent
    verify_official_payloads(distribution_root, task_selector)
    value["distribution_root"] = str(distribution_root)
    value["file_hashes"] = {
        name: sha256_file(distribution_root / relative)
        for name, (relative, _expected) in source_files_for_task(task_selector).items()
    }
    # Retain the v1 marker shape for old runtimes while recording exact docs
    # for the selected task in new provenance.
    if task_selector == LEGACY_TASK_SELECTOR:
        value["file_hashes"]["function_docs"] = sha256_file(
            distribution_root / LEGACY_DEFAULT_DOC
        )
    else:
        value["task_selector"] = task_selector
    return value


def prepare_runtime(runtime_dir: str | Path) -> dict[str, Any]:
    """Provision or verify the exact BFCL 2026.3.23 scorer and source release."""
    root = Path(runtime_dir).resolve()
    marker = root / MARKER_NAME
    if marker.is_file():
        value = json.loads(marker.read_text())
        _verify_runtime(root, value)
        return value
    if root.exists() and any(root.iterdir()):
        raise AdapterError(f"refusing non-empty unverified runtime directory: {root}")
    root.mkdir(parents=True, exist_ok=True)
    commands: list[dict[str, Any]] = []
    try:
        git = _require_executable("git")
        uv = _require_executable("uv")
        source = root / "gorilla"
        for argv in clone_commands(source):
            argv[0] = git
            commands.append(_checked(argv, timeout=180))
        if _git(source, "rev-parse", "HEAD") != SOURCE_REVISION:
            raise AdapterError("checked-out Gorilla revision does not match source pin")
        if _git(source, "status", "--porcelain"):
            raise AdapterError("new Gorilla checkout is unexpectedly dirty")
        source_package = source / SOURCE_SUBDIR
        verify_official_payloads(source_package)

        wheel = root / BFCL_WHEEL
        wheel_record = _download_verified_wheel(wheel)
        commands.append({"download": wheel_record})
        commands.append(
            _checked(
                [
                    uv,
                    "venv",
                    "--python",
                    PYTHON_VERSION,
                    "--python-preference",
                    "only-managed",
                    str(root / "venv"),
                ],
                timeout=300,
            )
        )
        python = root / "venv" / "bin" / "python"
        commands.append(
            _checked(
                [
                    uv,
                    "pip",
                    "install",
                    "--no-deps",
                    "--python",
                    str(python),
                    str(wheel),
                ],
                timeout=300,
            )
        )
        installed = _installed_provenance(python)
        value = {
            "schema_version": 1,
            "source_url": SOURCE_URL,
            "source_revision": SOURCE_REVISION,
            "source_subdir": SOURCE_SUBDIR,
            "bfcl_release": BFCL_RELEASE,
            "wheel_sha256": BFCL_WHEEL_SHA256,
            "supported_task_selectors": sorted(TASK_SPECS),
            "official_scorer": OFFICIAL_SCORER,
            "python": str(python),
            "installed": installed,
            "source_file_hashes": {
                name: sha256_file(source_package / relative)
                for name, (relative, _expected) in SOURCE_FILES.items()
            },
            "commands": commands,
            "created_at_unix": time.time(),
        }
        _verify_runtime(root, value)
        _dump(marker, value)
        return value
    except Exception as exc:
        _dump(
            root / "provision-failure.json",
            {
                "status": "incomplete_infrastructure",
                "blocker": scrub(f"{type(exc).__name__}: {exc}"),
                "commands": commands,
            },
        )
        raise


def _verify_runtime(root: Path, value: dict[str, Any]) -> None:
    if value.get("schema_version") != 1:
        raise AdapterError("BFCL runtime marker schema mismatch")
    expected = {
        "source_url": SOURCE_URL,
        "source_revision": SOURCE_REVISION,
        "source_subdir": SOURCE_SUBDIR,
        "bfcl_release": BFCL_RELEASE,
        "wheel_sha256": BFCL_WHEEL_SHA256,
        "official_scorer": OFFICIAL_SCORER,
    }
    for key, expected_value in expected.items():
        if value.get(key) != expected_value:
            raise AdapterError(f"BFCL runtime marker mismatch for {key}")
    source = root / "gorilla"
    if _git(source, "rev-parse", "HEAD") != SOURCE_REVISION:
        raise AdapterError("BFCL runtime source revision drifted")
    if _git(source, "remote", "get-url", "origin") != SOURCE_URL:
        raise AdapterError("BFCL runtime source remote drifted")
    if _git(source, "status", "--porcelain"):
        raise AdapterError("BFCL runtime source checkout is dirty")
    source_package = source / SOURCE_SUBDIR
    verify_official_payloads(source_package)
    wheel = root / BFCL_WHEEL
    if not wheel.is_file() or sha256_file(wheel) != BFCL_WHEEL_SHA256:
        raise AdapterError("BFCL runtime wheel is missing or changed")
    python = Path(value.get("python", ""))
    if python != root / "venv" / "bin" / "python" or not python.is_file():
        raise AdapterError("BFCL runtime Python is missing or outside the runtime")
    installed = _installed_provenance(python)
    if installed != value.get("installed"):
        raise AdapterError("installed BFCL runtime provenance drifted")


def _invoke_driver(
    command: list[str],
    *,
    env: dict[str, str],
    timeout: float,
) -> dict[str, Any]:
    started = time.monotonic()
    proc = subprocess.Popen(
        command,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
    return {
        "argv": command,
        "returncode": 124 if timed_out else proc.returncode,
        "stdout": scrub(stdout),
        "stderr": scrub(stderr),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "timed_out": timed_out,
    }


def _invoke(
    *,
    mode: str,
    runtime_dir: str | Path,
    artifact_dir: str | Path,
    config: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    root = Path(runtime_dir).resolve()
    artifacts = Path(artifact_dir).resolve()
    if artifacts.exists() and any(artifacts.iterdir()):
        raise AdapterError(f"refusing non-empty artifact directory: {artifacts}")
    artifacts.mkdir(parents=True, exist_ok=True)
    try:
        marker = prepare_runtime(root)
        if mode in {"run", "long_run"}:
            config["endpoint"] = validate_endpoint(config["endpoint"])
            config["idle_seconds"] = validate_idle_seconds(config["idle_seconds"])
        request = artifacts / "request.json"
        _dump(request, config)
        command = [
            marker["python"],
            str(DRIVER),
            mode,
            "--request",
            str(request),
            "--artifacts",
            str(artifacts),
            "--source",
            str(root / "gorilla" / SOURCE_SUBDIR),
        ]
        driver_env = os.environ.copy()
        if mode in {"run", "long_run"}:
            codex_home = Path(config["codex_home"]).resolve()
            if not codex_home.is_dir():
                raise AdapterError("host Codex authentication home is unavailable")
            codex = _require_executable(config["codex_bin"])
            config["codex_bin"] = codex
            _dump(request, config)
            driver_env["CODEX_HOME"] = str(codex_home)
            auth = _checked([codex, "login", "status"], env=driver_env, timeout=30)
            if auth["returncode"] != 0:
                raise AdapterError("host Codex authentication is unavailable")
        execution = _invoke_driver(command, env=driver_env, timeout=timeout)
        _dump(artifacts / "driver-execution.json", execution)
        result_path = artifacts / "adapter_result.json"
        if execution["returncode"] != 0:
            if result_path.is_file():
                result = json.loads(result_path.read_text())
                if (
                    result.get("official_success") is None
                    and result.get("official_reward") is None
                ):
                    return result
            raise AdapterError(
                f"BFCL driver failed with return code {execution['returncode']}"
            )
        if not result_path.is_file():
            raise AdapterError("BFCL driver did not emit adapter_result.json")
        result = json.loads(result_path.read_text())
        if not isinstance(result.get("official_success"), bool):
            raise AdapterError("BFCL driver did not emit an official boolean score")
        return result
    except (AdapterError, ProtocolError) as exc:
        failure = {
            "status": "incomplete_infrastructure",
            "official_success": None,
            "official_reward": None,
            "blocker": scrub(f"{type(exc).__name__}: {exc}"),
            "score_source": None,
            "task_selector": TASK_SELECTOR,
        }
        _dump(artifacts / "adapter_result.json", failure)
        return failure


def run_official(
    *,
    runtime_dir: str | Path,
    artifact_dir: str | Path,
    endpoint: str,
    codex_home: str | Path,
    codex_bin: str | Path = "/opt/homebrew/bin/codex",
    model: str = "gpt-5.6-terra",
    seed: int = 42,
    idle_seconds: float = 18.0,
    max_steps_per_turn: int = 6,
    checkpoint_settle_seconds: float = 0.0,
    task_selector: str = TASK_SELECTOR,
) -> dict[str, Any]:
    """Run one registered official BFCL V4 task through Cash Burst."""
    return _invoke(
        mode="run",
        runtime_dir=runtime_dir,
        artifact_dir=artifact_dir,
        config={
            "endpoint": endpoint,
            "codex_home": str(Path(codex_home).resolve()),
            "codex_bin": str(codex_bin),
            "model": model,
            "seed": seed,
            "idle_seconds": idle_seconds,
            "max_steps_per_turn": max_steps_per_turn,
            "checkpoint_settle_seconds": checkpoint_settle_seconds,
            "task_selector": task_selector,
        },
        timeout=1800,
    )


def run_long_horizon_official(
    *,
    runtime_dir: str | Path,
    artifact_dir: str | Path,
    endpoint: str,
    codex_home: str | Path,
    codex_bin: str | Path = "/opt/homebrew/bin/codex",
    model: str = "gpt-5.6-terra",
    seed: int = 42,
    idle_seconds: float = 18.0,
    max_steps_per_turn: int = 6,
    checkpoint_settle_seconds: float = 0.0,
    boundary_wait_seconds: list[float] | None = None,
    task_selectors: list[str] | None = None,
    timeout_seconds: float = 3600,
) -> dict[str, Any]:
    """Run tasks 109, 110, and 131 in one persistent official BFCL session."""
    selectors = task_selectors or [
        "multi_turn_long_context/multi_turn_long_context_109",
        "multi_turn_long_context/multi_turn_long_context_110",
        "multi_turn_base/multi_turn_base_131",
    ]
    return _invoke(
        mode="long_run",
        runtime_dir=runtime_dir,
        artifact_dir=artifact_dir,
        config={
            "endpoint": str(Path(endpoint).resolve()) if endpoint.startswith("/") else endpoint,
            "codex_home": str(Path(codex_home).resolve()),
            "codex_bin": str(codex_bin),
            "model": model,
            "seed": seed,
            "idle_seconds": idle_seconds,
            "max_steps_per_turn": max_steps_per_turn,
            "checkpoint_settle_seconds": checkpoint_settle_seconds,
            "boundary_wait_seconds": boundary_wait_seconds,
            "task_selectors": selectors,
        },
        timeout=timeout_seconds,
    )


def smoke_official(
    *,
    runtime_dir: str | Path,
    artifact_dir: str | Path,
    seed: int = 42,
    task_selector: str = TASK_SELECTOR,
) -> dict[str, Any]:
    """Reach the exact pinned dataset and unchanged official scorer without a model."""
    return _invoke(
        mode="smoke",
        runtime_dir=runtime_dir,
        artifact_dir=artifact_dir,
        config={"seed": seed, "task_selector": task_selector},
        timeout=300,
    )


def _main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("prepare", "smoke", "run", "long_run"))
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--artifacts")
    parser.add_argument("--endpoint")
    parser.add_argument("--codex-home")
    parser.add_argument("--codex-bin", default="/opt/homebrew/bin/codex")
    parser.add_argument("--model", default="gpt-5.6-terra")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--idle-seconds", type=float, default=18.0)
    parser.add_argument("--max-steps-per-turn", type=int, default=6)
    args = parser.parse_args(argv)
    if args.mode == "prepare":
        print(json.dumps(prepare_runtime(args.runtime), sort_keys=True))
        return 0
    if not args.artifacts:
        parser.error("--artifacts is required for smoke and run")
    if args.mode == "smoke":
        result = smoke_official(
            runtime_dir=args.runtime,
            artifact_dir=args.artifacts,
            seed=args.seed,
        )
    else:
        if not args.endpoint or not args.codex_home:
            parser.error("--endpoint and --codex-home are required for run")
        result = (
            run_long_horizon_official(
                runtime_dir=args.runtime,
                artifact_dir=args.artifacts,
                endpoint=args.endpoint,
                codex_home=args.codex_home,
                codex_bin=args.codex_bin,
                model=args.model,
                seed=args.seed,
                idle_seconds=args.idle_seconds,
                max_steps_per_turn=args.max_steps_per_turn,
            )
            if args.mode == "long_run"
            else run_official(
                runtime_dir=args.runtime,
                artifact_dir=args.artifacts,
                endpoint=args.endpoint,
                codex_home=args.codex_home,
                codex_bin=args.codex_bin,
                model=args.model,
                seed=args.seed,
                idle_seconds=args.idle_seconds,
                max_steps_per_turn=args.max_steps_per_turn,
            )
        )
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("official_success") is not None else 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
