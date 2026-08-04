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
CONDITIONS = ("forced_cache_burst",)
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
PROCESS_SNAPSHOT_UNAVAILABLE = "process snapshot unavailable"
BINARY_FRESHNESS_REMEDIATION = "cargo build --bin cash-burst"
RUST_BUILD_INPUT_NAMES = frozenset(("Cargo.toml", "Cargo.lock", "build.rs"))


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
    Cargo manifest/lockfile, build script, and Rust source is included.  The
    source superset is deliberate: a build script can include a sibling Rust
    module, so limiting the check to ``src/**/*.rs`` can allow a stale binary.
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
        if relative.name in RUST_BUILD_INPUT_NAMES or relative.suffix == ".rs":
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
    )
    return [
        line.strip()
        for line in completed.stdout.splitlines()
        if any(needle in line for needle in needles)
    ]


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
    """Reconcile a trajectory's broad process snapshots without killing anything.

    The process list intentionally includes the desktop Codex app-server.  A
    process is therefore safe only when the exact PID and command line present
    before the trajectory are present unchanged after cleanup.  Any new process,
    changed PID identity, disappeared preexisting PID, malformed entry, or
    unavailable snapshot fails closed.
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

    before_pids = set(before_entries)
    after_pids = set(after_entries)
    new_pids = sorted(after_pids - before_pids)
    missing_pids = sorted(before_pids - after_pids)
    changed_pids = sorted(
        pid
        for pid in before_pids & after_pids
        if before_entries[pid] != after_entries[pid]
    )
    evidence["new_processes"] = [after_entries[pid] for pid in new_pids]
    evidence["changed_processes"] = [
        {
            "pid": pid,
            "before": before_entries[pid],
            "after": after_entries[pid],
        }
        for pid in changed_pids
    ]
    evidence["missing_processes"] = [
        {"pid": pid, "before": before_entries[pid]} for pid in missing_pids
    ]

    # A missing preexisting process paired with a new process using the same
    # command is indistinguishable from PID reuse/restart.  Keep this explicit
    # in the audit evidence rather than treating the replacement as benign.
    restarted: list[dict[str, Any]] = []
    for missing_pid in missing_pids:
        old_line = before_entries[missing_pid]
        old_command = old_line.split(None, 1)[1]
        for new_pid in new_pids:
            new_line = after_entries[new_pid]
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
    install = runner(
        [BIN, "install", "--client", "codex", "--json"],
        env=env,
        cwd=REPO,
        timeout=90,
    )
    evidence["install"] = install
    lifecycle.installed = install["returncode"] == 0
    if not lifecycle.installed:
        evidence["blocker"] = "supported installer failed"
        return lifecycle, evidence
    bootout = runner(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], timeout=30)
    evidence["launchd_bootout_exact_label"] = bootout
    if bootout["returncode"] != 0:
        evidence["blocker"] = "installed launchd service could not be booted out"
        return lifecycle, evidence

    relay_port: int | None = None
    if condition == "forced_cache_burst":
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
            evidence["blocker"] = "forced-burst relay did not become ready"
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


def event_cost_nano_usd(event: dict[str, Any], price_table: dict[str, Any]) -> int:
    provider = event["provider"]
    provider_name = {
        "OpenAiResponses": "openai",
        "OpenAiChat": "openai",
        "AnthropicMessages": "anthropic",
    }.get(provider)
    key = f"{provider_name}:{event['model']}" if provider_name else ""
    if key not in price_table:
        raise ValueError(f"no registered price for {provider}/{event['model']}")
    prices = price_table[key]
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
        + values["output_tokens"] * int(prices["output"])
        + values["cache_read_tokens"] * int(prices["cache_read"])
        + values["cache_write_tokens"] * int(prices["cache_write"])
    )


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
        failures: list[str] = []
        total_cost = 0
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
                event["charged_cost_nano_usd"] = event_cost_nano_usd(
                    event, preregistration["prices_nano_usd_per_token"]
                )
                total_cost += event["charged_cost_nano_usd"]
            except ValueError as error:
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
            int(event["charged_cost_nano_usd"]) for event in post_initial_events
        )
        return {
            "available": True,
            "complete_for_accounting": bool(events) and not failures,
            "accounting_failures": sorted(set(failures)),
            "events": events,
            "raw_total_input_plus_output_tokens": raw_tokens,
            "uncached_input_tokens": sum(
                max(
                    0,
                    int(event["input_tokens"])
                    - int(event["cache_read_tokens"])
                    - int(event["cache_write_tokens"]),
                )
                for event in events
            ),
            "output_tokens": sum(int(event["output_tokens"]) for event in events),
            "cache_read_tokens": sum(
                int(event["cache_read_tokens"]) for event in events
            ),
            "cache_write_tokens": sum(
                int(event["cache_write_tokens"]) for event in events
            ),
            "charged_cost_nano_usd": total_cost,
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
    except (sqlite3.Error, OSError, ValueError) as error:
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
    if plan["condition"] == "forced_cache_burst" and (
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
                    if plan["condition"] == "forced_cache_burst"
                    else 0
                ),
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
        unsafe = [
            event
            for event in events
            if not event.get("complete")
            or event.get("control_marker_applied") is not True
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
                and event.get("rewritten") is not (not keep_warm)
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
                    observation = {
                        "relay_sequence": relay_event["sequence"],
                        "initial_cache_read_floor_tokens": floor,
                        "provider_cache_read_tokens": cache_reads,
                        "retained_session_cache_growth_tokens": cache_growth,
                    }
                    if keep_warm:
                        observation["observed_cache_retention"] = (
                            cache_growth is not None and cache_growth > 0
                        )
                        retained_cache_observations.append(observation)
                    else:
                        observation["observed_cache_burst"] = cache_growth == 0
                        forced_cache_observations.append(observation)
        provider_cache_burst_verified = bool(
            not keep_warm
            and forced_cache_observations
            and all(
                observation["observed_cache_burst"]
                for observation in forced_cache_observations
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
                provider_cache_retention_verified
                if keep_warm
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


def verify_registration(
    preregistration: dict[str, Any], source_lock: dict[str, Any]
) -> None:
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
    return bool(
        record.get("campaign_schema_version") == CURRENT_SCHEMA_VERSION
        and
        record.get("status") == "completed_official"
        and isinstance(record.get("official_success"), bool)
        and isinstance(record.get("official_score"), (bool, int, float))
        and record.get("suite") == "bfcl_v4_multi_turn_long_context"
        and record.get("task_category") == "multi_turn_long_context"
        and record.get("long_context") is True
        and record.get("expected_boundary_count") == 6
        and record.get("source_proof", {}).get("matches") is True
        and record.get("provider_metrics", {}).get("complete_for_accounting") is True
        and record.get("cleanup", {}).get("complete") is True
        and record.get("process_isolation", {}).get("complete") is True
        and not record.get("residual_processes")
        and (not record.get("proof_gates") or all(record["proof_gates"].values()))
        and (
            record.get("condition") != "forced_cache_burst"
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


def analyze(
    records: list[dict[str, Any]],
    preregistration: dict[str, Any],
    *,
    full_campaign: bool,
) -> dict[str, Any]:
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
                "expected_pairs": analysis[
                    "required_complete_pairs_per_condition_policy"
                ],
                "complete_pairs": len(pairs),
                "missing_pairs": analysis[
                    "required_complete_pairs_per_condition_policy"
                ]
                - len(pairs),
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
                == analysis["required_complete_pairs_per_condition_policy"]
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
        if plan["condition"] == "forced_cache_burst":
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
                plan["condition"] != "forced_cache_burst"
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
    args = parser.parse_args()
    if not SAFE_ID.fullmatch(args.run_id):
        raise SystemExit("run id must be a bounded filename-safe identifier")
    if args.trajectory_limit is not None and args.trajectory_limit < 1:
        raise SystemExit("trajectory limit must be positive")
    if args.adaptive_pilot and not args.repeat_index:
        raise SystemExit("--adaptive-pilot requires one --repeat-index")
    if args.adaptive_pilot and len(args.repeat_index) != 1:
        raise SystemExit("--adaptive-pilot accepts exactly one --repeat-index")
    preregistration = json.loads((ROOT / "preregistration.json").read_text())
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
        "preregistration_sha256": sha256(ROOT / "preregistration.json"),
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
