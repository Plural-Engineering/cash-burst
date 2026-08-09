#!/usr/bin/env python3
"""Paired official-suite campaign for Cash Burst cache-burst policies."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import secrets
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
RUNTIME_CACHE = ROOT / ".runtime-cache"
BIN = REPO / "target" / "debug" / "cash-burst"
HOST_CODEX_HOME = Path("/Users/tusharchopra/.codex")
CODEX_BIN = Path("/opt/homebrew/bin/codex")
LABEL = "com.cash-burst.daemon"
UPSTREAM_CODEX = "https://chatgpt.com/backend-api/codex"
CURRENT_SCHEMA_VERSION = 8
POLICIES = ("none", "adaptive")
CONDITIONS = (
    "forced_cache_burst",
    "natural_expiry_probe",
    "one_hour_idle_boundary",
)
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
PROCESS_SNAPSHOT_UNAVAILABLE = "process snapshot unavailable"
BINARY_FRESHNESS_REMEDIATION = "cargo build --bin cash-burst"
RUST_BUILD_INPUT_NAMES = frozenset(("Cargo.toml", "Cargo.lock", "build.rs"))
CAMPAIGN_PROCESS_NEEDLES = (
    f"{BIN} daemon",
    str(ROOT / "relay.py"),
    "tau2_adapter.py",
    "cash-burst-tau2-",
    "harbor run",
    "browsergym/driver.py",
    "adapters/bfcl/driver.py",
    "adapter_runner.py",
)


def dump(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def executable_identity(path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    if not resolved.is_file():
        return {"available": False, "path": str(resolved)}
    version = command([path, "--version"], timeout=30)
    return {
        "available": True,
        "path": str(resolved),
        "sha256": sha256(resolved),
        "version": version["stdout"].strip(),
        "version_returncode": version["returncode"],
    }


def tracked_rust_build_inputs(repo: Path) -> list[Path]:
    """Return tracked Rust inputs in deterministic repository-relative order.

    The index is authoritative for the "tracked" boundary.  Every tracked
    Cargo manifest/lockfile, build script, and production Rust source is
    included. Integration tests are deliberately excluded because changing
    them does not rebuild ``target/debug/cash-burst``.
    """

    try:
        completed = subprocess.run(
            ["git", "ls-files", "--cached", "-z"],
            cwd=repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(
            f"unable to enumerate tracked Rust build inputs: {error}"
        ) from error
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            "unable to enumerate tracked Rust build inputs"
            + (f": {detail}" if detail else "")
        )

    relative_paths: set[str] = set()
    for raw_path in completed.stdout.split(b"\0"):
        if not raw_path:
            continue
        relative = Path(os.fsdecode(raw_path))
        if relative.is_absolute() or ".." in relative.parts:
            raise RuntimeError("git returned an unsafe Rust build input path")
        if relative.name in RUST_BUILD_INPUT_NAMES or (
            relative.suffix == ".rs" and "tests" not in relative.parts
        ):
            relative_paths.add(relative.as_posix())
    if not relative_paths:
        raise RuntimeError("no tracked Rust build inputs found")
    return [repo / relative for relative in sorted(relative_paths)]


def binary_freshness(
    repo: Path,
    binary: Path,
    *,
    build_inputs: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Check that the executable is at least as new as every tracked input."""

    repo_resolved = repo.resolve()
    binary_resolved = binary.resolve()
    remediation = f"cd {repo_resolved} && {BINARY_FRESHNESS_REMEDIATION}"
    evidence: dict[str, Any] = {
        "checked": False,
        "fresh": False,
        "binary": str(binary_resolved),
        "remediation": remediation,
        "build_inputs": [],
    }
    if not binary_resolved.is_file():
        evidence["blocker"] = "cash-burst executable is missing"
        return evidence
    try:
        binary_mtime_ns = binary_resolved.stat().st_mtime_ns
    except OSError as error:
        evidence["blocker"] = f"cash-burst executable cannot be stat'ed: {error}"
        return evidence
    evidence["binary_mtime_ns"] = binary_mtime_ns

    try:
        inputs = list(
            tracked_rust_build_inputs(repo_resolved)
            if build_inputs is None
            else build_inputs
        )
    except RuntimeError as error:
        evidence["blocker"] = str(error)
        return evidence
    if not inputs:
        evidence["blocker"] = "tracked Rust build input set is empty"
        return evidence

    newest: dict[str, Any] | None = None
    for input_path in sorted(
        (Path(path) for path in inputs), key=lambda path: path.as_posix()
    ):
        resolved = input_path.resolve()
        try:
            stat = resolved.stat()
        except OSError as error:
            evidence["blocker"] = (
                f"tracked Rust build input cannot be stat'ed: {error}"
            )
            evidence["missing_input"] = str(resolved)
            return evidence
        if not resolved.is_file():
            evidence["blocker"] = (
                f"tracked Rust build input is not a regular file: {resolved}"
            )
            return evidence
        try:
            relative = resolved.relative_to(repo_resolved).as_posix()
        except ValueError:
            relative = str(resolved)
        item = {"path": relative, "mtime_ns": stat.st_mtime_ns}
        evidence["build_inputs"].append(item)
        if newest is None or stat.st_mtime_ns > newest["mtime_ns"]:
            newest = item
    evidence["newest_build_input"] = newest
    evidence["checked"] = True
    evidence["fresh"] = bool(newest is not None and binary_mtime_ns >= newest["mtime_ns"])
    if not evidence["fresh"]:
        evidence["blocker"] = (
            "cash-burst executable is older than a tracked Rust build input"
        )
    return evidence


def scrub(text: str) -> str:
    result = text
    for marker in ("authorization", "access_token", "refresh_token", "api_key"):
        result = re.sub(
            rf"(?i)({re.escape(marker)}[\"'\s:=]+)[^\s,\"']+",
            r"\1[redacted]",
            result,
        )
    return result[-16_000:]


def command(
    argv: Sequence[os.PathLike[str] | str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 300,
    process_group: bool = False,
) -> dict[str, Any]:
    safe = [str(value) for value in argv]
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            safe,
            env=env,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=process_group,
        )
        stdout_value, stderr_value = process.communicate(timeout=timeout)
        return {
            "argv": safe,
            "returncode": process.returncode,
            "stdout": scrub(stdout_value),
            "stderr": scrub(stderr_value),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    except subprocess.TimeoutExpired:
        if process_group:
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        stdout, stderr = process.communicate()
        return {
            "argv": safe,
            "returncode": 124,
            "timeout": True,
            "stdout": scrub(stdout or ""),
            "stderr": scrub(stderr or ""),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }


def process_snapshot() -> list[str]:
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return [PROCESS_SNAPSHOT_UNAVAILABLE]
    if completed.returncode != 0:
        return [PROCESS_SNAPSHOT_UNAVAILABLE]
    needles = (
        f"{BIN} daemon",
        str(ROOT / "relay.py"),
        "tau2_adapter.py",
        "cash-burst-tau2-",
        "codex app-server",
        "harbor run",
        "browsergym/driver.py",
        "adapters/bfcl/driver.py",
        "adapter_runner.py",
    )
    return [
        line.strip()
        for line in completed.stdout.splitlines()
        if any(needle in line for needle in needles)
    ]


def campaign_process_line(line: str) -> bool:
    """Return whether a process line belongs to this campaign's ownership scope."""

    return any(needle in line for needle in CAMPAIGN_PROCESS_NEEDLES)


def process_snapshot_available(snapshot: object) -> bool:
    """Return whether a broad process snapshot is usable for reconciliation."""

    return isinstance(snapshot, list) and PROCESS_SNAPSHOT_UNAVAILABLE not in snapshot


def _parse_process_snapshot(
    snapshot: list[str],
) -> tuple[dict[int, str], list[dict[str, Any]]]:
    entries: dict[int, str] = {}
    issues: list[dict[str, Any]] = []
    for line in snapshot:
        if not isinstance(line, str):
            issues.append({"line": line, "reason": "malformed process snapshot entry"})
            continue
        match = re.fullmatch(r"\s*(\d+)\s+(.+?)\s*", line)
        if match is None:
            issues.append({"line": line, "reason": "malformed process snapshot entry"})
            continue
        pid = int(match.group(1))
        if pid in entries:
            issues.append({"line": line, "reason": f"duplicate process pid {pid}"})
            continue
        entries[pid] = line.strip()
    return entries, issues


def reconcile_process_snapshots(
    before: list[str] | None,
    after: list[str] | None,
) -> dict[str, Any]:
    """Reconcile campaign-owned processes without treating host churn as leakage.

    ``process_snapshot`` intentionally retains the desktop Codex app-server and
    other host processes for audit context.  Those processes are outside this
    campaign's ownership scope and can restart during a long trajectory.  Only
    known Cash Burst/adapter processes are reconciled as cleanup obligations;
    malformed or unavailable snapshots still fail closed.
    """

    before_value = (
        before if isinstance(before, list) else [PROCESS_SNAPSHOT_UNAVAILABLE]
    )
    after_value = after if isinstance(after, list) else [PROCESS_SNAPSHOT_UNAVAILABLE]
    evidence: dict[str, Any] = {
        "baseline": before_value,
        "after": after_value,
        "new_processes": [],
        "changed_processes": [],
        "missing_processes": [],
        "ambiguous_processes": [],
        "residual_processes": [],
        "ignored_external_processes": {"baseline": [], "after": []},
        "complete": False,
    }
    if not process_snapshot_available(before_value) or not process_snapshot_available(
        after_value
    ):
        evidence["blocker"] = PROCESS_SNAPSHOT_UNAVAILABLE
        evidence["residual_processes"] = list(after_value)
        evidence["ambiguous_processes"] = [
            {"reason": PROCESS_SNAPSHOT_UNAVAILABLE}
        ]
        return evidence

    before_entries, before_issues = _parse_process_snapshot(before_value)
    after_entries, after_issues = _parse_process_snapshot(after_value)
    if before_issues or after_issues:
        evidence["blocker"] = "malformed or ambiguous process snapshot"
        evidence["ambiguous_processes"] = [*before_issues, *after_issues]
        evidence["residual_processes"] = list(after_value)
        return evidence

    before_owned = {
        pid: line
        for pid, line in before_entries.items()
        if campaign_process_line(line)
    }
    after_owned = {
        pid: line
        for pid, line in after_entries.items()
        if campaign_process_line(line)
    }
    evidence["ignored_external_processes"] = {
        "baseline": [
            line for pid, line in before_entries.items() if pid not in before_owned
        ],
        "after": [
            line for pid, line in after_entries.items() if pid not in after_owned
        ],
    }

    before_pids = set(before_owned)
    after_pids = set(after_owned)
    new_pids = sorted(after_pids - before_pids)
    missing_pids = sorted(before_pids - after_pids)
    changed_pids = sorted(
        pid
        for pid in before_pids & after_pids
        if before_owned[pid] != after_owned[pid]
    )
    evidence["new_processes"] = [after_owned[pid] for pid in new_pids]
    evidence["changed_processes"] = [
        {
            "pid": pid,
            "before": before_owned[pid],
            "after": after_owned[pid],
        }
        for pid in changed_pids
    ]
    evidence["missing_processes"] = [
        {"pid": pid, "before": before_owned[pid]} for pid in missing_pids
    ]

    # A missing preexisting process paired with a new process using the same
    # command is indistinguishable from PID reuse/restart.  Keep this explicit
    # in the audit evidence rather than treating the replacement as benign.
    restarted: list[dict[str, Any]] = []
    for missing_pid in missing_pids:
        old_line = before_owned[missing_pid]
        old_command = old_line.split(None, 1)[1]
        for new_pid in new_pids:
            new_line = after_owned[new_pid]
            new_command = new_line.split(None, 1)[1]
            if old_command == new_command:
                restarted.append(
                    {
                        "before_pid": missing_pid,
                        "after_pid": new_pid,
                        "before": old_line,
                        "after": new_line,
                        "reason": (
                            "preexisting process may have restarted or reused its pid"
                        ),
                    }
                )
    evidence["ambiguous_processes"] = [
        *evidence["changed_processes"],
        *evidence["missing_processes"],
        *restarted,
    ]
    evidence["residual_processes"] = [
        *evidence["new_processes"],
        *[item["after"] for item in evidence["changed_processes"]],
    ]
    evidence["complete"] = not (
        evidence["new_processes"]
        or evidence["changed_processes"]
        or evidence["missing_processes"]
        or evidence["ambiguous_processes"]
    )
    if not evidence["complete"]:
        evidence["blocker"] = "process snapshot drifted during trajectory"
    return evidence


def exact_campaign_processes(snapshot: list[str] | None = None) -> list[str]:
    snapshot = process_snapshot() if snapshot is None else snapshot
    if not process_snapshot_available(snapshot):
        return [PROCESS_SNAPSHOT_UNAVAILABLE]
    return [
        line
        for line in snapshot
        if f"{BIN} daemon" in line or str(ROOT / "relay.py") in line
    ]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def wait_health(url: str, process: subprocess.Popen[Any], timeout: float = 25) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            with urlopen(url, timeout=0.5) as response:
                value = json.loads(response.read())
                if response.status == 200 and value.get("ready") is True:
                    return True
        except (OSError, ValueError):
            pass
        time.sleep(0.2)
    return False


def terminate_owned(process: subprocess.Popen[Any] | None) -> dict[str, Any]:
    if process is None:
        return {"owned": False, "stopped": True}
    if process.poll() is not None:
        return {"owned": True, "pid": process.pid, "stopped": True}
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
    return {
        "owned": True,
        "pid": process.pid,
        "stopped": process.poll() is not None,
        "returncode": process.returncode,
    }


def launchd_status() -> dict[str, Any]:
    return command(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], timeout=20)


def _launchd_absent(status: dict[str, Any]) -> bool:
    """Recognize only the exact clean-domain result safe for an install retry."""

    return (
        status.get("returncode") != 0
        and "Could not find service" in str(status.get("stderr", ""))
    )


def _install_retry_state(root: Path, launchd: dict[str, Any]) -> dict[str, Any]:
    """Prove an installer retry cannot overwrite a partial owned transaction."""

    workflow = root / ".install-workflow-journal.json"
    receipt = root / "install-receipt.json"
    service = root / "home" / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    return {
        "launchd_absent": _launchd_absent(launchd),
        "workflow_journal_absent": not workflow.exists(),
        "receipt_absent": not receipt.exists(),
        "service_plist_absent": not service.exists(),
        "eligible": (
            _launchd_absent(launchd)
            and not workflow.exists()
            and not receipt.exists()
            and not service.exists()
        ),
    }


def install_environment(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(root / "home"),
            "CODEX_HOME": str(root / "install-codex-home"),
            "CASH_BURST_STATE_DIR": str(root / "state"),
        }
    )
    for directory in ("home", "install-codex-home", "state"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    return env


def campaign_config_path(root: Path, preregistration: dict[str, Any]) -> Path:
    """Materialize only the registered model economics for an isolated arm."""

    model = preregistration["model"]
    prices = preregistration["prices_nano_usd_per_token"][f"openai:{model}"]
    mechanism = preregistration["idle_mechanism"]

    def micro_per_million(name: str) -> int:
        # The preregistration uses nano-USD/token; the Rust config uses
        # integer micro-USD/million tokens.
        return int(prices[name]) * 1000

    lines = [
        f"openai_ttl_secs = {int(mechanism['cash_burst_ttl_seconds'])}",
        f"safety_margin_openai_secs = {int(mechanism['cash_burst_safety_margin_seconds'])}",
        "upstream_request_timeout_secs = 180",
        "upstream_connect_timeout_secs = 180",
        "upstream_stream_idle_timeout_secs = 180",
        "",
        "[[model_economics]]",
        'provider = "openai"',
        f'model = "{model}"',
        f"input_micro_usd_per_million_tokens = {micro_per_million('input')}",
        f"output_micro_usd_per_million_tokens = {micro_per_million('output')}",
        f"cache_read_micro_usd_per_million_tokens = {micro_per_million('cache_read')}",
        f"cache_write_micro_usd_per_million_tokens = {micro_per_million('cache_write')}",
        "minimum_cacheable_tokens = 1024",
        "estimated_checkpoint_uncached_input_tokens = 256",
        "estimated_checkpoint_cache_write_tokens = 256",
        "expected_output_tokens = 1",
        "estimated_compacted_input_tokens = 2048",
        "expected_resume_cache_reads = 4",
        "required_savings_micro_usd = 0",
        "safety_margin_micro_usd = 0",
        "",
    ]
    path = root / "cash-burst.toml"
    path.write_text("\n".join(lines))
    return path


def daemon_environment(
    root: Path,
    *,
    policy: str,
    port: int,
    preregistration: dict[str, Any],
    relay_port: int | None,
) -> dict[str, str]:
    env = install_environment(root)
    config_path = campaign_config_path(root, preregistration)
    mechanism = preregistration["idle_mechanism"]
    env.update(
        {
            "CASH_BURST_CONFIG_PATH": str(config_path),
            "CASH_BURST_LISTEN": f"127.0.0.1:{port}",
            "CASH_BURST_COMPACTION_POLICY": policy,
            "CASH_BURST_OPENAI_TTL_SECS": str(mechanism["cash_burst_ttl_seconds"]),
            "CASH_BURST_SAFETY_MARGIN_OPENAI_SECS": str(
                mechanism["cash_burst_safety_margin_seconds"]
            ),
            "CASH_BURST_UPSTREAM_REQUEST_TIMEOUT_SECS": str(
                mechanism["upstream_timeout_seconds"]
            ),
            "CASH_BURST_UPSTREAM_CONNECT_TIMEOUT_SECS": str(
                mechanism["upstream_timeout_seconds"]
            ),
            "CASH_BURST_UPSTREAM_STREAM_IDLE_TIMEOUT_SECS": str(
                mechanism["upstream_timeout_seconds"]
            ),
        }
    )
    if relay_port is not None:
        env.update(
            {
                "CASH_BURST_CHATGPT_CODEX_URL": f"http://127.0.0.1:{relay_port}",
                "CASH_BURST_UPSTREAM_ALLOW_HOSTS": "127.0.0.1",
                "CASH_BURST_ALLOW_PRIVATE_UPSTREAMS": "true",
            }
        )
    return env


@dataclass
class Lifecycle:
    root: Path
    env: dict[str, str]
    daemon: subprocess.Popen[Any] | None = None
    relay: subprocess.Popen[Any] | None = None
    installed: bool = False
    control_url: str | None = None
    control_secret: str | None = None


def provision(
    root: Path,
    *,
    policy: str,
    condition: str,
    preregistration: dict[str, Any],
    process_baseline: list[str] | None = None,
    runner: Callable[..., dict[str, Any]] = command,
) -> tuple[Lifecycle, dict[str, Any]]:
    env = install_environment(root)
    lifecycle = Lifecycle(root=root, env=env)
    snapshot_before = (
        process_snapshot() if process_baseline is None else process_baseline
    )
    evidence: dict[str, Any] = {
        "process_snapshot_before": snapshot_before,
        "processes_before": exact_campaign_processes(snapshot_before),
        "preexisting_launchd": launchd_status(),
    }
    if not process_snapshot_available(snapshot_before):
        evidence["blocker"] = PROCESS_SNAPSHOT_UNAVAILABLE
        return lifecycle, evidence
    if evidence["processes_before"]:
        evidence["blocker"] = "matching Cash Burst campaign process already exists"
        return lifecycle, evidence
    if evidence["preexisting_launchd"]["returncode"] == 0:
        evidence["blocker"] = (
            "preexisting user Cash Burst service would be disturbed by isolated install"
        )
        return lifecycle, evidence
    retry_registration = preregistration.get("installer_retry", {})
    try:
        max_attempts = int(retry_registration.get("max_attempts", 1))
        retry_delay = float(retry_registration.get("delay_seconds", 0))
    except (TypeError, ValueError):
        max_attempts = 0
        retry_delay = 0
    if max_attempts < 1 or max_attempts > 2 or retry_delay < 0 or retry_delay > 5:
        evidence["blocker"] = "registered installer retry is invalid"
        return lifecycle, evidence
    install_attempts: list[dict[str, Any]] = []
    retry_evidence: list[dict[str, Any]] = []
    install: dict[str, Any] = {"returncode": 1}
    for attempt in range(max_attempts):
        install = runner(
            [BIN, "install", "--client", "codex", "--json"],
            env=env,
            cwd=REPO,
            timeout=90,
        )
        install_attempts.append(install)
        if install.get("returncode") == 0:
            break
        if attempt + 1 >= max_attempts:
            break
        launchd_after_failure = launchd_status()
        retry_state = _install_retry_state(root, launchd_after_failure)
        retry_evidence.append(
            {
                "attempt": attempt + 1,
                "classification": "transient_clean_install_failure"
                if retry_state["eligible"]
                else "retry_refused_partial_or_unknown_install_state",
                "launchd": launchd_after_failure,
                "state": retry_state,
            }
        )
        if not retry_state["eligible"]:
            break
        if retry_delay:
            time.sleep(retry_delay)
    evidence["install"] = install
    evidence["install_attempts"] = install_attempts
    evidence["installer_retry"] = {
        "registered_max_attempts": max_attempts,
        "registered_delay_seconds": retry_delay,
        "attempted": len(install_attempts) > 1,
        "observations": retry_evidence,
    }
    lifecycle.installed = install.get("returncode") == 0
    if not lifecycle.installed:
        evidence["blocker"] = "supported installer failed"
        return lifecycle, evidence
    bootout = runner(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], timeout=30)
    evidence["launchd_bootout_exact_label"] = bootout
    if bootout["returncode"] != 0:
        evidence["blocker"] = "installed launchd service could not be booted out"
        return lifecycle, evidence

    relay_port: int | None = None
    if condition in {
        "forced_cache_burst",
        "natural_expiry_probe",
        "one_hour_idle_boundary",
    }:
        relay_port = free_port()
        ledger = root / "relay-ledger.json"
        control_endpoint = "/control/" + secrets.token_urlsafe(24)
        control_secret = secrets.token_urlsafe(32)
        control_secret_file = root / "relay-control-secret"
        control_secret_file.write_text(control_secret)
        control_secret_file.chmod(0o600)
        lifecycle.relay = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "relay.py"),
                "--listen-port",
                str(relay_port),
                "--upstream",
                UPSTREAM_CODEX,
                "--ledger",
                str(ledger),
                "--idle-seconds",
                str(preregistration["idle_mechanism"]["idle_seconds"]),
                "--policy",
                policy,
                "--marker-phase-mode",
                str(
                    preregistration.get("controlled_cache_burst", {}).get(
                        "marker_phase_mode", "single_flip"
                    )
                ),
                "--upstream-timeout-seconds",
                str(preregistration["idle_mechanism"]["upstream_timeout_seconds"]),
                "--control-endpoint",
                control_endpoint,
                "--control-secret-file",
                str(control_secret_file),
            ],
            cwd=REPO,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if not wait_health(f"http://127.0.0.1:{relay_port}/health", lifecycle.relay):
            control_secret_file.unlink(missing_ok=True)
            evidence["blocker"] = "registered relay did not become ready"
            return lifecycle, evidence
        if control_secret_file.exists():
            control_secret_file.unlink(missing_ok=True)
            evidence["blocker"] = "relay did not consume its control secret"
            return lifecycle, evidence
        lifecycle.control_url = f"http://127.0.0.1:{relay_port}{control_endpoint}"
        lifecycle.control_secret = control_secret
        evidence["relay"] = {
            "pid": lifecycle.relay.pid,
            "listen": f"127.0.0.1:{relay_port}",
            "no_log_ledger": str(ledger),
        }

    port = free_port()
    daemon_env = daemon_environment(
        root,
        policy=policy,
        port=port,
        preregistration=preregistration,
        relay_port=relay_port,
    )
    lifecycle.daemon = subprocess.Popen(
        [str(BIN), "daemon"],
        cwd=REPO,
        env=daemon_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    if not wait_health(f"http://127.0.0.1:{port}/health", lifecycle.daemon):
        evidence["blocker"] = "manual daemon did not become persistence-ready"
        return lifecycle, evidence
    evidence["manual_daemon"] = {
        "pid": lifecycle.daemon.pid,
        "listen": f"127.0.0.1:{port}",
    }
    evidence["endpoint"] = f"http://127.0.0.1:{port}/v1"
    return lifecycle, evidence


def cleanup(
    lifecycle: Lifecycle,
    *,
    process_baseline: list[str] | None = None,
    runner: Callable[..., dict[str, Any]] = command,
) -> dict[str, Any]:
    evidence = {
        "daemon": terminate_owned(lifecycle.daemon),
        "relay": terminate_owned(lifecycle.relay),
    }
    if lifecycle.installed:
        evidence["uninstall"] = runner(
            [BIN, "uninstall", "--purge-data", "--json"],
            env=lifecycle.env,
            cwd=REPO,
            timeout=90,
        )
    else:
        evidence["uninstall"] = {
            "returncode": None,
            "skipped": "installer did not succeed",
        }
    evidence["launchd_after"] = launchd_status()
    snapshot_after = process_snapshot()
    evidence["process_snapshot_after"] = snapshot_after
    evidence["processes_after"] = exact_campaign_processes(snapshot_after)
    process_isolation = None
    if process_baseline is not None:
        process_isolation = reconcile_process_snapshots(
            process_baseline, snapshot_after
        )
        evidence["process_isolation"] = process_isolation
    evidence["complete"] = bool(
        evidence["daemon"]["stopped"]
        and evidence["relay"]["stopped"]
        and (not lifecycle.installed or evidence["uninstall"].get("returncode") == 0)
        and evidence["launchd_after"]["returncode"] != 0
        and not evidence["processes_after"]
        and process_snapshot_available(snapshot_after)
        and (process_isolation is None or process_isolation["complete"])
    )
    return evidence


METRIC_COLUMNS = (
    "id,timestamp,hex(session_hash),provider,model,event_kind,outcome,"
    "input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,"
    "uncompacted_tokens,forwarded_tokens,avoided_tokens,checkpoint_cost,"
    "gross_savings,net_savings,counting_method,pricing_profile"
)


def _event_price(event: dict[str, Any], price_table: dict[str, Any]) -> dict[str, Any]:
    provider = event["provider"]
    provider_name = {
        "OpenAiResponses": "openai",
        "OpenAiChat": "openai",
        "AnthropicMessages": "anthropic",
    }.get(provider)
    key = f"{provider_name}:{event['model']}" if provider_name else ""
    if key not in price_table:
        raise ValueError(f"no registered price for {provider}/{event['model']}")
    return price_table[key]


def event_input_cost_nano_usd(
    event: dict[str, Any], price_table: dict[str, Any]
) -> int:
    prices = _event_price(event, price_table)
    values = {
        name: int(event[name])
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
        )
    }
    if any(value < 0 for value in values.values()):
        raise ValueError("provider token counters must be non-negative")
    if prices["input_includes_cache_subsets"]:
        base_input = (
            values["input_tokens"]
            - values["cache_read_tokens"]
            - values["cache_write_tokens"]
        )
        if base_input < 0:
            raise ValueError("OpenAI cache subsets exceed reported input")
    else:
        base_input = values["input_tokens"]
    return (
        base_input * int(prices["input"])
        + values["cache_read_tokens"] * int(prices["cache_read"])
        + values["cache_write_tokens"] * int(prices["cache_write"])
    )


def _event_uncached_input_tokens(
    event: dict[str, Any], price_table: dict[str, Any]
) -> int:
    """Derive ordinary (non-cache) input without hiding bad provider bins."""
    prices = _event_price(event, price_table)
    input_tokens = int(event["input_tokens"])
    cache_read = int(event["cache_read_tokens"])
    cache_write = int(event["cache_write_tokens"])
    if any(value < 0 for value in (input_tokens, cache_read, cache_write)):
        raise ValueError("provider token counters must be non-negative")
    if prices["input_includes_cache_subsets"]:
        derived = input_tokens - cache_read - cache_write
        if derived < 0:
            raise ValueError("OpenAI cache subsets exceed reported input")
        return derived
    return input_tokens


def _ratio(numerator: int, denominator: int) -> float | None:
    """Return an explicit ratio, leaving zero/zero as unavailable."""
    if denominator < 0 or numerator < 0:
        raise ValueError("ratio counters must be non-negative")
    return numerator / denominator if denominator else None


def event_cost_nano_usd(event: dict[str, Any], price_table: dict[str, Any]) -> int:
    prices = _event_price(event, price_table)
    return event_input_cost_nano_usd(event, price_table) + int(
        event["output_tokens"]
    ) * int(prices["output"])


def checkpoint_ledger_micro_usd(provider_cost_nano_usd: int) -> int:
    """Round one exact provider-bin total up to Rust's whole-micro ledger unit."""
    if provider_cost_nano_usd < 0:
        raise ValueError("provider cost must be non-negative")
    return (provider_cost_nano_usd + 999) // 1000


def provider_metrics(db: Path, preregistration: dict[str, Any]) -> dict[str, Any]:
    if not db.is_file():
        return {
            "available": False,
            "complete_for_accounting": False,
            "events": [],
            "error": "metrics database is missing",
        }
    try:
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        names = {
            row[1] for row in connection.execute("PRAGMA table_info(metric_events)")
        }
        required = {
            "id",
            "timestamp",
            "session_hash",
            "provider",
            "model",
            "event_kind",
            "outcome",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "uncompacted_tokens",
            "forwarded_tokens",
            "avoided_tokens",
            "checkpoint_cost",
            "gross_savings",
            "net_savings",
            "counting_method",
            "pricing_profile",
        }
        if not required <= names:
            raise ValueError("metric_events schema lacks registered ledger fields")
        rows = connection.execute(
            f"SELECT {METRIC_COLUMNS} FROM metric_events ORDER BY id"
        ).fetchall()
        connection.close()
        fields = (
            "id",
            "timestamp",
            "session_hash",
            "provider",
            "model",
            "event_kind",
            "outcome",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "estimated_uncompacted_input_tokens",
            "estimated_forwarded_input_tokens",
            "estimated_avoided_tokens",
            "checkpoint_cost_micro_usd",
            "estimated_gross_savings_micro_usd",
            "estimated_net_savings_micro_usd",
            "counting_method",
            "pricing_profile_version",
        )
        events = [dict(zip(fields, row, strict=True)) for row in rows]
        registered_prices = preregistration["prices_nano_usd_per_token"]
        schema14_accounting = int(preregistration.get("schema_version", 0)) >= 14
        failures: list[str] = []
        total_cost = 0
        input_cost_total = 0
        output_cost_total = 0
        checkpoint_cost_total = 0
        background_cost_total = 0
        # These outcomes are deliberate, provider-accounted protocol states:
        # a cache hit/burst is a valid foreground request outcome, while the
        # two checkpoint states are local admission decisions with no provider
        # call.  Treating them as failures made complete trajectories look
        # unaccountable even though the provider ledger was intact.
        allowed_outcomes = {
            ("request", "success"),
            ("request", "cache_hit"),
            ("request", "verified_cache_burst"),
            ("checkpoint", "success"),
            ("checkpoint", "economic_reject"),
            ("checkpoint", "active_checkpoint_skip"),
        }
        for event in events:
            try:
                ordinary_uncached = _event_uncached_input_tokens(event, registered_prices)
                prices = _event_price(event, registered_prices)
                event["charged_input_nano_usd"] = event_input_cost_nano_usd(
                    event, registered_prices
                )
                event["charged_cost_nano_usd"] = event_cost_nano_usd(
                    event, registered_prices
                )
                output_cost = int(event["output_tokens"]) * int(
                    prices["output"]
                )
                checkpoint_cost_micro_usd = int(event["checkpoint_cost_micro_usd"])
                if checkpoint_cost_micro_usd < 0:
                    raise ValueError("checkpoint cost must be non-negative")
                checkpoint_cost = checkpoint_cost_micro_usd * 1000
                background_cost = (
                    event["charged_cost_nano_usd"]
                    if event["event_kind"] != "request"
                    else 0
                )
                event["provider_reported"] = {
                    "raw_input_tokens": int(event["input_tokens"]),
                    "raw_output_tokens": int(event["output_tokens"]),
                    "cached_input_tokens": int(event["cache_read_tokens"]),
                    "cached_tokens": int(event["cache_read_tokens"]),
                    "cache_write_tokens": int(event["cache_write_tokens"]),
                }
                if schema14_accounting:
                    event["provider_reported"].update(
                        {
                            "pricing_profile_version": str(
                                event["pricing_profile_version"]
                            ),
                            "pricing_source_version": prices.get("source_version"),
                            "pricing_source_url": prices.get("source_url"),
                            "cache_write_source_url": prices.get(
                                "cache_write_source_url"
                            ),
                        }
                    )
                provider_usage_provenance = str(event["counting_method"])
                local_admission = (
                    event["event_kind"] == "checkpoint"
                    and event["outcome"] in {"economic_reject", "active_checkpoint_skip"}
                    and all(
                        int(event[field]) == 0
                        for field in (
                            "input_tokens",
                            "output_tokens",
                            "cache_read_tokens",
                            "cache_write_tokens",
                            "checkpoint_cost_micro_usd",
                        )
                    )
                )
                provider_usage_available = (
                    "provider_reported" in provider_usage_provenance
                    and "usage_unavailable" not in provider_usage_provenance
                    and "pricing_unavailable" not in provider_usage_provenance
                    and "local_estimate" not in provider_usage_provenance
                    and "conservative_local" not in provider_usage_provenance
                )
                if schema14_accounting and not local_admission and not provider_usage_available:
                    raise ValueError(
                        "provider-reported usage/pricing provenance is unavailable"
                    )
                expected_checkpoint_cost_micro_usd = (
                    checkpoint_ledger_micro_usd(event["charged_cost_nano_usd"])
                    if schema14_accounting
                    and event["event_kind"] == "checkpoint"
                    and not local_admission
                    else 0
                )
                if schema14_accounting and checkpoint_cost_micro_usd != expected_checkpoint_cost_micro_usd:
                    raise ValueError(
                        "checkpoint ledger does not ceil-round the exact provider-bin cost"
                    )
                event["checkpoint_ledger_reconciliation"] = {
                    "applicable": bool(
                        schema14_accounting
                        and event["event_kind"] == "checkpoint"
                        and not local_admission
                    ),
                    "provider_bins_cost_nano_usd": event["charged_cost_nano_usd"],
                    "checkpoint_cost_micro_usd": checkpoint_cost_micro_usd,
                    "checkpoint_cost_nano_usd": checkpoint_cost,
                    "expected_checkpoint_cost_micro_usd": expected_checkpoint_cost_micro_usd,
                    "rounding": "ceil_exact_provider_bins_nano_usd_to_micro_usd",
                }
                event["derived_accounting"] = {
                    "ordinary_uncached_input_tokens": ordinary_uncached,
                    "cache_hit_ratio": _ratio(
                        int(event["cache_read_tokens"]), int(event["input_tokens"])
                    ),
                    "cache_to_non_cache_ratio": _ratio(
                        int(event["cache_read_tokens"]), ordinary_uncached
                    ),
                    "normalized_api_price_equivalent_estimate_input_nano_usd": event[
                        "charged_input_nano_usd"
                    ],
                    "normalized_cost_equivalent_input_nano_usd": event[
                        "charged_input_nano_usd"
                    ],
                    "normalized_api_price_equivalent_estimate_output_nano_usd": output_cost,
                    "normalized_api_price_equivalent_estimate_total_nano_usd": event[
                        "charged_cost_nano_usd"
                    ],
                    "checkpoint_cost_nano_usd": checkpoint_cost,
                    "background_cost_nano_usd": background_cost,
                    "legacy_compatibility_aliases": {
                        "normalized_cost_equivalent_input_nano_usd": event[
                            "charged_input_nano_usd"
                        ],
                        "charged_input_nano_usd": event["charged_input_nano_usd"],
                        "charged_cost_nano_usd": event["charged_cost_nano_usd"],
                        "noncanonical": True,
                        "checkpoint_cost_is_component_not_additive": True,
                    },
                }
                event["ordinary_uncached_input_tokens"] = ordinary_uncached
                event["cache_hit_ratio"] = event["derived_accounting"]["cache_hit_ratio"]
                event["cache_to_non_cache_ratio"] = event["derived_accounting"][
                    "cache_to_non_cache_ratio"
                ]
                event["normalized_cost_equivalent_input_nano_usd"] = event[
                    "charged_input_nano_usd"
                ]
                event[
                    "normalized_api_price_equivalent_estimate_input_nano_usd"
                ] = event["charged_input_nano_usd"]
                event[
                    "normalized_api_price_equivalent_estimate_output_nano_usd"
                ] = output_cost
                event[
                    "normalized_api_price_equivalent_estimate_total_nano_usd"
                ] = event["charged_cost_nano_usd"]
                event["cached_tokens"] = int(event["cache_read_tokens"])
                event["checkpoint_cost_nano_usd"] = checkpoint_cost
                event["background_cost_nano_usd"] = background_cost
                event["legacy_compatibility_aliases"] = {
                    "charged_input_nano_usd": event["charged_input_nano_usd"],
                    "charged_cost_nano_usd": event["charged_cost_nano_usd"],
                    "normalized_cost_equivalent_input_nano_usd": event[
                        "normalized_cost_equivalent_input_nano_usd"
                    ],
                    "noncanonical": True,
                    "checkpoint_cost_is_component_not_additive": True,
                }
                input_cost_total += event["charged_input_nano_usd"]
                output_cost_total += output_cost
                total_cost += event["charged_cost_nano_usd"]
                checkpoint_cost_total += checkpoint_cost
                background_cost_total += background_cost
            except (TypeError, ValueError, KeyError) as error:
                failures.append(str(error))
            if (event["event_kind"], event["outcome"]) not in allowed_outcomes:
                failures.append(f"{event['event_kind']} ended with {event['outcome']}")
        raw_tokens = sum(
            int(event["input_tokens"]) + int(event["output_tokens"]) for event in events
        )
        first_foreground = next(
            (index for index, event in enumerate(events) if event["event_kind"] == "request"),
            None,
        )
        post_initial_events = (
            events[first_foreground + 1 :] if first_foreground is not None else []
        )
        post_initial_raw_tokens = sum(
            int(event["input_tokens"]) + int(event["output_tokens"])
            for event in post_initial_events
        )
        post_initial_charged_cost = sum(
            int(event.get("charged_cost_nano_usd", 0)) for event in post_initial_events
        )
        raw_input_tokens = sum(int(event["input_tokens"]) for event in events)
        raw_output_tokens = sum(int(event["output_tokens"]) for event in events)
        cached_input_tokens = sum(int(event["cache_read_tokens"]) for event in events)
        cache_write_tokens = sum(int(event["cache_write_tokens"]) for event in events)
        ordinary_uncached_input_tokens = sum(
            int(event.get("ordinary_uncached_input_tokens", 0)) for event in events
        )
        return {
            "available": True,
            "complete_for_accounting": bool(events) and not failures,
            "accounting_failures": sorted(set(failures)),
            "pricing_table_nano_usd_per_token": registered_prices,
            "events": events,
            "raw_total_input_plus_output_tokens": raw_tokens,
            "raw_input_tokens": raw_input_tokens,
            "raw_output_tokens": raw_output_tokens,
            "cached_input_tokens": cached_input_tokens,
            "cached_tokens": cached_input_tokens,
            "cache_write_tokens": cache_write_tokens,
            "ordinary_uncached_input_tokens": ordinary_uncached_input_tokens,
            "uncached_input_tokens": ordinary_uncached_input_tokens,
            "cache_read_tokens": cached_input_tokens,
            "output_tokens": raw_output_tokens,
            "cache_hit_ratio": _ratio(cached_input_tokens, raw_input_tokens),
            "cache_to_non_cache_ratio": _ratio(
                cached_input_tokens, ordinary_uncached_input_tokens
            ),
            "charged_cost_nano_usd": total_cost,
            "normalized_charged_input_nano_usd": input_cost_total,
            "normalized_cost_equivalent_input_nano_usd": input_cost_total,
            "normalized_api_price_equivalent_estimate_input_nano_usd": input_cost_total,
            "normalized_api_price_equivalent_estimate_output_nano_usd": output_cost_total,
            "normalized_api_price_equivalent_estimate_total_nano_usd": total_cost,
            "checkpoint_cost_nano_usd": checkpoint_cost_total,
            "background_cost_nano_usd": background_cost_total,
            # The exact provider-bin total is canonical. The checkpoint ledger
            # is a separately exposed, rounded component and is not additive.
            "total_cost_with_overhead_nano_usd": total_cost,
            "net_cost_delta_nano_usd": None,
            "net_cost_delta_percent": None,
            "estimate_semantics": "subscription_route_normalized_api_price_equivalent_estimate_not_provider_charged_dollars",
            "legacy_compatibility_aliases": {
                "charged_cost_nano_usd": total_cost,
                "normalized_charged_input_nano_usd": input_cost_total,
                "normalized_cost_equivalent_input_nano_usd": input_cost_total,
                "total_cost_with_overhead_nano_usd": total_cost,
                "noncanonical": True,
                "checkpoint_cost_is_component_not_additive": True,
            },
            "post_initial_raw_total_input_plus_output_tokens": post_initial_raw_tokens,
            "post_initial_charged_cost_nano_usd": post_initial_charged_cost,
            "post_initial_event_count": len(post_initial_events),
            "foreground_event_count": sum(
                event["event_kind"] == "request" for event in events
            ),
            "background_event_count": sum(
                event["event_kind"] != "request" for event in events
            ),
        }
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError) as error:
        return {
            "available": False,
            "complete_for_accounting": False,
            "events": [],
            "error": str(error),
        }


def run_adapter(
    plan: dict[str, Any],
    *,
    endpoint: str,
    artifact_dir: Path,
    runtime_dir: Path,
    preregistration: dict[str, Any],
    control_url: str | None = None,
    control_secret: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    suite = plan["suite"]
    idle = float(preregistration["idle_mechanism"]["idle_seconds"])
    adapter_env = os.environ.copy()
    if plan["condition"] in {
        "forced_cache_burst",
        "natural_expiry_probe",
        "one_hour_idle_boundary",
    } and (
        suite.startswith("bfcl_v4_multi_turn_")
        or suite == "browsergym_miniwob_long_horizon"
    ):
        if not control_url or not control_secret:
            raise RuntimeError("forced cache-burst trajectory lacks relay boundary control")
        adapter_env.update(
            {
                "CASH_BURST_EVAL_BOUNDARY_URL": control_url,
                "CASH_BURST_EVAL_BOUNDARY_SECRET": control_secret,
            }
        )
    # The long-horizon protocol deliberately waits through the registered
    # local scheduler TTL and bounded settle interval at every outer-turn
    # boundary.  Keep a finite arm deadline so a stalled provider cannot make
    # the parent wait indefinitely; the driver still enforces its per-turn
    # app-server deadline.
    adapter_timeout = 2_100
    if suite in {
        "bfcl_v4_multi_turn_long_horizon",
        "browsergym_miniwob_long_horizon",
    }:
        mechanism = preregistration["idle_mechanism"]
        # The adapter timeout is derived from the immutable registered plan,
        # not a suite-specific preregistration field.  BrowserGym registers
        # its action count as ``expected_action_turn_count`` while its
        # canonical plan exposes the shared ``expected_turn_count`` key.
        # Reject malformed plans before starting an arm so a bad registration
        # cannot silently produce an under/over-sized timeout.
        expected_turns_value = plan.get("expected_turn_count")
        if (
            isinstance(expected_turns_value, bool)
            or not isinstance(expected_turns_value, int)
            or expected_turns_value <= 0
        ):
            raise ValueError(
                "registered plan must contain a positive integer expected_turn_count"
            )
        expected_turns = expected_turns_value
        registered_idle = float(mechanism["idle_seconds"])
        settle = float(mechanism["background_settle_seconds"])
        waits = mechanism.get("boundary_wait_seconds")
        if waits is not None:
            if (
                not isinstance(waits, list)
                or len(waits) != max(0, expected_turns - 1)
                or any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or value < 0
                    for value in waits
                )
            ):
                raise ValueError("registered boundary waits are invalid")
            idle_horizon = sum(float(value) for value in waits)
        else:
            idle_horizon = max(0, expected_turns - 1) * (registered_idle + settle)
        provider_allowance = expected_turns * 120
        computed_timeout = int(idle_horizon + provider_allowance + 600)
        registered_arm_timeout = int(mechanism.get("arm_timeout_seconds", 1800))
        adapter_timeout = min(
            max(adapter_timeout, computed_timeout),
            registered_arm_timeout,
        )
    if suite == "tau2_mock":
        execution = command(
            [
                sys.executable,
                ROOT / "adapters" / "tau2_adapter.py",
                "--artifact-dir",
                artifact_dir,
                "--endpoint",
                endpoint,
                "--session-id",
                plan["trajectory_id"],
                "--revision",
                plan["revision"],
                "--codex-bin",
                CODEX_BIN,
                "--codex-home",
                HOST_CODEX_HOME,
                "--model",
                preregistration["model"],
                "--idle-seconds",
                str(idle),
                "--seed",
                str(plan["seed"]),
            ],
            cwd=REPO,
            timeout=1_800,
            process_group=True,
        )
        result_path = artifact_dir / "adapter_result.json"
        result = (
            json.loads(result_path.read_text())
            if result_path.is_file()
            else {
                "official_success": None,
                "status": "incomplete_missing_adapter_result",
            }
        )
        return result, execution
    if suite in {
        "terminal_bench_harbor",
        "browsergym_miniwob",
        "browsergym_miniwob_long_horizon",
        "bfcl_v4_multi_turn_long_context",
        "bfcl_v4_multi_turn_long_horizon",
    }:
        control_dir = runtime_dir.parent / "adapter-control"
        control_dir.mkdir(parents=True, exist_ok=True)
        request_path = control_dir / "request.json"
        result_path = control_dir / "result.json"
        dump(
            request_path,
            {
                "trajectory_id": plan["trajectory_id"],
                "endpoint": endpoint,
                "artifact_dir": str(artifact_dir),
                "runtime_dir": str(
                    RUNTIME_CACHE / "browsergym_miniwob"
                    if suite in {"browsergym_miniwob", "browsergym_miniwob_long_horizon"}
                    else RUNTIME_CACHE / "bfcl_v4_multi_turn"
                    if suite.startswith("bfcl_v4_multi_turn_")
                    else runtime_dir
                ),
                "codex_home": str(HOST_CODEX_HOME),
                "codex_bin": str(CODEX_BIN),
                "idle_seconds": idle,
                # An explicit user-idle boundary is admissible only after the
                # registered idle and settle interval. The no-compaction arm
                # waits too, keeping the paired outer-turn timing identical.
                "checkpoint_settle_seconds": (
                    preregistration["idle_mechanism"][
                        "background_settle_seconds"
                    ]
                    if plan["condition"]
                    in {
                        "forced_cache_burst",
                        "natural_expiry_probe",
                        "one_hour_idle_boundary",
                    }
                    else 0
                ),
                "boundary_wait_seconds": preregistration["idle_mechanism"].get(
                    "boundary_wait_seconds"
                ),
                "adapter_timeout_seconds": adapter_timeout,
                "model": preregistration["model"],
                "seed": plan["seed"],
                "task_selector": plan["task_selector"],
                "task_selectors": plan.get("task_selectors"),
                "tasks": plan.get("tasks") or plan.get("task_selectors"),
            },
        )
        execution = command(
            [
                sys.executable,
                ROOT / "adapter_runner.py",
                "--suite",
                suite,
                "--request",
                request_path,
                "--result",
                result_path,
            ],
            cwd=REPO,
            env=adapter_env,
            timeout=adapter_timeout,
            process_group=True,
        )
        result = (
            json.loads(result_path.read_text())
            if result_path.is_file()
            else {
                "official_success": None,
                "status": "incomplete_missing_adapter_result",
            }
        )
        return result, execution
    raise RuntimeError(f"no adapter for registered suite {suite}")


def source_proof(
    plan: dict[str, Any], artifact_dir: Path, result: dict[str, Any]
) -> dict[str, Any]:
    expected = plan["revision"]
    suite = plan["suite"]
    proof: dict[str, Any] = {
        "expected_revision": expected,
        "resolved_revision": None,
        "matches": False,
    }
    try:
        if suite == "tau2_mock":
            proof["resolved_revision"] = result["source"]["resolved_revision"]
            proof["matches"] = proof["resolved_revision"] == expected
        elif suite == "terminal_bench_harbor":
            proof["resolved_revision"] = result.get("source_revision")
            provenance = json.loads((artifact_dir / "provenance.json").read_text())
            proof["matches"] = (
                proof["resolved_revision"] == expected
                and provenance.get("resolved_revision") == expected
                and provenance.get("source_tracked_clean_after") is True
            )
        elif suite == "browsergym_miniwob":
            provenance = json.loads((artifact_dir / "provenance.json").read_text())
            browsergym = provenance["browsergym"]
            miniwob = provenance["miniwob"]
            proof.update(
                {
                    "resolved_revision": browsergym["commit"],
                    "secondary_revision": miniwob["commit"],
                    "matches": (
                        browsergym["commit"] == expected
                        and browsergym["dirty"] is False
                        and miniwob["commit"]
                        == "7fd85d71a4b60325c6585396ec4f48377d049838"
                        and miniwob["dirty"] is False
                    ),
                }
            )
        elif suite == "browsergym_miniwob_long_horizon":
            provenance = json.loads((artifact_dir / "provenance.json").read_text())
            task_scores = result.get("task_scores")
            expected_tasks = plan.get("tasks") or plan.get("task_selectors")
            task_steps = plan.get("task_steps", {})
            task_records = provenance.get("task_records")
            proof.update(
                {
                    "resolved_revision": provenance.get("browsergym", {}).get("commit"),
                    "secondary_revision": provenance.get("miniwob", {}).get("commit"),
                    "task_scores": task_scores,
                    "matches": (
                        provenance.get("browsergym", {}).get("commit") == expected
                        and provenance.get("browsergym", {}).get("dirty") is False
                        and provenance.get("miniwob", {}).get("commit")
                        == "7fd85d71a4b60325c6585396ec4f48377d049838"
                        and provenance.get("miniwob", {}).get("dirty") is False
                        and provenance.get("tasks") == expected_tasks
                        and provenance.get("seed") == plan.get("seed") == 42
                        and provenance.get("registered_action_turn_count")
                        == plan.get("expected_turn_count") == 17
                        and provenance.get("registered_boundary_count")
                        == plan.get("expected_boundary_count") == 16
                        and provenance.get("persistent_thread") is True
                        and isinstance(provenance.get("session_fingerprint"), str)
                        and provenance.get("session_fingerprint")
                        and provenance.get("provider_turn_count") == 17
                        and provenance.get("boundary_signal_count") == 16
                        and provenance.get("synthetic_turn_count") == 0
                        and isinstance(task_scores, list)
                        and len(task_scores) == len(expected_tasks)
                        and [item.get("task") for item in task_scores] == expected_tasks
                        and all(
                            isinstance(item, dict)
                            and item.get("official_success") is True
                            and item.get("steps") == task_steps.get(item.get("task"))
                            for item in task_scores
                        )
                        and isinstance(task_records, list)
                        and len(task_records) == len(expected_tasks)
                    ),
                }
            )
        elif suite == "bfcl_v4_multi_turn_long_horizon":
            provenance = json.loads((artifact_dir / "provenance.json").read_text())
            task_scores = provenance.get("task_scores")
            task_provenance = provenance.get("task_provenance")
            expected_selectors = plan.get("task_selectors")
            expected_task_locks = plan.get("task_locks", {})

            def task_proof_matches(item: dict[str, Any]) -> bool:
                selector = item.get("task_selector")
                lock = expected_task_locks.get(selector)
                source = item.get("source", {})
                installed = item.get("installed", {})
                if not isinstance(lock, dict) or not isinstance(source, dict):
                    return False
                dataset = lock.get("dataset", {})
                truth = lock.get("ground_truth", {})
                source_hashes = source.get("file_hashes", {})
                installed_hashes = installed.get("file_hashes", {})
                return (
                    source.get("revision") == expected
                    and source_hashes.get("dataset") == dataset.get("sha256")
                    and source_hashes.get("ground_truth") == truth.get("sha256")
                    and installed_hashes == source_hashes
                    and item.get("task_canonical_sha256")
                    == lock.get("task_canonical_sha256")
                    and item.get("ground_truth_canonical_sha256")
                    == lock.get("ground_truth_canonical_sha256")
                    and item.get("function_doc_hashes") == lock.get("function_docs")
                    and item.get("turn_count") == lock.get("turn_count")
                    and item.get("ground_truth_call_count")
                    == lock.get("ground_truth_call_count")
                )

            proof.update(
                {
                    "resolved_revision": provenance.get("source", {}).get("revision"),
                    "task_scores": task_scores,
                    "matches": (
                        provenance.get("source", {}).get("revision") == expected
                        and provenance.get("official_scorer") == plan["official_scorer"]
                        and provenance.get("task_selectors") == expected_selectors
                        and provenance.get("persistent_thread") is True
                        and provenance.get("registered_turn_count")
                        == plan["expected_turn_count"]
                        and provenance.get("registered_boundary_count")
                        == plan["expected_boundary_count"]
                        and provenance.get("boundary_signal_count")
                        == plan["expected_boundary_count"]
                        and isinstance(task_scores, list)
                        and len(task_scores) == len(expected_selectors)
                        and all(isinstance(item.get("official_success"), bool) for item in task_scores)
                        and isinstance(task_provenance, list)
                        and [item.get("task_selector") for item in task_provenance]
                        == expected_selectors
                        and all(task_proof_matches(item) for item in task_provenance)
                    ),
                }
            )
        elif suite.startswith("bfcl_v4_multi_turn_"):
            provenance = json.loads((artifact_dir / "provenance.json").read_text())
            source = provenance["source"]
            installed = provenance["installed"]
            expected_category = plan.get("task_category")
            dataset_hash = plan.get("dataset", {}).get("sha256")
            truth_hash = plan.get("ground_truth", {}).get("sha256")
            expected_function_docs = plan.get("function_docs", {})
            proof.update(
                {
                    "resolved_revision": source["revision"],
                    "matches": (
                        source["revision"] == expected
                        and provenance.get("task_selector")
                        == plan["task_selector"]
                        and provenance.get("category") == expected_category
                        and provenance.get("long_context") is True
                        and provenance.get("official_scorer") == plan["official_scorer"]
                        and provenance.get("wheel_sha256") == plan.get("wheel_sha256")
                        and source.get("file_hashes") == installed.get("file_hashes")
                        and source.get("file_hashes", {}).get("dataset") == dataset_hash
                        and source.get("file_hashes", {}).get("ground_truth") == truth_hash
                        and provenance.get("function_doc_hashes") == expected_function_docs
                        and provenance.get("source_function_doc_hashes")
                        == expected_function_docs
                        and provenance.get("installed_function_doc_hashes")
                        == expected_function_docs
                        and provenance.get("task_canonical_sha256")
                        == plan.get("task_canonical_sha256")
                        and provenance.get("ground_truth_canonical_sha256")
                        == plan.get("ground_truth_canonical_sha256")
                        and provenance.get("turn_count") == plan.get("expected_turn_count")
                        and provenance.get("ground_truth_call_count")
                        == plan.get("ground_truth_call_count")
                        and provenance.get("executor_semantics")
                        == plan.get("executor_semantics")
                        and installed.get("wheel_sha256")
                        == plan.get("wheel_sha256")
                        and provenance.get("provider_turn_count", 0)
                        >= plan["expected_turn_count"]
                        and len(provenance.get("observed_idle_seconds", []))
                        == plan["expected_turn_count"]
                        and provenance.get("boundary_signal_count")
                        == plan.get("expected_boundary_count")
                    ),
                }
            )
    except (KeyError, OSError, json.JSONDecodeError, TypeError) as error:
        proof["error"] = str(error)
    return proof


def artifact_manifest(root: Path) -> dict[str, Any]:
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            files.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "bytes": path.stat().st_size,
                    "sha256": sha256(path),
                }
            )
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return {
        "file_count": len(files),
        "tree_sha256": hashlib.sha256(encoded).hexdigest(),
        "files": files,
    }


def expected_provider_sessions(
    suite: str, artifact_dir: Path, result: dict[str, Any]
) -> int | None:
    if suite in {
        "terminal_bench_harbor",
        "browsergym_miniwob",
        "browsergym_miniwob_long_horizon",
        "bfcl_v4_multi_turn_long_context",
        "bfcl_v4_multi_turn_long_horizon",
    }:
        return 1 if isinstance(result.get("official_success"), bool) else None
    if suite == "tau2_mock":
        try:
            summary = json.loads((artifact_dir / "driver_summary.json").read_text())
            fingerprints = summary["thread_fingerprints"]
            return len(fingerprints) if fingerprints else None
        except (OSError, KeyError, TypeError, json.JSONDecodeError):
            return None
    return None


def relay_proof(
    path: Path,
    expected_sessions: int | None,
    metrics_value: dict[str, Any],
) -> dict[str, Any]:
    try:
        ledger = json.loads(path.read_text())
        events = ledger["events"]
        policy = ledger.get("policy")
        keep_warm = policy == "keep_warm"
        marker_phase_mode = ledger.get("marker_phase_mode", "single_flip")
        no_marker_mode = marker_phase_mode == "none"
        marker_evidence = (
            int(ledger.get("schema_version", 0)) >= 4 and not no_marker_mode
        )

        def valid_marker_phase(value: Any, *, allow_initial_a: bool = True) -> bool:
            if not isinstance(value, str):
                return False
            if no_marker_mode:
                return value == "none"
            if marker_phase_mode == "stable":
                return value == "A"
            if marker_phase_mode == "per_boundary":
                # The initial and any same-turn foreground requests precede
                # the first authenticated boundary and remain in the stable
                # phase A. Boundary resumes then rotate to P###. Both are
                # valid per-boundary ledger phases; rejecting A marks the
                # otherwise complete initial requests unsafe.
                return (allow_initial_a and value == "A") or bool(
                    re.fullmatch(r"P[0-9]{3}", value)
                )
            return value in {"A", "B"}

        def event_marker_phase_valid(index: int, event: dict[str, Any]) -> bool:
            if marker_phase_mode != "per_boundary":
                return valid_marker_phase(event.get("control_marker_phase"))
            # Once a boundary resume has occurred, phase A is no longer a
            # valid foreground phase. This keeps the fix scoped to the
            # initial/pre-boundary requests rather than accepting a replayed
            # A after a P### rotation.
            allow_initial_a = not any(
                prior.get("classification") == "foreground_resume_after_idle"
                for prior in events[:index]
            )
            return valid_marker_phase(
                event.get("control_marker_phase"), allow_initial_a=allow_initial_a
            )

        def no_marker_event_safe(event: dict[str, Any]) -> bool:
            cache = event.get("cache_control_proof")
            return bool(
                event.get("control_marker_applied") is False
                and event.get("rewritten") is False
                and event.get("request_semantics_preserved") is True
                and event.get("prompt_content_preserved") is True
                and event.get("prompt_cache_key_rotated") is not True
                and event.get("prompt_cache_key_rewritten") is False
                and event.get("control_marker_phase") == "none"
                and event.get("control_marker_changed") is False
                and all(
                    event.get(field) is None
                    for field in (
                        "control_marker_digest",
                        "control_marker_location",
                        "control_marker_byte_length",
                        "control_marker_token_length",
                        "control_marker_token_length_method",
                    )
                )
                and event.get("request_bytes") == event.get("forwarded_request_bytes")
                and isinstance(cache, dict)
                and cache.get("available") is True
                and cache.get("prompt_cache_key_present") is True
                and cache.get("prompt_cache_key_digest")
                == event.get("prompt_cache_key_digest")
                and cache.get("control_marker_present") is False
                and cache.get("control_marker_digest") is None
                and cache.get("control_marker_location") is None
                and cache.get("control_marker_byte_length") is None
                and cache.get("control_marker_token_length") is None
                and cache.get("control_marker_token_length_method") is None
                and cache.get("suffix_marker_present") is False
            )

        unsafe = [
            event
            for index, event in enumerate(events)
            if not event.get("complete")
            or event.get("control_marker_applied")
            is not (False if no_marker_mode else True)
            or (
                event.get("upstream_status") is not None
                and not 200 <= int(event["upstream_status"]) < 300
            )
            or (
                event.get("classification", "").startswith("background_")
                and event.get("rewritten") is not False
            )
            or (
                event.get("classification") == "foreground_resume_after_idle"
                and marker_phase_mode not in {"stable", "none"}
                and event.get("rewritten") is not (not keep_warm)
            )
            or (no_marker_mode and not no_marker_event_safe(event))
            or (
                marker_evidence
                and event.get("classification", "").startswith("foreground_")
                and event.get("prompt_content_preserved") is not True
            )
            or (
                marker_evidence
                and event.get("classification", "").startswith("foreground_")
                and (
                    not event_marker_phase_valid(index, event)
                    or not isinstance(event.get("control_marker_digest"), str)
                    or event.get("control_marker_location")
                    not in {"instructions", "developer", "input.developer", "messages.developer"}
                    or int(event.get("control_marker_byte_length", -1)) <= 0
                    or int(event.get("control_marker_token_length", -1)) <= 0
                    or event.get("control_marker_token_length_method")
                    != "fixed_ascii_codepoint_length"
                    or not isinstance(event.get("task_payload_digest"), str)
                    or not isinstance(event.get("tool_relationship_digest"), str)
                )
            )
        ]
        sessions = {
            event["session_tag"]
            for event in events
            if event.get("session_tag")
            and event.get("classification", "").startswith("foreground_")
        }
        resumes = [
            event
            for event in events
            if event.get("classification") == "foreground_resume_after_idle"
        ]
        boundary_signals = ledger.get("boundary_signals", [])
        boundary_sequences = [
            signal.get("sequence")
            for signal in boundary_signals
            if isinstance(signal, dict)
        ]
        after_idle_sequences = [event.get("boundary_sequence") for event in resumes]
        unsignaled_after_idle = sum(sequence is None for sequence in after_idle_sequences)
        provider_events = [
            event
            for event in metrics_value.get("events", [])
            if (event.get("event_kind"), event.get("outcome"))
            != ("checkpoint", "economic_reject")
        ]
        classifications_to_kinds = {
            "foreground_initial": "request",
            "foreground_resume_before_idle": "request",
            "foreground_resume_after_idle": "request",
            "background_checkpoint": "checkpoint",
            "background_keep_warm": "keep_warm",
        }
        aligned = len(provider_events) == len(events) and all(
            classifications_to_kinds.get(relay_event.get("classification"))
            == provider_event.get("event_kind")
            for relay_event, provider_event in zip(events, provider_events, strict=True)
        )
        initial_cache_reads: dict[str, int] = {}
        forced_cache_observations = []
        retained_cache_observations = []
        previous_foreground: dict[str, dict[str, Any]] = {}
        key_digests: set[str] = set()
        key_phase_stable = True
        marker_phase_digests: dict[str, str] = {}
        marker_phase_stable = True
        seen_marker_phases: set[str] = set()
        marker_phase_order: list[str] = []
        marker_flip_events: list[dict[str, Any]] = []
        marker_lengths: dict[str, tuple[int, int]] = {}

        def provider_cache_hit_ratio(provider_event: dict[str, Any]) -> float | None:
            value = provider_event.get("cache_hit_ratio")
            if value is not None:
                try:
                    return float(value)
                except (TypeError, ValueError):
                    return None
            try:
                input_tokens = int(provider_event["input_tokens"])
                cache_reads = int(provider_event["cache_read_tokens"])
            except (TypeError, ValueError, KeyError):
                return None
            return cache_reads / input_tokens if input_tokens else None

        for index, relay_event in enumerate(events):
            if not relay_event.get("classification", "").startswith("foreground_"):
                continue
            key_digest = relay_event.get("prompt_cache_key_digest")
            if not isinstance(key_digest, str):
                key_phase_stable = False
            else:
                key_digests.add(key_digest)
            if relay_event.get("prompt_cache_key_rotated") is True:
                key_phase_stable = False
            if no_marker_mode or not marker_evidence:
                continue
            phase = relay_event.get("control_marker_phase")
            digest = relay_event.get("control_marker_digest")
            if not event_marker_phase_valid(index, relay_event) or not isinstance(
                digest, str
            ):
                marker_phase_stable = False
                continue
            if not marker_phase_order or marker_phase_order[-1] != phase:
                marker_phase_order.append(phase)
                if phase in seen_marker_phases:
                    marker_phase_stable = False
                seen_marker_phases.add(phase)
            previous_digest = marker_phase_digests.setdefault(phase, digest)
            if previous_digest != digest:
                marker_phase_stable = False
            try:
                lengths = (
                    int(relay_event["control_marker_byte_length"]),
                    int(relay_event["control_marker_token_length"]),
                )
            except (KeyError, TypeError, ValueError):
                marker_phase_stable = False
            else:
                previous_lengths = marker_lengths.setdefault(phase, lengths)
                if previous_lengths != lengths:
                    marker_phase_stable = False
            if relay_event.get("control_marker_changed") is True:
                marker_flip_events.append(relay_event)

        if aligned:
            for relay_event, provider_event in zip(
                events, provider_events, strict=True
            ):
                classification = relay_event.get("classification")
                session_tag = relay_event.get("session_tag")
                cache_reads = int(provider_event["cache_read_tokens"])
                if classification == "foreground_initial" and session_tag:
                    initial_cache_reads[session_tag] = cache_reads
                elif classification == "foreground_resume_after_idle" and session_tag:
                    floor = initial_cache_reads.get(session_tag)
                    cache_growth = (
                        None if floor is None else max(0, cache_reads - floor)
                    )
                    prior = previous_foreground.get(session_tag)
                    current_ratio = provider_cache_hit_ratio(provider_event)
                    prior_ratio = (
                        None if prior is None else prior.get("cache_hit_ratio")
                    )
                    marker_changed = relay_event.get("control_marker_changed") is True
                    observation = {
                        "relay_sequence": relay_event["sequence"],
                        "initial_cache_read_floor_tokens": floor,
                        "provider_cache_read_tokens": cache_reads,
                        "retained_session_cache_growth_tokens": cache_growth,
                        "prompt_cache_key_phase": relay_event.get("prompt_cache_key_phase"),
                        "prompt_cache_key_rotated": relay_event.get(
                            "prompt_cache_key_rotated"
                        )
                        is True,
                        "control_marker_phase": relay_event.get("control_marker_phase"),
                        "control_marker_digest": relay_event.get("control_marker_digest"),
                        "control_marker_changed": marker_changed,
                        "control_marker_location": relay_event.get("control_marker_location"),
                        "control_marker_byte_length": relay_event.get(
                            "control_marker_byte_length"
                        ),
                        "control_marker_token_length": relay_event.get(
                            "control_marker_token_length"
                        ),
                        "provider_cache_hit_ratio": current_ratio,
                        "pre_burst_cache_hit_ratio": prior_ratio,
                        "strict_ratio_collapse": bool(
                            marker_changed
                            and prior_ratio is not None
                            and current_ratio is not None
                            and current_ratio < prior_ratio
                        ),
                        "cache_write_accounting": (
                            "not_exposed_or_zero"
                            if int(provider_event.get("cache_write_tokens", 0)) == 0
                            else "provider_reported_positive"
                        ),
                    }
                    if keep_warm:
                        observation["observed_cache_retention"] = (
                            cache_growth is not None and cache_growth > 0
                        )
                        retained_cache_observations.append(observation)
                    else:
                        observation["observed_cache_burst"] = bool(
                            marker_changed
                            and cache_reads == 0
                            and prior is not None
                            and int(prior.get("cache_read_tokens", 0)) > 0
                        )
                        forced_cache_observations.append(observation)
                if classification.startswith("foreground_") and session_tag:
                    previous_foreground[session_tag] = {
                        "cache_read_tokens": cache_reads,
                        "cache_hit_ratio": provider_cache_hit_ratio(provider_event),
                    }
        marker_flips = [
            observation
            for observation in forced_cache_observations
            if observation["control_marker_changed"]
        ]
        if no_marker_mode:
            expected_flips = 0
            post_flip_reuse = False
            provider_cache_burst_verified = False
        elif marker_phase_mode == "stable":
            expected_flips = 0
            post_flip_reuse = False
            provider_cache_burst_verified = False
        elif marker_phase_mode == "per_boundary":
            expected_flips = len(boundary_signals)
            post_flip_reuse = bool(
                marker_flips
                and any(
                    observation["relay_sequence"] > flip["relay_sequence"]
                    and observation["control_marker_phase"]
                    != flip["control_marker_phase"]
                    and observation["provider_cache_read_tokens"] > 0
                    for flip in marker_flips
                    for observation in forced_cache_observations
                )
            )
            all_flip_phases_unique = len(
                {observation["control_marker_phase"] for observation in marker_flips}
            ) == len(marker_flips)
            provider_cache_burst_verified = bool(
                marker_evidence
                and len(marker_flips) == expected_flips
                and all_flip_phases_unique
                and all(observation["observed_cache_burst"] for observation in marker_flips)
                and all(
                    observation["strict_ratio_collapse"] for observation in marker_flips
                )
                and post_flip_reuse
            )
        else:
            expected_flips = 1
            post_flip_reuse = bool(
                marker_flips
                and any(
                    observation["relay_sequence"] > marker_flips[0]["relay_sequence"]
                    and observation["control_marker_phase"] == "B"
                    and observation["provider_cache_read_tokens"] > 0
                    for observation in forced_cache_observations
                )
            )
            provider_cache_burst_verified = bool(
                marker_evidence
                and len(marker_flips) == 1
                and marker_flips[0]["observed_cache_burst"]
                and marker_flips[0]["strict_ratio_collapse"]
                and post_flip_reuse
                and all(
                    observation["control_marker_phase"] == "B"
                    for observation in forced_cache_observations
                    if observation["relay_sequence"] >= marker_flips[0]["relay_sequence"]
                )
            )
        if not marker_evidence and not no_marker_mode:
            provider_cache_burst_verified = bool(
                not keep_warm
                and forced_cache_observations
                and all(
                    observation["retained_session_cache_growth_tokens"] == 0
                    for observation in forced_cache_observations
                )
            )
        no_marker_evidence = bool(
            no_marker_mode
            and ledger.get("no_marker_passthrough") is True
            and events
            and all(no_marker_event_safe(event) for event in events)
        )
        marker_lengths_equal = bool(
            marker_lengths and len(set(marker_lengths.values())) == 1
        )
        marker_shape_safe = (
            no_marker_evidence
            if no_marker_mode
            else (
                len(marker_flips) == expected_flips
                and marker_lengths_equal
                and (
                    (
                        marker_phase_mode == "stable"
                        and len(marker_lengths) == 1
                    )
                    or marker_phase_mode == "per_boundary"
                    or (
                        marker_flips
                        and marker_flips[0]["control_marker_phase"] == "B"
                        and marker_lengths.get("A") == marker_lengths.get("B")
                    )
                )
            )
        )
        provider_cache_retention_verified = bool(
            keep_warm
            and retained_cache_observations
            and all(
                observation["observed_cache_retention"]
                for observation in retained_cache_observations
            )
            and any(
                event.get("classification") == "background_keep_warm"
                for event in events
            )
        )
        stable_prompt_proof = bool(
            (
                no_marker_evidence
                and key_phase_stable
                and len(key_digests) == 1
            )
            if no_marker_mode
            else (
                marker_evidence
                and marker_phase_mode == "stable"
                and marker_shape_safe
                and not marker_flips
                and len(marker_phase_digests) == 1
            )
        )
        matches_sessions = (
            expected_sessions is not None and len(sessions) == expected_sessions
        )
        safe = bool(
            ledger.get("safe_for_outcomes") is True
            and ledger.get("cash_burst_session_identity_preserved") is True
            and ledger.get("retained_request_bodies") is False
            and ledger.get("retained_response_bodies") is False
            and ledger.get("retained_headers") is False
            and not unsafe
            and resumes
            and matches_sessions
            and aligned
            and unsignaled_after_idle == 0
            and (
                (
                    no_marker_mode
                    and key_phase_stable
                    and len(key_digests) == 1
                )
                or (
                    not no_marker_mode
                    and (
                        not marker_evidence
                        or key_phase_stable and len(key_digests) == 1
                    )
                )
            )
            and (not marker_evidence or marker_phase_stable)
            and (not marker_evidence or marker_shape_safe)
            and (
                provider_cache_retention_verified
                if keep_warm
                else stable_prompt_proof
                if marker_phase_mode in {"stable", "none"}
                else provider_cache_burst_verified
            )
        )
        return {
            "available": True,
            "safe_for_outcomes": safe,
            "expected_provider_sessions": expected_sessions,
            "observed_provider_sessions": len(sessions),
            "boundary_signal_count": len(boundary_signals),
            "boundary_sequences": boundary_sequences,
            "after_idle_boundary_sequences": after_idle_sequences,
            "unsignaled_after_idle_count": unsignaled_after_idle,
            "forced_resume_count": len(resumes),
            "provider_event_alignment": aligned,
            "provider_cache_burst_verified": provider_cache_burst_verified,
            "stable_prompt_proof": stable_prompt_proof,
            "prompt_cache_key_rotation_verified": bool(
                (marker_evidence or no_marker_mode)
                and key_phase_stable
                and len(key_digests) == 1
            ),
            "prompt_cache_key_phase_stable": key_phase_stable,
            "prompt_cache_key_stable": bool(key_phase_stable and len(key_digests) == 1),
            "control_marker_phase_stable": marker_phase_stable,
            "control_marker_flip_verified": (
                False
                if no_marker_mode
                else (
                    bool(marker_evidence and not marker_flips)
                    if marker_phase_mode == "stable"
                    else bool(
                        marker_evidence
                        and len(marker_flips) == expected_flips
                        and (
                            marker_phase_mode == "per_boundary"
                            or (
                                marker_flips
                                and marker_flips[0]["control_marker_phase"] == "B"
                                and marker_lengths.get("A") == marker_lengths.get("B")
                            )
                        )
                    )
                )
            ),
            "control_marker_lengths_equal": bool(
                marker_lengths_equal
            ),
            "control_marker_absent_verified": no_marker_evidence,
            "no_marker_passthrough_verified": no_marker_evidence,
            "marker_phase_mode": marker_phase_mode,
            "marker_phase_order": marker_phase_order,
            "control_marker_flip_observations": marker_flips,
            "provider_cache_write_accounting": (
                "not_exposed_or_zero"
                if all(
                    int(event.get("cache_write_tokens", 0)) == 0
                    for event in metrics_value.get("events", [])
                )
                else "provider_reported_positive"
            ),
            "provider_cache_retention_verified": provider_cache_retention_verified,
            "forced_cache_observations": forced_cache_observations,
            "retained_cache_observations": retained_cache_observations,
            "classification_counts": dict(
                Counter(event.get("classification") for event in events)
            ),
            "unsafe_event_count": len(unsafe),
            "ledger": ledger,
        }
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        return {
            "available": False,
            "safe_for_outcomes": False,
            "error": str(error),
        }


def registered_plan(preregistration: dict[str, Any]) -> list[dict[str, Any]]:
    if preregistration.get("schema_version") == 10:
        suite = preregistration["suites"][0]
        plan: list[dict[str, Any]] = []
        for repeat in range(preregistration["repetitions"]):
            seed = preregistration["seeds"][repeat]
            policy_order = preregistration["policy_latin_square"][
                repeat % len(preregistration["policy_latin_square"])
            ]
            for policy in policy_order:
                trajectory_id = (
                    f"{suite['name']}.r{repeat}.forced_cache_burst.{policy}"
                )
                plan.append(
                    {
                        "campaign_schema_version": 10,
                        "trajectory_id": trajectory_id,
                        "suite": suite["name"],
                        "suite_index": 0,
                        "repeat": repeat,
                        "seed": seed,
                        "condition": "forced_cache_burst",
                        "policy": policy,
                        "revision": suite["revision"],
                        "release": suite["release"],
                        "task_selector": suite["task_selectors"][0],
                        "task_selectors": suite["task_selectors"],
                        "task_locks": suite["task_locks"],
                        "official_scorer": suite["official_scorer"],
                        "expected_turn_count": suite["expected_turn_count"],
                        "ground_truth_call_count": suite["ground_truth_call_count"],
                        "expected_boundary_count": suite["expected_boundary_count"],
                        "task_category": suite["task_category"],
                        "long_context": suite["long_context"],
                        "dataset": suite.get("dataset"),
                        "ground_truth": suite.get("ground_truth"),
                        "function_docs": suite.get("function_docs"),
                        "wheel_sha256": suite.get("wheel_sha256"),
                        "executor_semantics": suite.get("executor_semantics"),
                    }
                )
        if len(plan) != preregistration["registered_trajectory_count"]:
            raise ValueError("schema-10 trajectory count disagrees with campaign design")
        return plan
    if preregistration.get("schema_version") == 11:
        suite = preregistration["suites"][0]
        plan: list[dict[str, Any]] = []
        for repeat in range(preregistration["repetitions"]):
            seed = preregistration["seeds"][repeat]
            policy_order = preregistration["policy_latin_square"][
                repeat % len(preregistration["policy_latin_square"])
            ]
            for policy in policy_order:
                trajectory_id = (
                    f"{suite['name']}.r{repeat}.forced_cache_burst.{policy}"
                )
                plan.append(
                    {
                        "campaign_schema_version": 11,
                        "trajectory_id": trajectory_id,
                        "suite": suite["name"],
                        "suite_index": 0,
                        "repeat": repeat,
                        "seed": seed,
                        "condition": "forced_cache_burst",
                        "policy": policy,
                        "revision": suite["revision"],
                        "release": suite["release"],
                        "task_selector": suite["task_selectors"][0],
                        "task_selectors": suite["task_selectors"],
                        "task_locks": suite["task_locks"],
                        "official_scorer": suite["official_scorer"],
                        "expected_turn_count": suite["expected_turn_count"],
                        "ground_truth_call_count": suite["ground_truth_call_count"],
                        "expected_boundary_count": suite["expected_boundary_count"],
                        "task_category": suite["task_category"],
                        "long_context": suite["long_context"],
                        "dataset": suite.get("dataset"),
                        "ground_truth": suite.get("ground_truth"),
                        "function_docs": suite.get("function_docs"),
                        "wheel_sha256": suite.get("wheel_sha256"),
                        "executor_semantics": suite.get("executor_semantics"),
                    }
                )
        if len(plan) != preregistration["registered_trajectory_count"]:
            raise ValueError("schema-11 trajectory count disagrees with campaign design")
        return plan
    if preregistration.get("schema_version") in (12, 13, 14, 15, 16):
        suite = preregistration["suites"][0]
        schema_version = int(preregistration["schema_version"])
        plan: list[dict[str, Any]] = []
        condition = (
            "one_hour_idle_boundary"
            if schema_version in {15, 16}
            else "natural_expiry_probe"
        )
        for repeat in range(preregistration["repetitions"]):
            seed = preregistration["seeds"][repeat]
            policy_order = preregistration["policy_latin_square"][
                repeat % len(preregistration["policy_latin_square"])
            ]
            for policy in policy_order:
                trajectory_id = f"{suite['name']}.r{repeat}.{condition}.{policy}"
                plan.append(
                    {
                        "campaign_schema_version": schema_version,
                        "trajectory_id": trajectory_id,
                        "suite": suite["name"],
                        "suite_index": 0,
                        "repeat": repeat,
                        "seed": seed,
                        "condition": condition,
                        "policy": policy,
                        "revision": suite["revision"],
                        "release": suite["release"],
                        "task_selector": suite["task_selectors"][0],
                        "task_selectors": suite["task_selectors"],
                        "task_locks": suite["task_locks"],
                        "official_scorer": suite["official_scorer"],
                        "expected_turn_count": suite["expected_turn_count"],
                        "ground_truth_call_count": suite["ground_truth_call_count"],
                        "expected_boundary_count": suite["expected_boundary_count"],
                        "task_category": suite["task_category"],
                        "long_context": suite["long_context"],
                        "dataset": suite.get("dataset"),
                        "ground_truth": suite.get("ground_truth"),
                        "function_docs": suite.get("function_docs"),
                        "wheel_sha256": suite.get("wheel_sha256"),
                        "executor_semantics": suite.get("executor_semantics"),
                    }
                )
        if len(plan) != preregistration["registered_trajectory_count"]:
            raise ValueError("schema-12 trajectory count disagrees with campaign design")
        return plan
    plan: list[dict[str, Any]] = []
    suites = preregistration["suites"]
    for repeat in range(preregistration["repetitions"]):
        seed = preregistration["seeds"][repeat]
        conditions = preregistration["condition_order_by_repeat"][repeat]
        for suite_index, suite in enumerate(suites):
            policy_order = preregistration["policy_latin_square"][
                (suite_index + repeat) % len(preregistration["policy_latin_square"])
            ]
            for condition in conditions:
                for policy in policy_order:
                    trajectory_id = f"{suite['name']}.r{repeat}.{condition}.{policy}"
                    plan.append(
                        {
                            "campaign_schema_version": preregistration["schema_version"],
                            "trajectory_id": trajectory_id,
                            "suite": suite["name"],
                            "suite_index": suite_index,
                            "repeat": repeat,
                            "seed": seed,
                            "condition": condition,
                            "policy": policy,
                            "revision": suite["revision"],
                            "release": suite["release"],
                            "task_selector": suite["task_selector"],
                            "official_scorer": suite["official_scorer"],
                            "expected_turn_count": suite.get("expected_turn_count"),
                            "ground_truth_call_count": suite.get("ground_truth_call_count"),
                            "expected_boundary_count": suite.get("expected_boundary_count"),
                            "task_category": suite.get("task_category"),
                            "long_context": suite.get("long_context"),
                            "dataset": suite.get("dataset"),
                            "ground_truth": suite.get("ground_truth"),
                            "task_canonical_sha256": suite.get("task_canonical_sha256"),
                            "ground_truth_canonical_sha256": suite.get(
                                "ground_truth_canonical_sha256"
                            ),
                            "function_docs": suite.get("function_docs"),
                            "wheel_sha256": suite.get("wheel_sha256"),
                            "executor_semantics": suite.get("executor_semantics"),
                        }
                    )
    if len(plan) != preregistration["registered_trajectory_count"]:
        raise ValueError("registered trajectory count disagrees with campaign design")
    return plan


def _verify_schema10_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
    if preregistration.get("registered_before_outcomes") is not True:
        raise ValueError("schema-10 campaign was not preregistered")
    if preregistration.get("policies") != ["none", "adaptive"]:
        raise ValueError("schema-10 policy pair drifted")
    conditions = preregistration.get("conditions")
    if (
        not isinstance(conditions, list)
        or len(conditions) != 1
        or not isinstance(conditions[0], dict)
        or conditions[0].get("name") != "forced_cache_burst"
        or not isinstance(conditions[0].get("description"), str)
        or not conditions[0]["description"]
    ):
        raise ValueError("schema-10 condition registration drifted")
    if preregistration.get("repetitions") != 3 or preregistration.get(
        "registered_trajectory_count"
    ) != 6:
        raise ValueError("schema-10 campaign must register three paired repeats")
    if preregistration.get("seeds") != [17, 42, 73]:
        raise ValueError("schema-10 seeds drifted")
    if preregistration.get("policy_latin_square") != [["none", "adaptive"], ["adaptive", "none"]]:
        raise ValueError("schema-10 arm order drifted")
    suites = preregistration.get("suites")
    if not isinstance(suites, list) or len(suites) != 1:
        raise ValueError("schema-10 must register one persistent BFCL session")
    suite = suites[0]
    selectors = suite.get("task_selectors")
    expected_selectors = [
        "multi_turn_long_context/multi_turn_long_context_109",
        "multi_turn_long_context/multi_turn_long_context_110",
        "multi_turn_base/multi_turn_base_131",
    ]
    if suite.get("name") != "bfcl_v4_multi_turn_long_horizon" or selectors != expected_selectors:
        raise ValueError("schema-10 BFCL task session drifted")
    if suite.get("expected_turn_count") != 20 or suite.get("expected_boundary_count") != 19:
        raise ValueError("schema-10 BFCL horizon must be 20 turns and 19 boundaries")
    source = next(
        (
            item
            for item in source_lock.get("sources", [])
            if item.get("suite") == "bfcl_v4_multi_turn"
        ),
        None,
    )
    if source is None or (source.get("url"), source.get("commit"), source.get("release")) != (
        suite.get("official_repository"),
        suite.get("revision"),
        suite.get("release"),
    ):
        raise ValueError("schema-10 BFCL source lock drifted")
    locks = suite.get("task_locks")
    if not isinstance(locks, dict) or set(locks) != set(expected_selectors):
        raise ValueError("schema-10 task locks are incomplete")
    total_turns = 0
    total_boundaries = 0
    for selector in expected_selectors:
        registered = source.get("registered_tasks", {}).get(selector)
        lock = locks.get(selector)
        if not isinstance(registered, dict) or not isinstance(lock, dict):
            raise ValueError(f"schema-10 task lock drifted: {selector}")
        for field in (
            "dataset",
            "ground_truth",
            "task_canonical_sha256",
            "ground_truth_canonical_sha256",
            "function_docs",
            "long_context",
            "turn_count",
            "ground_truth_call_count",
            "expected_boundary_count",
            "official_scorer",
            "executor_semantics",
        ):
            if lock.get(field) != registered.get(field):
                raise ValueError(f"schema-10 task lock {field} drifted: {selector}")
        total_turns += int(lock["turn_count"])
        total_boundaries += int(lock["expected_boundary_count"])
    if total_turns != 20 or total_boundaries != 17:
        raise ValueError("schema-10 task turn metadata drifted")
    boundary = preregistration.get("explicit_boundary_control", {})
    if boundary.get("expected_signals") != {"bfcl_v4_multi_turn_long_horizon": 19}:
        raise ValueError("schema-10 boundary count drifted")
    if boundary.get("expected_boundary_sequences") != list(range(1, 20)):
        raise ValueError("schema-10 boundary sequence registration drifted")
    burst = preregistration.get("controlled_cache_burst", {})
    if burst.get("marker_phase_mode") != "per_boundary":
        raise ValueError("schema-10 marker phases must change per boundary")
    if burst.get("natural_ttl_claim") is not False:
        raise ValueError("schema-10 must not claim natural provider TTL")
    if burst.get("stable_prompt_cache_key") is not True:
        raise ValueError("schema-10 must keep one caller cache key")
    mechanism = preregistration.get("idle_mechanism", {})
    for key in ("idle_seconds", "cash_burst_ttl_seconds", "background_settle_seconds"):
        if not isinstance(mechanism.get(key), (int, float)) or mechanism[key] <= 0:
            raise ValueError("schema-10 idle mechanism is invalid")


def _verify_schema11_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
    """Verify the narrowed two-task schema-11 pilot independently of schema 10."""
    if preregistration.get("registered_before_outcomes") is not True:
        raise ValueError("schema-11 campaign was not preregistered")
    if preregistration.get("policies") != ["none", "adaptive"]:
        raise ValueError("schema-11 policy pair drifted")
    conditions = preregistration.get("conditions")
    if (
        not isinstance(conditions, list)
        or len(conditions) != 1
        or not isinstance(conditions[0], dict)
        or conditions[0].get("name") != "forced_cache_burst"
        or not isinstance(conditions[0].get("description"), str)
        or not conditions[0]["description"]
    ):
        raise ValueError("schema-11 condition registration drifted")
    if preregistration.get("repetitions") != 3 or preregistration.get(
        "registered_trajectory_count"
    ) != 6:
        raise ValueError("schema-11 campaign must register three paired repeats")
    if preregistration.get("seeds") != [17, 42, 73]:
        raise ValueError("schema-11 seeds drifted")
    if preregistration.get("policy_latin_square") != [["none", "adaptive"], ["adaptive", "none"]]:
        raise ValueError("schema-11 arm order drifted")
    suites = preregistration.get("suites")
    if not isinstance(suites, list) or len(suites) != 1:
        raise ValueError("schema-11 must register one persistent BFCL session")
    suite = suites[0]
    expected_selectors = [
        "multi_turn_long_context/multi_turn_long_context_109",
        "multi_turn_base/multi_turn_base_131",
    ]
    if suite.get("name") != "bfcl_v4_multi_turn_long_horizon" or suite.get(
        "task_selectors"
    ) != expected_selectors:
        raise ValueError("schema-11 BFCL task session drifted")
    if suite.get("expected_turn_count") != 14 or suite.get("expected_boundary_count") != 13:
        raise ValueError("schema-11 BFCL horizon must be 14 turns and 13 boundaries")
    source = next(
        (
            item
            for item in source_lock.get("sources", [])
            if item.get("suite") == "bfcl_v4_multi_turn"
        ),
        None,
    )
    if source is None or (source.get("url"), source.get("commit"), source.get("release")) != (
        suite.get("official_repository"),
        suite.get("revision"),
        suite.get("release"),
    ):
        raise ValueError("schema-11 BFCL source lock drifted")
    locks = suite.get("task_locks")
    if not isinstance(locks, dict) or set(locks) != set(expected_selectors):
        raise ValueError("schema-11 task locks are incomplete")
    total_turns = 0
    total_boundaries = 0
    for selector in expected_selectors:
        registered = source.get("registered_tasks", {}).get(selector)
        lock = locks.get(selector)
        if not isinstance(registered, dict) or not isinstance(lock, dict):
            raise ValueError(f"schema-11 task lock drifted: {selector}")
        for field in (
            "dataset",
            "ground_truth",
            "task_canonical_sha256",
            "ground_truth_canonical_sha256",
            "function_docs",
            "long_context",
            "turn_count",
            "ground_truth_call_count",
            "expected_boundary_count",
            "official_scorer",
            "executor_semantics",
        ):
            if lock.get(field) != registered.get(field):
                raise ValueError(f"schema-11 task lock {field} drifted: {selector}")
        total_turns += int(lock["turn_count"])
        total_boundaries += int(lock["expected_boundary_count"])
    if total_turns != 14 or total_boundaries != 12:
        raise ValueError("schema-11 task turn metadata drifted")
    boundary = preregistration.get("explicit_boundary_control", {})
    if boundary.get("expected_signals") != {"bfcl_v4_multi_turn_long_horizon": 13}:
        raise ValueError("schema-11 boundary count drifted")
    if boundary.get("expected_boundary_sequences") != list(range(1, 14)):
        raise ValueError("schema-11 boundary sequence registration drifted")
    burst = preregistration.get("controlled_cache_burst", {})
    if burst.get("marker_phase_mode") != "per_boundary":
        raise ValueError("schema-11 marker phases must change per boundary")
    if burst.get("natural_ttl_claim") is not False:
        raise ValueError("schema-11 must not claim natural provider TTL")
    if burst.get("stable_prompt_cache_key") is not True:
        raise ValueError("schema-11 must keep one caller cache key")
    mechanism = preregistration.get("idle_mechanism", {})
    for key in ("idle_seconds", "cash_burst_ttl_seconds", "background_settle_seconds"):
        if not isinstance(mechanism.get(key), (int, float)) or mechanism[key] <= 0:
            raise ValueError("schema-11 idle mechanism is invalid")


def _verify_schema12_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
    """Verify the immutable natural-expiry probe without weakening schema 11."""
    # Schema 12 intentionally retains the exact source/task/session locks from
    # schema 11.  Reuse that narrow structural check on an in-memory copy, then
    # apply the new natural-expiry and stable-lineage gates below.
    legacy = json.loads(json.dumps(preregistration))
    legacy["schema_version"] = 11
    legacy["conditions"] = [
        {
            "name": "forced_cache_burst",
            "description": "schema-12 structural compatibility check",
        }
    ]
    legacy.setdefault("controlled_cache_burst", {})["marker_phase_mode"] = "per_boundary"
    legacy.get("idle_mechanism", {}).pop("boundary_wait_seconds", None)
    _verify_schema11_registration(legacy, source_lock)

    if preregistration.get("schema_version") != 12:
        raise ValueError("schema-12 registration version drifted")
    conditions = preregistration.get("conditions")
    if (
        not isinstance(conditions, list)
        or len(conditions) != 1
        or not isinstance(conditions[0], dict)
        or conditions[0].get("name") != "natural_expiry_probe"
        or not isinstance(conditions[0].get("description"), str)
        or not conditions[0]["description"]
    ):
        raise ValueError("schema-12 natural-expiry condition drifted")
    boundary = preregistration.get("explicit_boundary_control", {})
    if boundary.get("expected_signals") != {"bfcl_v4_multi_turn_long_horizon": 13}:
        raise ValueError("schema-12 boundary count drifted")
    if boundary.get("expected_boundary_sequences") != list(range(1, 14)):
        raise ValueError("schema-12 boundary sequence registration drifted")
    burst = preregistration.get("controlled_cache_burst", {})
    if burst.get("marker_phase_mode") != "stable":
        raise ValueError("schema-12 must keep one stable marker phase")
    if burst.get("stable_prompt_content") is not True:
        raise ValueError("schema-12 must preserve prompt content")
    if burst.get("stable_prompt_cache_key") is not True:
        raise ValueError("schema-12 must keep one caller cache key")
    if burst.get("natural_ttl_claim") is not False:
        raise ValueError("schema-12 must not claim a provider TTL")
    mechanism = preregistration.get("idle_mechanism", {})
    for key in (
        "idle_seconds",
        "cash_burst_ttl_seconds",
        "cash_burst_safety_margin_seconds",
        "background_settle_seconds",
        "scheduler_jitter_margin_seconds",
        "natural_expiry_wait_seconds",
        "arm_timeout_seconds",
    ):
        if not isinstance(mechanism.get(key), (int, float)) or mechanism[key] <= 0:
            raise ValueError("schema-12 idle mechanism is invalid")
    waits = mechanism.get("boundary_wait_seconds")
    if (
        not isinstance(waits, list)
        or len(waits) != 13
        or any(
            isinstance(wait, bool)
            or not isinstance(wait, (int, float))
            or wait < 0
            for wait in waits
        )
    ):
        raise ValueError("schema-12 boundary waits are invalid")
    scheduler_safe_wait = (
        float(mechanism["cash_burst_ttl_seconds"])
        + float(mechanism["cash_burst_safety_margin_seconds"])
        + float(mechanism["scheduler_jitter_margin_seconds"])
    )
    if any(float(waits[index - 1]) < scheduler_safe_wait for index in (1, 2, 4)):
        raise ValueError(
            "schema-12 warm and compaction waits must exceed TTL, safety, and jitter margin"
        )
    if float(waits[2]) < float(mechanism["natural_expiry_wait_seconds"]):
        raise ValueError("schema-12 natural-expiry wait is shorter than registered")
    if mechanism.get("planned_wait_total_seconds") != sum(waits):
        raise ValueError("schema-12 planned wait total drifted")
    protocol = preregistration.get("natural_expiry_protocol", {})
    if protocol.get("warm_reuse_boundary_sequences") != [1, 2]:
        raise ValueError("schema-12 warm reuse boundaries drifted")
    if protocol.get("natural_expiry_boundary_sequence") != 3:
        raise ValueError("schema-12 natural-expiry boundary drifted")
    if protocol.get("compaction_boundary_sequence") != 4:
        raise ValueError("schema-12 compaction boundary drifted")
    if protocol.get("compaction_boundary_wait_seconds") != waits[3]:
        raise ValueError("schema-12 compaction boundary wait drifted")
    if protocol.get("scheduler_jitter_margin_seconds") != mechanism[
        "scheduler_jitter_margin_seconds"
    ]:
        raise ValueError("schema-12 compaction jitter margin drifted")
    if protocol.get("required_post_idle_cache_hit_reuses") != 2:
        raise ValueError("schema-12 requires two post-idle cache-hit reuses")
    if protocol.get("post_expiry_requires_cache_read_tokens") != 0:
        raise ValueError("schema-12 post-expiry cache-read gate drifted")
    if protocol.get("minimum_suffix_turns", 0) < 4:
        raise ValueError("schema-12 suffix is too short to amortize a checkpoint")
    if protocol.get("same_lineage_rule") != (
        "stable prompt cache key, stable prompt content, stable marker, and no key or marker rotation"
    ):
        raise ValueError("schema-12 same-lineage rule drifted")
    compact = preregistration.get("standalone_compaction", {})
    if compact.get("main_implementation") is not True or compact.get(
        "request_path"
    ) != "/responses/compact":
        raise ValueError("schema-12 standalone compaction route drifted")
    if compact.get("successful_compactions_at_most") != 1:
        raise ValueError("schema-12 allows more than one checkpoint")


def _verify_schema13_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
    """Verify the immutable seven-turn, 70-minute empirical-expiry attempt."""

    if preregistration.get("registered_before_outcomes") is not True:
        raise ValueError("schema-13 campaign was not preregistered")
    if preregistration.get("policies") != ["none", "adaptive"]:
        raise ValueError("schema-13 policy pair drifted")
    conditions = preregistration.get("conditions")
    if (
        not isinstance(conditions, list)
        or len(conditions) != 1
        or not isinstance(conditions[0], dict)
        or conditions[0].get("name") != "natural_expiry_probe"
        or not isinstance(conditions[0].get("description"), str)
        or not conditions[0]["description"]
    ):
        raise ValueError("schema-13 natural-expiry condition drifted")
    if preregistration.get("repetitions") != 3 or preregistration.get(
        "registered_trajectory_count"
    ) != 6:
        raise ValueError("schema-13 campaign must register three paired repeats")
    if preregistration.get("seeds") != [17, 42, 73]:
        raise ValueError("schema-13 seeds drifted")
    if preregistration.get("policy_latin_square") != [
        ["none", "adaptive"],
        ["adaptive", "none"],
    ]:
        raise ValueError("schema-13 arm order drifted")
    suites = preregistration.get("suites")
    if not isinstance(suites, list) or len(suites) != 1:
        raise ValueError("schema-13 must register one persistent BFCL session")
    suite = suites[0]
    expected_selectors = [
        "multi_turn_long_context/multi_turn_long_context_109",
    ]
    if suite.get("name") != "bfcl_v4_multi_turn_long_horizon" or suite.get(
        "task_selectors"
    ) != expected_selectors:
        raise ValueError("schema-13 BFCL task session drifted")
    if suite.get("expected_turn_count") != 7 or suite.get(
        "expected_boundary_count"
    ) != 6:
        raise ValueError("schema-13 BFCL horizon must be 7 turns and 6 boundaries")
    source = next(
        (
            item
            for item in source_lock.get("sources", [])
            if item.get("suite") == "bfcl_v4_multi_turn"
        ),
        None,
    )
    if source is None or (
        source.get("url"),
        source.get("commit"),
        source.get("release"),
    ) != (
        suite.get("official_repository"),
        suite.get("revision"),
        suite.get("release"),
    ):
        raise ValueError("schema-13 BFCL source lock drifted")
    locks = suite.get("task_locks")
    if not isinstance(locks, dict) or set(locks) != set(expected_selectors):
        raise ValueError("schema-13 task locks are incomplete")
    total_turns = 0
    total_boundaries = 0
    for selector in expected_selectors:
        registered = source.get("registered_tasks", {}).get(selector)
        lock = locks.get(selector)
        if not isinstance(registered, dict) or not isinstance(lock, dict):
            raise ValueError(f"schema-13 task lock drifted: {selector}")
        for field in (
            "dataset",
            "ground_truth",
            "task_canonical_sha256",
            "ground_truth_canonical_sha256",
            "function_docs",
            "long_context",
            "turn_count",
            "ground_truth_call_count",
            "expected_boundary_count",
            "official_scorer",
            "executor_semantics",
        ):
            if lock.get(field) != registered.get(field):
                raise ValueError(f"schema-13 task lock {field} drifted: {selector}")
        total_turns += int(lock["turn_count"])
        total_boundaries += int(lock["expected_boundary_count"])
    if total_turns != 7 or total_boundaries != 6:
        raise ValueError("schema-13 task turn metadata drifted")
    boundary = preregistration.get("explicit_boundary_control", {})
    if boundary.get("expected_signals") != {
        "bfcl_v4_multi_turn_long_horizon": 6
    }:
        raise ValueError("schema-13 boundary count drifted")
    if boundary.get("expected_boundary_sequences") != list(range(1, 7)):
        raise ValueError("schema-13 boundary sequence registration drifted")
    burst = preregistration.get("controlled_cache_burst", {})
    if burst.get("marker_phase_mode") != "stable":
        raise ValueError("schema-13 must keep one stable marker phase")
    if burst.get("stable_prompt_content") is not True:
        raise ValueError("schema-13 must preserve prompt content")
    if burst.get("stable_prompt_cache_key") is not True:
        raise ValueError("schema-13 must keep one caller cache key")
    if burst.get("natural_ttl_claim") is not False:
        raise ValueError("schema-13 must not claim a provider TTL")
    mechanism = preregistration.get("idle_mechanism", {})
    for key in (
        "idle_seconds",
        "cash_burst_ttl_seconds",
        "cash_burst_safety_margin_seconds",
        "background_settle_seconds",
        "scheduler_jitter_margin_seconds",
        "natural_expiry_wait_seconds",
        "provider_allowance_seconds_per_turn",
        "arm_timeout_seconds",
    ):
        if not isinstance(mechanism.get(key), (int, float)) or mechanism[key] <= 0:
            raise ValueError("schema-13 idle mechanism is invalid")
    waits = mechanism.get("boundary_wait_seconds")
    if waits != [65, 65, 4200, 65, 20, 20]:
        raise ValueError("schema-13 boundary waits drifted")
    if mechanism.get("planned_wait_total_seconds") != sum(waits):
        raise ValueError("schema-13 planned wait total drifted")
    if mechanism.get("natural_expiry_wait_seconds") != waits[2]:
        raise ValueError("schema-13 natural-expiry wait drifted")
    expected_timeout = int(
        sum(waits)
        + suite["expected_turn_count"]
        * mechanism["provider_allowance_seconds_per_turn"]
        + 600
    )
    if mechanism["arm_timeout_seconds"] < expected_timeout:
        raise ValueError("schema-13 arm timeout is shorter than registered allowance")
    observation = mechanism.get("provider_rate_observation")
    if (
        not isinstance(observation, dict)
        or observation.get("source_run") != "oauth-schema12-smoke-20260805-205553"
        or observation.get("registered_allowance_seconds_per_turn")
        != mechanism["provider_allowance_seconds_per_turn"]
        or float(observation.get("max_non_wait_wall_seconds_per_turn", 0)) <= 0
    ):
        raise ValueError("schema-13 provider-rate timeout observation is invalid")
    scheduler_safe_wait = (
        float(mechanism["cash_burst_ttl_seconds"])
        + float(mechanism["cash_burst_safety_margin_seconds"])
        + float(mechanism["scheduler_jitter_margin_seconds"])
    )
    if any(float(waits[index - 1]) < scheduler_safe_wait for index in (1, 2, 4)):
        raise ValueError("schema-13 warm and compaction waits are not scheduler-safe")
    protocol = preregistration.get("natural_expiry_protocol", {})
    if protocol.get("warm_reuse_boundary_sequences") != [1, 2]:
        raise ValueError("schema-13 warm reuse boundaries drifted")
    if protocol.get("natural_expiry_boundary_sequence") != 3:
        raise ValueError("schema-13 natural-expiry boundary drifted")
    if protocol.get("compaction_boundary_sequence") != 4:
        raise ValueError("schema-13 compaction boundary drifted")
    if protocol.get("compaction_boundary_wait_seconds") != waits[3]:
        raise ValueError("schema-13 compaction boundary wait drifted")
    if protocol.get("required_post_idle_cache_hit_reuses") != 2:
        raise ValueError("schema-13 requires two post-idle cache-hit reuses")
    if protocol.get("post_expiry_requires_cache_read_tokens") != 0:
        raise ValueError("schema-13 post-expiry cache-read gate drifted")
    if protocol.get("minimum_suffix_turns") != 3:
        raise ValueError("schema-13 suffix floor drifted")
    if protocol.get("natural_expiry_wait_seconds") != 4200:
        raise ValueError("schema-13 natural-expiry attempt drifted")
    if protocol.get("same_lineage_rule") != (
        "stable prompt cache key, stable prompt content, stable marker, and no key or marker rotation"
    ):
        raise ValueError("schema-13 same-lineage rule drifted")
    compact = preregistration.get("standalone_compaction", {})
    if compact.get("main_implementation") is not True or compact.get(
        "request_path"
    ) != "/responses/compact":
        raise ValueError("schema-13 standalone compaction route drifted")
    if compact.get("successful_compactions_at_most") != 1:
        raise ValueError("schema-13 allows more than one checkpoint")
    break_even = preregistration.get("analysis", {}).get("break_even", {})
    planning_reference = break_even.get("planning_reference", {})
    if (
        break_even.get("required_checkpoint_headroom_nano_usd")
        != planning_reference.get("observed_headroom_nano_usd")
        or not isinstance(
            break_even.get("required_checkpoint_headroom_nano_usd"), int
        )
        or break_even["required_checkpoint_headroom_nano_usd"] <= 0
    ):
        raise ValueError("schema-13 break-even headroom is invalid")
    extension = preregistration.get("extension", {})
    if extension.get("new_repeat_indices") != [1, 2] or extension.get(
        "smoke_pair_reused_without_rerun"
    ) is not True:
        raise ValueError("schema-13 extension must add repeats 1 and 2 only")


def _verify_schema14_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
    """Verify Schema 14's immutable workload plus its current price table."""

    # Schema 14 is intentionally the same fail-closed workload and gate set as
    # Schema 13.  Verify that structure through the frozen predecessor checks,
    # then enforce the only permitted delta: the current official price table.
    predecessor = json.loads(json.dumps(preregistration))
    predecessor["schema_version"] = 13
    _verify_schema13_registration(predecessor, source_lock)

    supersedes = preregistration.get("supersedes")
    if not isinstance(supersedes, dict) or supersedes.get("schema13") != (
        "preregistration.oauth.schema13.json"
    ) or supersedes.get("outcomes_reused") is not False:
        raise ValueError("schema-14 must explicitly invalidate schema-13 outcomes")
    prices = preregistration.get("prices_nano_usd_per_token", {}).get(
        "openai:gpt-5.6-terra"
    )
    if not isinstance(prices, dict) or {
        key: prices.get(key)
        for key in ("input", "cache_read", "cache_write", "output")
    } != {
        "input": 2000,
        "cache_read": 200,
        "cache_write": 2500,
        "output": 12000,
    }:
        raise ValueError("schema-14 price table is not current")
    price_source = "openai-gpt-5.6-2026-08-05"
    if prices.get("source_version") != price_source or prices.get("source_url") != (
        "https://developers.openai.com/api/docs/models/compare"
    ) or prices.get("cache_write_source_url") != (
        "https://platform.openai.com/docs/guides/prompt-caching"
    ):
        raise ValueError("schema-14 price source is not current")
    if preregistration.get("cache_controls", {}).get("price_source_version") != price_source:
        raise ValueError("schema-14 cache-control price source drifted")
    planning_reference = preregistration.get("analysis", {}).get(
        "break_even", {}
    ).get("planning_reference", {})
    if planning_reference != {
        "source_run": "oauth-schema12-smoke-20260805-205553",
        "observed_none_total_nano_usd": 501869200,
        "observed_adaptive_pre_checkpoint_total_nano_usd": 489316000,
        "observed_headroom_nano_usd": 12553200,
        "price_table_source_version": price_source,
    }:
        raise ValueError("schema-14 break-even planning reference drifted")
    break_even = preregistration["analysis"]["break_even"]
    if break_even.get("required_checkpoint_headroom_nano_usd") != 12553200:
        raise ValueError("schema-14 checkpoint headroom is not price-corrected")
    if break_even.get("required_checkpoint_headroom_role") != (
        "planning_context_only_not_live_admission"
    ):
        raise ValueError("schema-14 checkpoint headroom role drifted")
    admission_rule = (
        "Fail closed: provider-reported same-lineage observed reuse horizon "
        "multiplied by projected per-resume savings must exceed the full "
        "standalone checkpoint cost and configured hurdle under current prices; "
        "matched-arm headroom is planning context only."
    )
    if break_even.get("checkpoint_admission_rule") != admission_rule:
        raise ValueError("schema-14 checkpoint admission semantics drifted")
    if break_even.get("checkpoint_admission") != {
        "formula": "observed_same_lineage_reuse_horizon_resumes * projected_per_resume_savings_micro_usd > full_standalone_checkpoint_cost_micro_usd + required_savings_micro_usd + safety_margin_micro_usd",
        "observed_reuse_horizon_source": "provider-reported same-lineage post-idle reuse observations in the active session",
        "matched_arm_headroom_role": "planning_context_only",
        "offline_schema11_evidence": {
            "source_schema_version": 11,
            "source_artifact": "preregistration.oauth.schema11.json",
            "provenance": "Price-corrected planning range derived from schema-11 provider-accounted checkpoint economics; it is not a live admission observation and provides no guarantee.",
            "old_price_source_version": "openai-gpt-5.6-2026-07-29",
            "current_price_source_version": "openai-gpt-5.6-2026-08-05",
            "price_scale_from_old_table": 0.8,
            "checkpoint_cost_micro_usd_range": {"min": 146164, "max": 185474},
            "per_resume_savings_micro_usd_range": {"min": 88216, "max": 89163},
            "three_resume_gross_savings_micro_usd_range": {"min": 264648, "max": 267489},
            "three_resume_net_savings_micro_usd_range": {"min": 79174, "max": 121325},
            "no_guarantee": True,
        },
    }:
        raise ValueError("schema-14 checkpoint admission evidence drifted")


def _verify_schema15_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
    """Verify the one-hour temporal successor without reopening Schema 14."""
    if preregistration.get("schema_version") != 15:
        raise ValueError("schema-15 registration version drifted")
    if preregistration.get("registered_before_outcomes") is not True:
        raise ValueError("schema-15 campaign was not preregistered")
    supersedes = preregistration.get("supersedes")
    if not isinstance(supersedes, dict) or supersedes.get("schema14") != (
        "preregistration.oauth.schema14.json"
    ) or supersedes.get("outcomes_reused") is not False:
        raise ValueError("schema-15 must explicitly invalidate schema-14 outcomes")

    # The workload lock is inherited byte-for-byte from Schema 13/14.  Check
    # the frozen predecessor first, then require the successor to retain it.
    predecessor = json.loads(
        (ROOT / "preregistration.oauth.schema13.json").read_text()
    )
    _verify_schema13_registration(predecessor, source_lock)
    if preregistration.get("suites") != predecessor.get("suites"):
        raise ValueError("schema-15 must retain the frozen BFCL workload lock")
    if preregistration.get("policies") != ["none", "adaptive"]:
        raise ValueError("schema-15 policy pair drifted")
    if preregistration.get("repetitions") != 3 or preregistration.get(
        "registered_trajectory_count"
    ) != 6 or preregistration.get("seeds") != [17, 42, 73]:
        raise ValueError("schema-15 paired-repeat registration drifted")
    if preregistration.get("policy_latin_square") != [
        ["none", "adaptive"],
        ["adaptive", "none"],
    ]:
        raise ValueError("schema-15 arm order drifted")
    conditions = preregistration.get("conditions")
    if (
        not isinstance(conditions, list)
        or len(conditions) != 1
        or not isinstance(conditions[0], dict)
        or conditions[0].get("name") != "one_hour_idle_boundary"
        or not isinstance(conditions[0].get("description"), str)
        or not conditions[0]["description"]
    ):
        raise ValueError("schema-15 temporal condition drifted")
    boundary = preregistration.get("explicit_boundary_control", {})
    if boundary.get("expected_signals") != {
        "bfcl_v4_multi_turn_long_horizon": 6
    } or boundary.get("expected_boundary_sequences") != list(range(1, 7)):
        raise ValueError("schema-15 boundary control drifted")
    burst = preregistration.get("controlled_cache_burst", {})
    if (
        burst.get("marker_phase_mode") != "stable"
        or burst.get("stable_prompt_content") is not True
        or burst.get("stable_prompt_cache_key") is not True
        or burst.get("natural_ttl_claim") is not False
    ):
        raise ValueError("schema-15 stable-lineage controls drifted")
    mechanism = preregistration.get("idle_mechanism", {})
    waits = mechanism.get("boundary_wait_seconds")
    if waits != [3610, 20, 20, 20, 20, 20]:
        raise ValueError("schema-15 temporal boundary waits drifted")
    if (
        mechanism.get("idle_seconds") != 3600
        or mechanism.get("cash_burst_ttl_seconds") != 3600
        or mechanism.get("cash_burst_safety_margin_seconds") != 0
        or mechanism.get("adaptive_idle_seconds") != 3600
        or mechanism.get("adaptive_idle_wait_seconds") != waits[0]
        or mechanism.get("scheduler_jitter_margin_seconds") != 10
        or mechanism.get("planned_wait_total_seconds") != sum(waits)
        or mechanism.get("background_settle_seconds") != 1
    ):
        raise ValueError("schema-15 temporal idle mechanism drifted")
    suite = preregistration["suites"][0]
    expected_timeout = (
        sum(waits)
        + suite["expected_turn_count"]
        * mechanism["provider_allowance_seconds_per_turn"]
        + 600
    )
    if mechanism.get("arm_timeout_seconds", 0) < expected_timeout:
        raise ValueError("schema-15 arm timeout is shorter than registered allowance")
    protocol = preregistration.get("temporal_idle_protocol", {})
    if protocol != {
        "idle_boundary_sequence": 1,
        "minimum_idle_seconds": 3600,
        "registered_idle_wait_seconds": 3610,
        "minimum_suffix_turns": 5,
        "same_lineage_rule": "stable prompt cache key, stable prompt content, stable marker, and no key or marker rotation",
        "checkpoint_timing_rule": "Adaptive may issue exactly one /responses/compact after the first terminal successful foreground turn reaches the registered one-hour boundary and before boundary-1 foreground resume; none uses identical waits and sends none.",
    }:
        raise ValueError("schema-15 temporal protocol drifted")
    compact = preregistration.get("standalone_compaction", {})
    if (
        compact.get("main_implementation") is not True
        or compact.get("request_path") != "/responses/compact"
        or compact.get("successful_compactions_at_most") != 1
        or compact.get("background_requests_forbidden_for_none") is not True
    ):
        raise ValueError("schema-15 standalone compaction gate drifted")
    accounting = preregistration.get("accounting", {})
    if accounting.get("economic_cost_gate") != (
        "live admission: none; provider-reported usage, cache bins, and normalized "
        "cost cannot admit or veto the temporal checkpoint"
    ) or accounting.get("outcome_savings_gate") != (
        "evaluation only: each matched Adaptive pair must have strictly lower raw "
        "provider total tokens and strictly lower canonical normalized API-price-"
        "equivalent total after every successful foreground and standalone checkpoint "
        "bin is reconciled exactly once"
    ) or accounting.get("unknown_usage_rejected") is not True:
        raise ValueError("schema-15 outcome-accounting gate drifted")
    analysis = preregistration.get("analysis", {})
    if (
        analysis.get("required_complete_pairs") != 3
        or analysis.get("minimum_lower_cost_pairs") != 3
        or analysis.get("minimum_lower_raw_token_pairs") != 3
        or analysis.get("successful_compactions_required") != 3
        or "3600 seconds" not in str(analysis.get("admission"))
        or "never affect live admission" not in str(analysis.get("admission"))
    ):
        raise ValueError("schema-15 temporal analysis registration drifted")
    extension = preregistration.get("extension", {})
    if (
        extension.get("required_pairs") != 3
        or extension.get("minimum_lower_cost_pairs") != 3
        or extension.get("minimum_lower_raw_token_pairs") != 3
    ):
        raise ValueError("schema-15 extension savings registration drifted")


def _verify_schema16_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
    """Verify the immutable no-marker temporal successor before outcomes."""

    if preregistration.get("schema_version") != 16:
        raise ValueError("schema-16 registration version drifted")
    if preregistration.get("registered_before_outcomes") is not True:
        raise ValueError("schema-16 campaign was not preregistered")
    supersedes = preregistration.get("supersedes")
    if (
        not isinstance(supersedes, dict)
        or supersedes.get("schema15") != "preregistration.oauth.schema15.json"
        or supersedes.get("outcomes_reused") is not False
        or not isinstance(supersedes.get("schema15_invalidation"), str)
    ):
        raise ValueError("schema-16 must explicitly invalidate schema-15 outcomes")

    predecessor = json.loads(
        (ROOT / "preregistration.oauth.schema15.json").read_text()
    )
    _verify_schema15_registration(predecessor, source_lock)
    for field in (
        "model",
        "policies",
        "primary_policies",
        "repetitions",
        "seeds",
        "policy_latin_square",
        "registered_trajectory_count",
        "idle_mechanism",
        "explicit_boundary_control",
        "cache_controls",
        "standalone_compaction",
        "accounting",
        "prices_nano_usd_per_token",
        "suites",
    ):
        if preregistration.get(field) != predecessor.get(field):
            raise ValueError(f"schema-16 must retain schema-15 {field}")
    conditions = preregistration.get("conditions")
    if (
        not isinstance(conditions, list)
        or len(conditions) != 1
        or not isinstance(conditions[0], dict)
        or conditions[0].get("name") != "one_hour_idle_boundary"
    ):
        raise ValueError("schema-16 temporal condition drifted")
    if not isinstance(conditions[0].get("description"), str) or not conditions[0]["description"]:
        raise ValueError("schema-16 temporal condition description drifted")

    burst = preregistration.get("controlled_cache_burst", {})
    if (
        burst.get("marker") != "none"
        or burst.get("marker_phase_mode") != "none"
        or burst.get("control_marker_mutation") != "disabled"
        or burst.get("control_marker_presence") != "fail_closed"
        or burst.get("request_semantics") != "byte_preserving_fail_closed"
        or burst.get("stable_prompt_content") is not True
        or burst.get("stable_prompt_cache_key") is not True
        or burst.get("natural_ttl_claim") is not False
    ):
        raise ValueError("schema-16 no-marker relay controls drifted")
    protocol = preregistration.get("temporal_idle_protocol", {})
    if protocol != {
        "idle_boundary_sequence": 1,
        "minimum_idle_seconds": 3600,
        "registered_idle_wait_seconds": 3610,
        "minimum_suffix_turns": 5,
        "same_lineage_rule": "stable caller prompt cache key and prompt content, no control marker, no request mutation, and no key rotation",
        "checkpoint_timing_rule": "Adaptive may issue exactly one /responses/compact after the first terminal successful foreground turn reaches the registered one-hour boundary and before boundary-1 foreground resume; none uses identical waits and sends none.",
    }:
        raise ValueError("schema-16 temporal protocol drifted")
    comparison = preregistration.get("comparison_gates", {})
    if (
        comparison.get("stable_same_lineage")
        != "one caller key digest, preserved prompt/task/tool digests, no control marker, no request mutation, no key rotation, and no relay safety errors"
        or comparison.get("temporal_admission")
        != "the 3600-second Adaptive checkpoint is unconditional once the temporal/protocol/safety gates pass; cache bins and cost never affect live admission"
        or "strictly lower" not in str(comparison.get("raw_provider_token_savings"))
        or "strictly lower" not in str(comparison.get("normalized_total_savings"))
    ):
        raise ValueError("schema-16 comparison gates drifted")
    analysis = preregistration.get("analysis", {})
    if (
        analysis.get("required_complete_pairs") != 3
        or analysis.get("minimum_lower_cost_pairs") != 3
        or analysis.get("minimum_lower_raw_token_pairs") != 3
        or analysis.get("successful_compactions_required") != 3
        or "3600 seconds" not in str(analysis.get("admission"))
        or "never affect live admission" not in str(analysis.get("admission"))
    ):
        raise ValueError("schema-16 temporal analysis registration drifted")
    for mode, expected_command in (
        ("smoke", "oauth_standalone_schema16_campaign.py --smoke"),
        ("extension", "oauth_standalone_schema16_campaign.py --extend"),
    ):
        section = preregistration.get(mode, {})
        if expected_command not in str(section.get("command")):
            raise ValueError(f"schema-16 {mode} command drifted")


def verify_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
    if preregistration.get("schema_version") == 10:
        _verify_schema10_registration(preregistration, source_lock)
        return
    if preregistration.get("schema_version") == 11:
        _verify_schema11_registration(preregistration, source_lock)
        return
    if preregistration.get("schema_version") == 12:
        _verify_schema12_registration(preregistration, source_lock)
        return
    if preregistration.get("schema_version") == 13:
        _verify_schema13_registration(preregistration, source_lock)
        return
    if preregistration.get("schema_version") == 14:
        _verify_schema14_registration(preregistration, source_lock)
        return
    if preregistration.get("schema_version") == 15:
        _verify_schema15_registration(preregistration, source_lock)
        return
    if preregistration.get("schema_version") == 16:
        _verify_schema16_registration(preregistration, source_lock)
        return
    if preregistration.get("schema_version") != CURRENT_SCHEMA_VERSION:
        raise ValueError("agentic campaign must use preregistration schema 8")
    if len(preregistration.get("suites", [])) != 1:
        raise ValueError("schema-8 proof must register exactly one BFCL task")
    prior = {
        item.get("schema_version"): item.get("status")
        for item in preregistration.get("invalidated_prior_evidence", [])
        if isinstance(item, dict)
    }
    if prior.get(6) != "invalid" or prior.get(7) != "partial":
        raise ValueError("schema-6/7 evidence invalidation is incomplete")
    if preregistration.get("registered_before_outcomes") is not True:
        raise ValueError("campaign was not registered before outcomes")
    sources = {source["suite"]: source for source in source_lock["sources"]}
    if source_lock.get("schema_version") < 4:
        raise ValueError("BFCL source lock is too old for schema 8")
    for suite in preregistration["suites"]:
        source = sources.get(suite.get("source_suite", suite["name"]))
        if source is None or (
            source.get("url"),
            source.get("commit"),
            source.get("release"),
        ) != (
            suite["official_repository"],
            suite["revision"],
            suite["release"],
        ):
            raise ValueError(f"source lock mismatch for {suite['name']}")
        if suite.get("task_category") != "multi_turn_long_context":
            raise ValueError(f"{suite['name']}: wrong registered BFCL category")
        if suite.get("task_selector") != "multi_turn_long_context/multi_turn_long_context_109":
            raise ValueError(f"{suite['name']}: wrong registered BFCL task")
        if suite.get("long_context") is not True:
            raise ValueError(f"{suite['name']}: long_context metadata is not true")
        task_lock = source.get("registered_tasks", {}).get(suite["task_selector"])
        if not isinstance(task_lock, dict):
            raise ValueError(f"{suite['name']}: exact task is absent from source lock")
        for field in (
            "category",
            "dataset",
            "ground_truth",
            "task_canonical_sha256",
            "ground_truth_canonical_sha256",
            "function_docs",
            "long_context",
            "turn_count",
            "ground_truth_call_count",
            "expected_boundary_count",
            "official_scorer",
            "executor_semantics",
        ):
            suite_field = {
                "category": "task_category",
                "turn_count": "expected_turn_count",
            }.get(field, field)
            if task_lock.get(field) != suite.get(suite_field):
                raise ValueError(f"{suite['name']}: source lock {field} mismatch")
        if source.get("wheel", {}).get("sha256") != suite.get("wheel_sha256"):
            raise ValueError(f"{suite['name']}: official wheel pin mismatch")
    bfcl = sources["bfcl_v4_multi_turn"]["commit"]
    if bfcl != "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8":
        raise ValueError("BFCL V4 Gorilla commit is not the registered official pin")
    if preregistration.get("policies") != ["none", "adaptive"]:
        raise ValueError("policy registration is not a supported paired subset")
    if [item["name"] for item in preregistration["conditions"]] != ["forced_cache_burst"]:
        raise ValueError("condition registration is not a supported subset")
    if preregistration.get("repetitions") != 3 or preregistration.get("registered_trajectory_count") != 6:
        raise ValueError("schema-8 campaign must register exactly three paired repeats")
    boundary = preregistration.get("explicit_boundary_control", {})
    if boundary.get("expected_signals") != {"bfcl_v4_multi_turn_long_context": 6}:
        raise ValueError("schema-8 campaign must register exactly six idle boundaries")
    if boundary.get("expected_boundary_sequences") != [1, 2, 3, 4, 5, 6]:
        raise ValueError("schema-8 boundary sequence registration drifted")
    pilot = preregistration.get("pilot_selection", {})
    if (
        pilot.get("suite") != "bfcl_v4_multi_turn_long_context"
        or pilot.get("task_selector") != "multi_turn_long_context/multi_turn_long_context_109"
        or pilot.get("policies") != ["none", "adaptive"]
        or pilot.get("selected_trajectories") != 2
    ):
        raise ValueError("schema-8 pilot is not the one long-context pair")


def _percentile(values: list[float], probability: float) -> float:
    if not values:
        raise ValueError("percentile requires values")
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, int(probability * len(ordered))))
    return ordered[rank]


def paired_bootstrap(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    seed: int,
    samples: int,
    confidence: float,
) -> dict[str, Any]:
    if not pairs or any(
        int(baseline["provider_metrics"]["charged_cost_nano_usd"]) <= 0
        for baseline, _ in pairs
    ):
        raise ValueError("paired bootstrap requires positive complete baselines")
    randomizer = random.Random(seed)
    success_values: list[float] = []
    token_values: list[float] = []
    cost_values: list[float] = []
    count = len(pairs)
    for _ in range(samples):
        sampled = [pairs[randomizer.randrange(count)] for _ in range(count)]
        success_values.append(
            sum(
                int(policy["official_success"]) - int(baseline["official_success"])
                for baseline, policy in sampled
            )
            / count
        )
        base_tokens = sum(
            baseline["provider_metrics"]["raw_total_input_plus_output_tokens"]
            for baseline, _ in sampled
        )
        policy_tokens = sum(
            policy["provider_metrics"]["raw_total_input_plus_output_tokens"]
            for _, policy in sampled
        )
        base_cost = sum(
            baseline["provider_metrics"]["charged_cost_nano_usd"]
            for baseline, _ in sampled
        )
        policy_cost = sum(
            policy["provider_metrics"]["charged_cost_nano_usd"] for _, policy in sampled
        )
        token_values.append(policy_tokens / base_tokens)
        cost_values.append(policy_cost / base_cost)
    alpha = (1 - confidence) / 2
    return {
        "method": "paired percentile bootstrap over preregistered suite-repeat blocks",
        "samples": samples,
        "confidence_level": confidence,
        "success_difference_interval": [
            _percentile(success_values, alpha),
            _percentile(success_values, 1 - alpha),
        ],
        "raw_token_ratio_interval": [
            _percentile(token_values, alpha),
            _percentile(token_values, 1 - alpha),
        ],
        "charged_cost_ratio_interval": [
            _percentile(cost_values, alpha),
            _percentile(cost_values, 1 - alpha),
        ],
    }


def record_complete(record: dict[str, Any]) -> bool:
    schema = record.get("campaign_schema_version")
    schema8_shape = (
        schema == CURRENT_SCHEMA_VERSION
        and record.get("suite") == "bfcl_v4_multi_turn_long_context"
        and record.get("task_category") == "multi_turn_long_context"
        and record.get("long_context") is True
        and record.get("expected_boundary_count") == 6
    )
    schema10_shape = (
        schema == 10
        and record.get("suite") == "bfcl_v4_multi_turn_long_horizon"
        and record.get("expected_turn_count") == 20
        and record.get("expected_boundary_count") == 19
        and record.get("task_selectors")
    )
    schema11_shape = (
        schema == 11
        and record.get("suite") == "bfcl_v4_multi_turn_long_horizon"
        and record.get("expected_turn_count") == 14
        and record.get("expected_boundary_count") == 13
        and record.get("task_selectors")
    )
    schema12_shape = (
        schema == 12
        and record.get("suite") == "bfcl_v4_multi_turn_long_horizon"
        and record.get("expected_turn_count") == 14
        and record.get("expected_boundary_count") == 13
        and record.get("task_selectors")
    )
    schema15_shape = (
        schema == 15
        and record.get("suite") == "bfcl_v4_multi_turn_long_horizon"
        and record.get("expected_turn_count") == 7
        and record.get("expected_boundary_count") == 6
        and record.get("task_selectors")
    )
    schema16_shape = (
        schema == 16
        and record.get("suite") == "bfcl_v4_multi_turn_long_horizon"
        and record.get("expected_turn_count") == 7
        and record.get("expected_boundary_count") == 6
        and record.get("task_selectors")
    )
    return bool(
        (
            schema8_shape
            or schema10_shape
            or schema11_shape
            or schema12_shape
            or schema15_shape
            or schema16_shape
        )
        and
        record.get("status") == "completed_official"
        and isinstance(record.get("official_success"), bool)
        and isinstance(record.get("official_score"), (bool, int, float))
        and record.get("source_proof", {}).get("matches") is True
        and record.get("provider_metrics", {}).get("complete_for_accounting") is True
        and record.get("cleanup", {}).get("complete") is True
        and record.get("process_isolation", {}).get("complete") is True
        and not record.get("residual_processes")
        and (not record.get("proof_gates") or all(record["proof_gates"].values()))
        and (
            record.get("condition")
            not in {
                "forced_cache_burst",
                "natural_expiry_probe",
                "one_hour_idle_boundary",
            }
            or record.get("relay_proof", {}).get("safe_for_outcomes") is True
        )
    )


def suite_breakdowns(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for suite in sorted({baseline["suite"] for baseline, _ in pairs}):
        subset = [
            (baseline, policy)
            for baseline, policy in pairs
            if baseline["suite"] == suite
        ]
        base_tokens = sum(
            baseline["provider_metrics"]["raw_total_input_plus_output_tokens"]
            for baseline, _ in subset
        )
        policy_tokens = sum(
            policy["provider_metrics"]["raw_total_input_plus_output_tokens"]
            for _, policy in subset
        )
        base_cost = sum(
            baseline["provider_metrics"]["charged_cost_nano_usd"]
            for baseline, _ in subset
        )
        policy_cost = sum(
            policy["provider_metrics"]["charged_cost_nano_usd"] for _, policy in subset
        )
        output[suite] = {
            "complete_pairs": len(subset),
            "success_difference": (
                sum(
                    int(policy["official_success"]) - int(baseline["official_success"])
                    for baseline, policy in subset
                )
                / len(subset)
                if subset
                else None
            ),
            "raw_token_ratio": (
                policy_tokens / base_tokens if base_tokens > 0 else None
            ),
            "charged_cost_ratio": (policy_cost / base_cost if base_cost > 0 else None),
            "intervals": None,
            "interval_note": "three within-suite repetitions are descriptive only",
        }
    return output


def analyze_schema10(
    records: list[dict[str, Any]],
    preregistration: dict[str, Any],
    *,
    full_campaign: bool,
) -> dict[str, Any]:
    """Analyze the standalone OAuth registration without schema-8 fields.

    These OAuth registrations intentionally have their own preregistration
    and accounting contract. Keep their aggregate descriptive and fail closed
    rather than routing them through the older bootstrap analysis.
    """

    complete = [record for record in records if record_complete(record)]
    suite = preregistration["suites"][0]["name"]
    condition = preregistration["conditions"][0]["name"]
    lookup = {
        (record.get("repeat"), record.get("policy")): record
        for record in complete
        if record.get("suite") == suite and record.get("condition") == condition
    }
    required_pairs = int(preregistration["analysis"]["required_complete_pairs"])
    minimum_lower = int(preregistration["analysis"]["minimum_lower_cost_pairs"])
    schema15_savings = preregistration.get("schema_version") in {15, 16}
    minimum_lower_raw = int(
        preregistration["analysis"].get(
            "minimum_lower_raw_token_pairs", minimum_lower
        )
    )
    comparisons: list[dict[str, Any]] = []
    for policy in (value for value in preregistration["policies"] if value != "none"):
        pairs = [
            (lookup[(repeat, "none")], lookup[(repeat, policy)])
            for repeat in range(preregistration["repetitions"])
            if (repeat, "none") in lookup and (repeat, policy) in lookup
        ]

        def total(record: dict[str, Any], field: str) -> int:
            return int(record.get("provider_metrics", {}).get(field, 0))

        score_parity = sum(
            baseline.get("official_score") == treatment.get("official_score")
            and baseline.get("adapter_result", {}).get("task_scores")
            == treatment.get("adapter_result", {}).get("task_scores")
            for baseline, treatment in pairs
        )
        lower_raw = sum(
            total(treatment, "raw_total_input_plus_output_tokens")
            < total(baseline, "raw_total_input_plus_output_tokens")
            for baseline, treatment in pairs
        )
        lower_input = sum(
            total(
                treatment,
                "normalized_api_price_equivalent_estimate_input_nano_usd",
            )
            < total(
                baseline,
                "normalized_api_price_equivalent_estimate_input_nano_usd",
            )
            for baseline, treatment in pairs
        )
        lower_total = sum(
            total(
                treatment,
                "normalized_api_price_equivalent_estimate_total_nano_usd",
            )
            < total(
                baseline,
                "normalized_api_price_equivalent_estimate_total_nano_usd",
            )
            for baseline, treatment in pairs
        )
        successful_checkpoints = sum(
            sum(
                event.get("event_kind") == "checkpoint"
                and event.get("outcome") == "success"
                for event in treatment.get("provider_metrics", {}).get("events", [])
            )
            == 1
            for _, treatment in pairs
        )
        aggregate_none = sum(
            total(baseline, "normalized_api_price_equivalent_estimate_total_nano_usd")
            for baseline, _ in pairs
        )
        aggregate_adaptive = sum(
            total(treatment, "normalized_api_price_equivalent_estimate_total_nano_usd")
            for _, treatment in pairs
        )
        valid_pairs = len(pairs) == required_pairs
        support = (
            "SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT"
            if full_campaign
            and valid_pairs
            and score_parity == required_pairs
            and successful_checkpoints >= int(
                preregistration["analysis"]["successful_compactions_required"]
            )
            and (
                (
                    lower_raw >= minimum_lower_raw
                    and lower_total >= minimum_lower
                )
                if schema15_savings
                else (
                    lower_raw >= minimum_lower
                    and lower_input >= minimum_lower
                    and lower_total >= minimum_lower
                    and aggregate_adaptive < aggregate_none
                )
            )
            else "NOT_SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT"
            if full_campaign and valid_pairs
            else "INCONCLUSIVE"
        )
        comparisons.append(
            {
                "condition": condition,
                "policy": policy,
                "baseline": "none",
                "expected_pairs": required_pairs,
                "complete_pairs": len(pairs),
                "missing_pairs": required_pairs - len(pairs),
                "exact_score_parity_pairs": score_parity,
                "lower_raw_token_pairs": lower_raw,
                "required_lower_raw_token_pairs": (
                    minimum_lower_raw if schema15_savings else minimum_lower
                ),
                "lower_input_estimate_pairs": lower_input,
                "lower_total_estimate_pairs": lower_total,
                "required_lower_total_estimate_pairs": minimum_lower,
                "successful_checkpoint_pairs": successful_checkpoints,
                "aggregate_normalized_total_estimate_none": aggregate_none,
                "aggregate_normalized_total_estimate_adaptive": aggregate_adaptive,
                "support": support,
            }
        )
    incomplete = [record for record in records if not record_complete(record)]
    supported = [item for item in comparisons if item["support"].startswith("SUPPORTED")]
    if not full_campaign or incomplete:
        decision = f"INCONCLUSIVE: the complete preregistered schema-{preregistration['schema_version']} campaign and all proof gates were not satisfied."
    elif supported:
        decision = "; ".join(item["support"] for item in supported)
    else:
        decision = "NOT_SUPPORTED_FOR_REGISTERED_OAUTH_STANDALONE_PILOT"
    return {
        "schema_version": 5,
        "campaign_schema_version": preregistration["schema_version"],
        "trajectory_count": len(records),
        "completed_official_trajectories": len(complete),
        "incomplete_trajectories": len(incomplete),
        "comparisons": comparisons,
        "decision": decision,
        "claim_boundary": preregistration["claim_boundary"],
    }


def analyze(
    records: list[dict[str, Any]],
    preregistration: dict[str, Any],
    *,
    full_campaign: bool,
) -> dict[str, Any]:
    if preregistration.get("schema_version") in (10, 11, 15, 16):
        return analyze_schema10(
            records,
            preregistration,
            full_campaign=full_campaign,
        )
    complete = [record for record in records if record_complete(record)]
    lookup = {
        (
            record["suite"],
            record["repeat"],
            record["condition"],
            record["policy"],
        ): record
        for record in complete
    }
    comparisons = []
    analysis = preregistration["analysis"]
    required_pairs = int(
        analysis.get(
            "required_complete_pairs_per_condition_policy",
            analysis.get("required_complete_pairs", preregistration["repetitions"]),
        )
    )
    bootstrap_fields = (
        "paired_bootstrap_seed",
        "paired_bootstrap_samples",
        "confidence_level",
        "success_noninferiority_margin",
        "required_matching_score_pairs",
        "required_successful_checkpoint_repeats",
    )
    bootstrap_ready = all(field in analysis for field in bootstrap_fields)
    conditions = tuple(item["name"] for item in preregistration["conditions"])
    policies = tuple(preregistration["policies"])
    for condition_index, condition in enumerate(conditions):
        for policy_index, policy in enumerate(
            [value for value in policies if value != "none"]
        ):
            pairs = []
            for suite in (item["name"] for item in preregistration["suites"]):
                for repeat in range(preregistration["repetitions"]):
                    baseline = lookup.get((suite, repeat, condition, "none"))
                    treatment = lookup.get((suite, repeat, condition, policy))
                    if baseline is not None and treatment is not None:
                        pairs.append((baseline, treatment))
            base_tokens = sum(
                baseline["provider_metrics"]["raw_total_input_plus_output_tokens"]
                for baseline, _ in pairs
            )
            policy_tokens = sum(
                treatment["provider_metrics"]["raw_total_input_plus_output_tokens"]
                for _, treatment in pairs
            )
            base_cost = sum(
                baseline["provider_metrics"]["charged_cost_nano_usd"]
                for baseline, _ in pairs
            )
            policy_cost = sum(
                treatment["provider_metrics"]["charged_cost_nano_usd"]
                for _, treatment in pairs
            )
            comparison: dict[str, Any] = {
                "condition": condition,
                "policy": policy,
                "baseline": "none",
                "expected_pairs": required_pairs,
                "complete_pairs": len(pairs),
                "missing_pairs": required_pairs - len(pairs),
                "success_difference": (
                    sum(
                        int(treatment["official_success"])
                        - int(baseline["official_success"])
                        for baseline, treatment in pairs
                    )
                    / len(pairs)
                    if pairs
                    else None
                ),
                "raw_token_ratio": (
                    policy_tokens / base_tokens if base_tokens > 0 else None
                ),
                "charged_cost_ratio": (
                    policy_cost / base_cost if base_cost > 0 else None
                ),
                "exact_score_parity_pairs": sum(
                    baseline.get("official_score") == treatment.get("official_score")
                    for baseline, treatment in pairs
                ),
                "lower_cost_pairs": sum(
                    int(treatment["provider_metrics"]["charged_cost_nano_usd"])
                    < int(baseline["provider_metrics"]["charged_cost_nano_usd"])
                    for baseline, treatment in pairs
                ),
                "adaptive_successful_checkpoint_repeats": sum(
                    sum(
                        event.get("event_kind") == "checkpoint"
                        and event.get("outcome") == "success"
                        for event in treatment.get("provider_metrics", {}).get(
                            "events", []
                        )
                    )
                    == 1
                    for _, treatment in pairs
                ),
                "suite_breakdowns": suite_breakdowns(pairs),
                "registered_primary": policy in preregistration["primary_policies"],
                "support": "INCONCLUSIVE",
            }
            if (
                full_campaign
                and len(pairs)
                == required_pairs
                and bootstrap_ready
            ):
                bootstrap = paired_bootstrap(
                    pairs,
                    seed=analysis["paired_bootstrap_seed"]
                    + condition_index * 10
                    + policy_index,
                    samples=analysis["paired_bootstrap_samples"],
                    confidence=analysis["confidence_level"],
                )
                comparison["paired_interval"] = bootstrap
                success_lower = bootstrap["success_difference_interval"][0]
                cost_upper = bootstrap["charged_cost_ratio_interval"][1]
                comparison["support"] = (
                    "SUPPORTED_FOR_REGISTERED_PILOT"
                    if comparison["registered_primary"]
                    and success_lower >= analysis["success_noninferiority_margin"]
                    and cost_upper < 1
                    and policy_cost < base_cost
                    and comparison["exact_score_parity_pairs"]
                    >= analysis["required_matching_score_pairs"]
                    and comparison["lower_cost_pairs"]
                    >= analysis["required_matching_score_pairs"]
                    and comparison["adaptive_successful_checkpoint_repeats"]
                    >= analysis["required_successful_checkpoint_repeats"]
                    else "NOT_SUPPORTED_FOR_REGISTERED_PILOT"
                )
            comparisons.append(comparison)

    incomplete = [record for record in records if not record_complete(record)]
    supported = [
        f"{item['condition']}:{item['policy']}"
        for item in comparisons
        if item["support"] == "SUPPORTED_FOR_REGISTERED_PILOT"
    ]
    if not full_campaign or incomplete:
        decision = (
            "INCONCLUSIVE: the complete preregistered "
            f"{preregistration['registered_trajectory_count']}-trajectory campaign and "
            "all fail-closed proof gates were not satisfied."
        )
    elif supported:
        decision = (
            "SUPPORTED_FOR_REGISTERED_PILOT: "
            + ", ".join(supported)
            + ". This result is bounded to the registered tasks, seeds, model, and "
            "accelerated idle mechanism."
        )
    else:
        decision = (
            "NOT_SUPPORTED_FOR_REGISTERED_PILOT: no registered primary policy met "
            "both the success noninferiority and lower charged-cost gates."
        )
    totals: dict[str, Any] = {}
    for condition in CONDITIONS:
        totals[condition] = {}
        for policy in preregistration["policies"]:
            subset = [
                record
                for record in records
                if record["condition"] == condition and record["policy"] == policy
            ]
            totals[condition][policy] = {
                "trajectory_count": len(subset),
                "completed_count": sum(record_complete(record) for record in subset),
                "official_successes": sum(
                    record.get("official_success") is True for record in subset
                ),
                "raw_total_input_plus_output_tokens": sum(
                    record.get("provider_metrics", {}).get(
                        "raw_total_input_plus_output_tokens", 0
                    )
                    for record in subset
                ),
                "charged_cost_nano_usd": sum(
                    record.get("provider_metrics", {}).get("charged_cost_nano_usd", 0)
                    for record in subset
                ),
            }
    return {
        "schema_version": 5,
        "trajectory_count": len(records),
        "completed_official_trajectories": len(complete),
        "incomplete_trajectories": len(incomplete),
        "incomplete_status_counts": dict(
            Counter(record.get("status", "missing") for record in incomplete)
        ),
        "policy_totals": totals,
        "comparisons": comparisons,
        "decision": decision,
        "claim_boundary": (
            "Official task scores are unchanged upstream rewards/verifiers. "
            "The forced condition proves only the registered controlled-marker "
            "fault, not natural provider TTL expiry or general workload performance."
        ),
    }


def execute_trajectory(
    plan: dict[str, Any],
    *,
    output: Path,
    preregistration: dict[str, Any],
) -> dict[str, Any]:
    root = output / "isolated" / plan["trajectory_id"]
    artifact_dir = output / "raw" / plan["trajectory_id"]
    runtime_dir = root / "official-runtime"
    record = {
        **plan,
        "status": "incomplete_infrastructure",
        "official_success": None,
        "official_score": None,
        "duration_seconds": None,
        "idle_mechanism": preregistration["idle_mechanism"],
    }
    started = time.monotonic()
    process_baseline = process_snapshot()
    record["process_snapshot_before"] = process_baseline
    lifecycle, evidence = provision(
        root,
        policy=plan["policy"],
        condition=plan["condition"],
        preregistration=preregistration,
        process_baseline=process_baseline,
    )
    record["lifecycle"] = evidence
    try:
        endpoint = evidence.get("endpoint")
        if endpoint is None:
            record["blocker"] = evidence.get("blocker", "provisioning failed")
            return record
        result, adapter_execution = run_adapter(
            plan,
            endpoint=endpoint,
            artifact_dir=artifact_dir,
            runtime_dir=runtime_dir,
            preregistration=preregistration,
            control_url=lifecycle.control_url,
            control_secret=lifecycle.control_secret,
        )
        record["adapter_execution"] = adapter_execution
        record["adapter_result"] = result
        record["official_success"] = result.get("official_success")
        record["official_score"] = result.get(
            "task_reward", result.get("reward", result.get("official_reward"))
        )
        record["source_proof"] = source_proof(plan, artifact_dir, result)
        record["expected_provider_sessions"] = expected_provider_sessions(
            plan["suite"], artifact_dir, result
        )
        record["status"] = (
            "pending_proof_gates"
            if isinstance(record["official_success"], bool)
            else "incomplete_official_adapter"
        )
    except Exception as error:  # noqa: BLE001 - trajectory boundary fails closed
        record["blocker"] = f"{type(error).__name__}: {scrub(str(error))}"
        record["status"] = "incomplete_adapter_exception"
    finally:
        # Stop owned processes first so no scheduled traffic can race the ledger.
        record["process_stop"] = {
            "daemon": terminate_owned(lifecycle.daemon),
            "relay": terminate_owned(lifecycle.relay),
        }
        lifecycle.daemon = None
        lifecycle.relay = None
        metrics_value = provider_metrics(
            root / "state" / "metrics.sqlite", preregistration
        )
        record["provider_metrics"] = metrics_value
        if artifact_dir.exists():
            dump(artifact_dir / "provider-events.json", metrics_value)
        if plan["condition"] in {
            "forced_cache_burst",
            "natural_expiry_probe",
            "one_hour_idle_boundary",
        }:
            record["relay_proof"] = relay_proof(
                root / "relay-ledger.json",
                record.get("expected_provider_sessions"),
                metrics_value,
            )
            if artifact_dir.exists() and (root / "relay-ledger.json").is_file():
                shutil.copy2(
                    root / "relay-ledger.json", artifact_dir / "relay-ledger.json"
                )
        record["cleanup"] = cleanup(
            lifecycle,
            process_baseline=process_baseline,
        )
        record["process_snapshot_after"] = record["cleanup"].get(
            "process_snapshot_after"
        )
        record["process_isolation"] = record["cleanup"].get(
            "process_isolation",
            reconcile_process_snapshots(process_baseline, None),
        )
        record["residual_processes"] = record["process_isolation"].get(
            "residual_processes", [PROCESS_SNAPSHOT_UNAVAILABLE]
        )
        if plan["suite"] == "terminal_bench_harbor":
            containers = command(
                [
                    "docker",
                    "ps",
                    "-a",
                    "--filter",
                    "name=cash-burst-harbor-hello-world",
                    "--format",
                    "{{.ID}} {{.Names}} {{.Status}}",
                ],
                timeout=30,
            )
            record["harbor_container_cleanup"] = {
                **containers,
                "complete": containers["returncode"] == 0
                and not containers["stdout"].strip(),
            }
        if artifact_dir.exists():
            record["artifact_manifest"] = artifact_manifest(artifact_dir)
        if runtime_dir.exists():
            shutil.rmtree(runtime_dir)
        gates = {
            "official_score": isinstance(record.get("official_success"), bool),
            "source": record.get("source_proof", {}).get("matches") is True,
            "metrics": record.get("provider_metrics", {}).get("complete_for_accounting")
            is True,
            "cleanup": record.get("cleanup", {}).get("complete") is True,
            "process_isolation": record.get("process_isolation", {}).get("complete")
            is True,
            "no_residual_processes": not record.get("residual_processes"),
            "harbor_containers": (
                plan["suite"] != "terminal_bench_harbor"
                or record.get("harbor_container_cleanup", {}).get("complete") is True
            ),
            "relay": (
                plan["condition"]
                not in {
                    "forced_cache_burst",
                    "natural_expiry_probe",
                    "one_hour_idle_boundary",
                }
                or record.get("relay_proof", {}).get("safe_for_outcomes") is True
            ),
        }
        record["proof_gates"] = gates
        if all(gates.values()):
            record["status"] = "completed_official"
        elif isinstance(record.get("official_success"), bool):
            record["status"] = "incomplete_proof_gate"
            record["blocker"] = {
                name: passed for name, passed in gates.items() if not passed
            }
        record["duration_seconds"] = round(time.monotonic() - started, 3)
    return record


def selected_plan(
    plan: list[dict[str, Any]], args: argparse.Namespace
) -> list[dict[str, Any]]:
    if getattr(args, "smoke_pair", False):
        selected = [
            item
            for item in plan
            if item["repeat"] == 0
            and item["policy"] in {"none", "adaptive"}
            and (not args.suite or item["suite"] in args.suite)
            and (not args.condition or item["condition"] in args.condition)
            and (not args.policy or item["policy"] in args.policy)
        ]
        if len(selected) != 2 or [item["policy"] for item in selected] not in (
            ["none", "adaptive"],
            ["adaptive", "none"],
        ):
            raise SystemExit(
                "smoke pair must select the registered repeat-0 none/adaptive pair"
            )
        pair_keys = {(item["repeat"], item["suite"], item["condition"]) for item in selected}
        if len(pair_keys) != 1:
            raise SystemExit("smoke pair must share one registered suite/condition key")
        return selected
    if args.adaptive_pilot:
        selected = [
            item
            for item in plan
            if item["condition"] == "forced_cache_burst"
            and item["suite"] == "bfcl_v4_multi_turn_long_context"
            and item["policy"] in {"none", "adaptive"}
            and item["repeat"] in args.repeat_index
        ]
        if len(selected) != 2 or {
            item["policy"] for item in selected
        } != {"none", "adaptive"}:
            raise SystemExit("pilot selection drifted from the one registered long-context pair")
        return selected
    selected = [
        item
        for item in plan
        if (not args.suite or item["suite"] in args.suite)
        and (not args.condition or item["condition"] in args.condition)
        and (not args.policy or item["policy"] in args.policy)
        and (not args.repeat_index or item["repeat"] in args.repeat_index)
        and item["repeat"] < args.repeat_limit
    ]
    limit = args.trajectory_limit
    if args.smoke:
        limit = 1 if limit is None else min(limit, 1)
    return selected[:limit] if limit is not None else selected


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", required=True)
    parser.add_argument(
        "--registration",
        type=Path,
        default=ROOT / "preregistration.json",
        help="registered campaign plan (schema 8 default; schema 10/11 OAuth plans supported)",
    )
    parser.add_argument("--execute", action="store_true")
    parser.add_argument(
        "--suite",
        action="append",
        choices=(
            "tau2_mock",
            "terminal_bench_harbor",
            "browsergym_miniwob",
            "browsergym_miniwob_long_horizon",
            "bfcl_v4_multi_turn_long_context",
            "bfcl_v4_multi_turn_long_horizon",
        ),
    )
    parser.add_argument("--condition", action="append", choices=CONDITIONS)
    parser.add_argument("--policy", action="append", choices=POLICIES)
    parser.add_argument("--repeat-index", action="append", type=int, choices=(0, 1, 2))
    parser.add_argument("--repeat-limit", type=int, default=3, choices=(1, 2, 3))
    parser.add_argument("--trajectory-limit", type=int)
    parser.add_argument(
        "--adaptive-pilot",
        action="store_true",
        help="run only the preregistered none/adaptive long-context pair at --repeat-index",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="execute at most one registered trajectory; never evidentiary",
    )
    parser.add_argument(
        "--smoke-pair",
        action="store_true",
        help="execute exactly the registered repeat-0 none/adaptive pair; never evidentiary",
    )
    args = parser.parse_args()
    if not SAFE_ID.fullmatch(args.run_id):
        raise SystemExit("run id must be a bounded filename-safe identifier")
    if args.trajectory_limit is not None and args.trajectory_limit < 1:
        raise SystemExit("trajectory limit must be positive")
    if args.adaptive_pilot and not args.repeat_index:
        raise SystemExit("--adaptive-pilot requires one --repeat-index")
    if args.adaptive_pilot and len(args.repeat_index) != 1:
        raise SystemExit("--adaptive-pilot accepts exactly one --repeat-index")
    if args.smoke_pair:
        if args.smoke:
            raise SystemExit("--smoke and --smoke-pair are mutually exclusive")
        if args.repeat_index not in (None, [0]):
            raise SystemExit("--smoke-pair accepts only repeat index 0")
        args.smoke = True
    registration_path = args.registration.resolve()
    preregistration = json.loads(registration_path.read_text())
    source_lock = json.loads((ROOT / "official_sources.lock.json").read_text())
    verify_registration(preregistration, source_lock)
    plan = registered_plan(preregistration)
    selected = selected_plan(plan, args)
    if not selected:
        raise SystemExit("selection contains no registered trajectories")
    output = ROOT / "results" / args.run_id
    if output.exists():
        raise SystemExit(f"refusing to overwrite {output}")
    binary_freshness_evidence = binary_freshness(REPO, BIN)
    if args.execute:
        if binary_freshness_evidence["fresh"]:
            for dependency in (BIN, CODEX_BIN):
                if not dependency.is_file():
                    raise SystemExit(f"required executable is missing: {dependency}")
            if not HOST_CODEX_HOME.is_dir():
                raise SystemExit("authenticated host CODEX_HOME is unavailable")
            tracked_status = command(
                ["git", "status", "--short", "--untracked-files=no"],
                cwd=REPO,
                timeout=30,
            )
            if tracked_status["returncode"] != 0:
                raise SystemExit("unable to establish tracked repository state")
            if tracked_status["stdout"].strip() and not args.smoke:
                raise SystemExit(
                    "evidentiary execution requires a clean tracked worktree; "
                    "use --smoke only for non-evidentiary diagnostics"
                )

    provenance = {
        "schema_version": 3,
        "campaign_schema_version": preregistration["schema_version"],
        "run_id": args.run_id,
        "started_at_unix": time.time(),
        "execute": args.execute,
        "smoke": args.smoke,
        "selected_trajectory_count": len(selected),
        "registered_trajectory_count": len(plan),
        "selected_trajectory_ids": [item["trajectory_id"] for item in selected],
        "repository_head": command(["git", "rev-parse", "HEAD"], cwd=REPO, timeout=30)[
            "stdout"
        ].strip(),
        "repository_status": command(
            ["git", "status", "--short"], cwd=REPO, timeout=30
        )["stdout"].splitlines(),
        "cash_burst_binary": executable_identity(BIN),
        "cash_burst_binary_freshness": binary_freshness_evidence,
        "codex_binary": executable_identity(CODEX_BIN),
        "python": {
            "executable": sys.executable,
            "version": platform.python_version(),
            "platform": platform.platform(),
        },
        "preregistration_sha256": sha256(registration_path),
        "source_lock_sha256": sha256(ROOT / "official_sources.lock.json"),
        "runner_sha256": sha256(Path(__file__)),
        "relay_sha256": sha256(ROOT / "relay.py"),
        "processes_before": process_snapshot(),
    }
    dump(output / "provenance.json", provenance)
    if args.execute and not binary_freshness_evidence["fresh"]:
        blocker = binary_freshness_evidence.get(
            "blocker", "binary freshness could not be established"
        )
        raise SystemExit(
            "cash-burst binary freshness preflight failed: "
            f"{blocker}. Remediation: {binary_freshness_evidence['remediation']}"
        )
    records: list[dict[str, Any]] = []
    interrupted = False
    try:
        for item in selected:
            if args.execute:
                record = execute_trajectory(
                    item, output=output, preregistration=preregistration
                )
            else:
                record = {
                    **item,
                    "status": "registered_not_executed",
                    "official_success": None,
                    "official_score": None,
                    "idle_mechanism": preregistration["idle_mechanism"],
                }
            records.append(record)
            with (output / "trajectories.jsonl").open("a") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
    except KeyboardInterrupt:
        interrupted = True
    full_campaign = bool(
        args.execute
        and not interrupted
        and len(records) == preregistration["registered_trajectory_count"]
        and {record["trajectory_id"] for record in records}
        == {item["trajectory_id"] for item in plan}
    )
    aggregate = analyze(records, preregistration, full_campaign=full_campaign)
    aggregate["run_id"] = args.run_id
    aggregate["full_campaign"] = full_campaign
    aggregate["interrupted"] = interrupted
    dump(output / "aggregate.json", aggregate)
    provenance.update(
        {
            "finished_at_unix": time.time(),
            "processes_after": process_snapshot(),
            "full_campaign": full_campaign,
            "interrupted": interrupted,
        }
    )
    dump(output / "provenance.json", provenance)
    print(
        json.dumps(
            {
                "run_id": args.run_id,
                "trajectories": len(records),
                "completed": aggregate["completed_official_trajectories"],
                "decision": aggregate["decision"],
                "output": str(output),
            },
            sort_keys=True,
        )
    )
    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
