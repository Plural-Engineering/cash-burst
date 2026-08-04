"""Provision and invoke the exact pinned BrowserGym adapter runtime."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .protocol import (
    BROWSERGYM_COMMIT,
    LONG_HORIZON_TASKS,
    MINIWOB_COMMIT,
    PLAYWRIGHT_VERSION,
    TASK_NAME,
    verify_provenance,
    verify_long_horizon_provenance,
)

BROWSERGYM_URL = "https://github.com/ServiceNow/BrowserGym.git"
MINIWOB_URL = "https://github.com/Farama-Foundation/miniwob-plusplus.git"
MARKER_NAME = "cash-burst-browsergym-runtime.json"


class AdapterError(RuntimeError):
    """Pinned upstream runtime or adapter execution failed."""


def prepare_runtime(runtime_dir: str | Path) -> dict[str, Any]:
    """Create or verify an isolated runtime at the two exact upstream commits."""
    root = Path(runtime_dir).resolve()
    marker = root / MARKER_NAME
    if marker.exists():
        value = json.loads(marker.read_text())
        _verify_runtime(root, value)
        return value
    if root.exists() and any(root.iterdir()):
        raise AdapterError(f"refusing non-empty unverified runtime directory: {root}")
    root.mkdir(parents=True, exist_ok=True)

    uv = _require_executable("uv")
    git = _require_executable("git")
    commands: list[dict[str, Any]] = []
    try:
        commands.append(
            _checked(
                [
                    git,
                    "clone",
                    "--filter=blob:none",
                    BROWSERGYM_URL,
                    str(root / "BrowserGym"),
                ],
                timeout=900,
            )
        )
        commands.append(
            _checked(
                [
                    git,
                    "-C",
                    str(root / "BrowserGym"),
                    "checkout",
                    "--detach",
                    BROWSERGYM_COMMIT,
                ]
            )
        )
        commands.append(
            _checked(
                [
                    git,
                    "clone",
                    "--filter=blob:none",
                    MINIWOB_URL,
                    str(root / "miniwob-plusplus"),
                ],
                timeout=900,
            )
        )
        commands.append(
            _checked(
                [
                    git,
                    "-C",
                    str(root / "miniwob-plusplus"),
                    "checkout",
                    "--detach",
                    MINIWOB_COMMIT,
                ]
            )
        )
        runtime_env = os.environ.copy()
        runtime_env["UV_CACHE_DIR"] = str(root / "uv-cache")
        runtime_env["PLAYWRIGHT_BROWSERS_PATH"] = str(root / "playwright-browsers")
        commands.append(
            _checked(
                [
                    uv,
                    "venv",
                    "--python",
                    "3.11.13",
                    "--python-preference",
                    "only-managed",
                    str(root / "venv"),
                ],
                env=runtime_env,
            )
        )
        python = root / "venv" / "bin" / "python"
        commands.append(
            _checked(
                [
                    uv,
                    "pip",
                    "install",
                    "--python",
                    str(python),
                    f"playwright=={PLAYWRIGHT_VERSION}",
                    str(root / "BrowserGym" / "browsergym" / "core"),
                    str(root / "BrowserGym" / "browsergym" / "miniwob"),
                ],
                env=runtime_env,
                timeout=600,
            )
        )
        commands.append(
            _checked(
                [str(python), "-m", "playwright", "install", "chromium"],
                env=runtime_env,
                timeout=600,
            )
        )
        freeze = _checked(
            [uv, "pip", "freeze", "--python", str(python)], env=runtime_env
        )
        commands.append(freeze)
        versions = _checked(
            [
                str(python),
                "-c",
                (
                    "import importlib.metadata as m,json;"
                    "print(json.dumps({n:m.version(n) for n in "
                    "['browsergym-core','browsergym-miniwob','playwright']},sort_keys=True))"
                ),
            ],
            env=runtime_env,
        )
        commands.append(versions)
        value = {
            "schema_version": 1,
            "browsergym_commit": _git(root / "BrowserGym", "rev-parse", "HEAD"),
            "miniwob_commit": _git(root / "miniwob-plusplus", "rev-parse", "HEAD"),
            "playwright_version": PLAYWRIGHT_VERSION,
            "python": str(python),
            "package_freeze": [line for line in freeze["stdout"].splitlines() if line],
            "package_versions": json.loads(versions["stdout"]),
            "created_at_unix": time.time(),
            "commands": commands,
        }
        _verify_runtime(root, value)
        marker.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
        return value
    except Exception as exc:
        failure = {
            "schema_version": 1,
            "status": "incomplete_infrastructure",
            "blocker": str(exc),
            "commands": commands,
        }
        (root / "provision-failure.json").write_text(
            json.dumps(failure, indent=2, sort_keys=True) + "\n"
        )
        raise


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
    checkpoint_settle_seconds: float = 0,
    max_steps: int = 5,
    resume_session_id: str | None = None,
) -> dict[str, Any]:
    """Run plan-then-act against the unchanged official environment and reward."""
    return _invoke(
        mode="run",
        runtime_dir=runtime_dir,
        artifact_dir=artifact_dir,
        config={
            "endpoint": endpoint,
            "codex_home": str(Path(codex_home).resolve()),
            "codex_bin": str(Path(codex_bin).resolve()),
            "model": model,
            "task": TASK_NAME,
            "seed": seed,
            "idle_seconds": idle_seconds,
            "checkpoint_settle_seconds": checkpoint_settle_seconds,
            "max_steps": max_steps,
            "resume_session_id": resume_session_id,
        },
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
    checkpoint_settle_seconds: float = 0,
    tasks: list[str] | None = None,
) -> dict[str, Any]:
    """Run the preregistered 17-action BrowserGym persistent-session lane."""

    return _invoke(
        mode="long",
        runtime_dir=runtime_dir,
        artifact_dir=artifact_dir,
        config={
            "endpoint": endpoint,
            "codex_home": str(Path(codex_home).resolve()),
            "codex_bin": str(Path(codex_bin).resolve()),
            "model": model,
            "tasks": list(LONG_HORIZON_TASKS if tasks is None else tasks),
            "seed": seed,
            "idle_seconds": idle_seconds,
            "checkpoint_settle_seconds": checkpoint_settle_seconds,
        },
    )


def smoke_official(
    *,
    runtime_dir: str | Path,
    artifact_dir: str | Path,
    seed: int = 42,
) -> dict[str, Any]:
    """Reach the pinned environment's reset, step, and unchanged reward path."""
    return _invoke(
        mode="smoke",
        runtime_dir=runtime_dir,
        artifact_dir=artifact_dir,
        config={"task": TASK_NAME, "seed": seed},
    )


def _invoke(
    *,
    mode: str,
    runtime_dir: str | Path,
    artifact_dir: str | Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    root = Path(runtime_dir).resolve()
    artifacts = Path(artifact_dir).resolve()
    if artifacts.exists() and any(artifacts.iterdir()):
        raise AdapterError(f"refusing non-empty artifact directory: {artifacts}")
    artifacts.mkdir(parents=True, exist_ok=True)
    try:
        prepare_runtime(root)
        request = artifacts / "request.json"
        request.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n")
        env = os.environ.copy()
        env["MINIWOB_URL"] = (
            root / "miniwob-plusplus" / "miniwob" / "html" / "miniwob"
        ).as_uri() + "/"
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(root / "playwright-browsers")
        command = [
            str(root / "venv" / "bin" / "python"),
            str(Path(__file__).with_name("driver.py")),
            mode,
            "--request",
            str(request),
            "--artifacts",
            str(artifacts),
            "--browsergym-source",
            str(root / "BrowserGym"),
            "--miniwob-source",
            str(root / "miniwob-plusplus"),
        ]
        completed = subprocess.run(
            command,
            env=env,
            text=True,
            capture_output=True,
            timeout=1800,
            check=False,
        )
        execution = {
            "argv": command,
            "returncode": completed.returncode,
            "stdout": _scrub(completed.stdout)[-16000:],
            "stderr": _scrub(completed.stderr)[-16000:],
        }
        (artifacts / "driver-execution.json").write_text(
            json.dumps(execution, indent=2, sort_keys=True) + "\n"
        )
        result_path = artifacts / "result.json"
        if completed.returncode != 0 and result_path.exists():
            failed_result = json.loads(result_path.read_text())
            if (
                failed_result.get("official_reward") is None
                and failed_result.get("official_success") is None
            ):
                return failed_result
        if completed.returncode != 0 or not result_path.exists():
            raise AdapterError(
                f"official BrowserGym driver failed with return code {completed.returncode}"
            )
        result = json.loads(result_path.read_text())
        if (
            result.get("official_success") is None
            or result.get("official_reward") is None
        ):
            raise AdapterError("driver did not emit an official environment reward")
        provenance = json.loads((artifacts / "provenance.json").read_text())
        if mode == "long":
            verify_long_horizon_provenance(provenance)
        else:
            verify_provenance(provenance)
        if mode == "long":
            (artifacts / "adapter_result.json").write_text(
                json.dumps(result, indent=2, sort_keys=True) + "\n"
            )
        return result
    except Exception as exc:  # noqa: BLE001 - fail closed at the adapter boundary
        failure = {
            "status": "incomplete_infrastructure",
            "official_reward": None,
            "official_success": None,
            "blocker": str(exc),
            "score_source": None,
        }
        (artifacts / "result.json").write_text(
            json.dumps(failure, indent=2, sort_keys=True) + "\n"
        )
        if mode == "long":
            (artifacts / "adapter_result.json").write_text(
                json.dumps(failure, indent=2, sort_keys=True) + "\n"
            )
        return failure


def _verify_runtime(root: Path, value: dict[str, Any]) -> None:
    if value.get("schema_version") != 1:
        raise AdapterError("runtime marker schema mismatch")
    if value.get("browsergym_commit") != BROWSERGYM_COMMIT:
        raise AdapterError("BrowserGym marker commit mismatch")
    if value.get("miniwob_commit") != MINIWOB_COMMIT:
        raise AdapterError("MiniWoB marker commit mismatch")
    if value.get("playwright_version") != PLAYWRIGHT_VERSION:
        raise AdapterError("Playwright marker version mismatch")
    if _git(root / "BrowserGym", "rev-parse", "HEAD") != BROWSERGYM_COMMIT:
        raise AdapterError("BrowserGym checkout is not the registered revision")
    if _git(root / "miniwob-plusplus", "rev-parse", "HEAD") != MINIWOB_COMMIT:
        raise AdapterError("MiniWoB checkout is not the upstream-documented revision")
    if _git(root / "BrowserGym", "status", "--porcelain"):
        raise AdapterError("BrowserGym checkout is dirty")
    if _git(root / "miniwob-plusplus", "status", "--porcelain"):
        raise AdapterError("MiniWoB checkout is dirty")
    if not Path(value.get("python", "")).is_file():
        raise AdapterError("isolated Python executable is missing")
    browsers = root / "playwright-browsers"
    if not browsers.is_dir() or not any(browsers.iterdir()):
        raise AdapterError("isolated Playwright browser payload is missing")
    if not isinstance(value.get("package_freeze"), list):
        raise AdapterError("runtime package freeze is missing")
    expected_versions = {
        "browsergym-core": "0.9.0",
        "browsergym-miniwob": "0.9.0",
        "playwright": PLAYWRIGHT_VERSION,
    }
    if value.get("package_versions") != expected_versions:
        raise AdapterError(
            "isolated runtime lacks exact BrowserGym or Playwright packages"
        )
    versions = _checked(
        [
            value["python"],
            "-c",
            (
                "import importlib.metadata as m,json;"
                "print(json.dumps({n:m.version(n) for n in "
                "['browsergym-core','browsergym-miniwob','playwright']},sort_keys=True))"
            ),
        ]
    )
    if json.loads(versions["stdout"]) != expected_versions:
        raise AdapterError("installed runtime packages drifted after provisioning")


def _git(repo: Path, *args: str) -> str:
    git = _require_executable("git")
    completed = subprocess.run(
        [git, "-C", str(repo), *args],
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if completed.returncode:
        raise AdapterError(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


def _checked(
    argv: list[str], *, env: dict[str, str] | None = None, timeout: int = 300
) -> dict[str, Any]:
    started = time.monotonic()
    completed = subprocess.run(
        argv,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    result = {
        "argv": argv,
        "returncode": completed.returncode,
        "stdout": _scrub(completed.stdout)[-16000:],
        "stderr": _scrub(completed.stderr)[-16000:],
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }
    if completed.returncode:
        raise AdapterError(
            f"{Path(argv[0]).name} failed ({completed.returncode}): {result['stderr']}"
        )
    return result


def _require_executable(name: str) -> str:
    value = shutil.which(name)
    if value is None:
        raise AdapterError(f"required executable is unavailable: {name}")
    return value


def _scrub(text: str) -> str:
    for marker in ("Authorization:", "access_token", "refresh_token", "api_key"):
        text = text.replace(marker, "[redacted-field]")
    return text


def _main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("prepare", "smoke", "run", "long"))
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--artifacts")
    parser.add_argument("--endpoint")
    parser.add_argument("--codex-home")
    parser.add_argument("--codex-bin", default="/opt/homebrew/bin/codex")
    parser.add_argument("--model", default="gpt-5.6-terra")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--idle-seconds", type=float, default=18.0)
    parser.add_argument("--max-steps", type=int, default=5)
    args = parser.parse_args(argv)
    if args.mode == "prepare":
        print(json.dumps(prepare_runtime(args.runtime), sort_keys=True))
        return 0
    if not args.artifacts:
        parser.error("--artifacts is required for smoke and run")
    if args.mode == "smoke":
        result = smoke_official(
            runtime_dir=args.runtime, artifact_dir=args.artifacts, seed=args.seed
        )
    elif args.mode == "run":
        if not args.endpoint or not args.codex_home:
            parser.error("--endpoint and --codex-home are required for run")
        result = run_official(
            runtime_dir=args.runtime,
            artifact_dir=args.artifacts,
            endpoint=args.endpoint,
            codex_home=args.codex_home,
            codex_bin=args.codex_bin,
            model=args.model,
            seed=args.seed,
            idle_seconds=args.idle_seconds,
            max_steps=args.max_steps,
        )
    else:
        if not args.endpoint or not args.codex_home:
            parser.error("--endpoint and --codex-home are required for long")
        result = run_long_horizon_official(
            runtime_dir=args.runtime,
            artifact_dir=args.artifacts,
            endpoint=args.endpoint,
            codex_home=args.codex_home,
            codex_bin=args.codex_bin,
            model=args.model,
            seed=args.seed,
            idle_seconds=args.idle_seconds,
        )
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("official_success") is not None else 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
