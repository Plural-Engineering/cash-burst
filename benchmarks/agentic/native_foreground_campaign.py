#!/usr/bin/env python3
"""Gate the schema-9 native foreground smoke before any paired extension."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
RUNNER = HERE / "run.py"
VALIDATOR = HERE / "native_foreground_validate.py"
PLAN = HERE / "preregistration.native.json"
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv: list[str]) -> int:
    return subprocess.run(argv, cwd=REPO, check=False).returncode


def write_manifest(output: Path, *, mode: str, run_id: str) -> None:
    output.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 9,
        "mode": mode,
        "run_id": run_id,
        "plan_sha256": sha256(PLAN),
        "route": "codex_app_server -> cash_burst -> chatgpt_oauth_responses",
        "provider_scope": "ChatGPT OAuth backend route only; no OpenAI Platform API generalization",
        "policies": ["none", "adaptive"],
        "condition": "forced_cache_burst",
    }
    (output / "native_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )


def validate(output: Path) -> int:
    completed = subprocess.run(
        [sys.executable, str(VALIDATOR), str(output)],
        cwd=REPO,
        check=False,
        capture_output=True,
        text=True,
    )
    try:
        result = json.loads(completed.stdout)
        if not isinstance(result, dict):
            raise ValueError("validator output is not an object")
    except (ValueError, json.JSONDecodeError):
        result = {
            "valid": False,
            "errors": ["validator did not emit a JSON result"],
        }
    result["validator_returncode"] = completed.returncode
    (output / "native-validation.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n"
    )
    # Preserve the validator's established machine-readable stdout contract.
    print(completed.stdout, end="")
    return completed.returncode


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the one-pair native-foreground smoke. The --extend path is "
            "refused unless --smoke-run already passes every native gate."
        )
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--extend", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--smoke-run", type=Path)
    args = parser.parse_args()
    if not SAFE_ID.fullmatch(args.run_id):
        raise SystemExit("run id must be a bounded filename-safe identifier")
    if not args.execute:
        raise SystemExit("--execute is required; this command never creates a paid plan-only result")
    if args.extend and args.smoke_run is None:
        raise SystemExit("--extend requires --smoke-run pointing to a passing smoke output")
    output = HERE / "results" / args.run_id
    if output.exists():
        raise SystemExit(f"refusing to overwrite {output}")
    mode_name = "smoke" if args.smoke else "extension"

    if args.extend:
        smoke_output = args.smoke_run.resolve()
        if not smoke_output.is_dir():
            raise SystemExit(f"smoke output is missing: {smoke_output}")
        smoke_manifest = smoke_output / "native_manifest.json"
        if not smoke_manifest.is_file() or json.loads(smoke_manifest.read_text()).get("mode") != "smoke":
            raise SystemExit("--smoke-run is not a schema-9 smoke output")
        if validate(smoke_output) != 0:
            raise SystemExit("refusing extension: the required smoke pair did not pass")

    if args.smoke:
        command = [
            sys.executable,
            str(RUNNER),
            "--run-id",
            args.run_id,
            "--execute",
            "--smoke",
            "--adaptive-pilot",
            "--repeat-index",
            "0",
        ]
    else:
        command = [
            sys.executable,
            str(RUNNER),
            "--run-id",
            args.run_id,
            "--execute",
            "--suite",
            "bfcl_v4_multi_turn_long_context",
            "--condition",
            "forced_cache_burst",
            "--policy",
            "none",
            "--policy",
            "adaptive",
            "--repeat-limit",
            "3",
        ]
    return_code = run(command)
    # run.py must own creation of its result directory; writing the native
    # manifest before it starts would make run.py's overwrite guard fire.
    if output.is_dir():
        write_manifest(output, mode=mode_name, run_id=args.run_id)
    if return_code != 0:
        return return_code
    return validate(output)


if __name__ == "__main__":
    raise SystemExit(main())
