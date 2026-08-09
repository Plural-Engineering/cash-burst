#!/usr/bin/env python3
"""Execute the schema-10 OAuth standalone smoke or preregistered extension."""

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
VALIDATOR = HERE / "oauth_standalone_validate.py"
PLAN = HERE / "preregistration.oauth.json"
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv: list[str]) -> int:
    return subprocess.run(argv, cwd=REPO, check=False).returncode


def write_manifest(output: Path, *, mode: str, run_id: str) -> None:
    output.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 10,
        "mode": mode,
        "run_id": run_id,
        "plan_sha256": sha256(PLAN),
        "route": "codex_app_server -> cash_burst -> chatgpt_oauth_responses",
        "provider_scope": "supported ChatGPT OAuth standalone route only",
        "policies": ["none", "adaptive"],
        "condition": "forced_cache_burst",
    }
    (output / "oauth_manifest.json").write_text(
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
        result = {"valid": False, "errors": ["validator did not emit JSON"]}
    result["validator_returncode"] = completed.returncode
    (output / "oauth-validation.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n"
    )
    print(completed.stdout, end="")
    return completed.returncode


def main() -> int:
    parser = argparse.ArgumentParser()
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
        raise SystemExit("--execute is required; this command never creates a plan-only result")
    if args.extend and args.smoke_run is None:
        raise SystemExit("--extend requires --smoke-run pointing to a passing smoke output")
    output = HERE / "results" / args.run_id
    if output.exists():
        raise SystemExit(f"refusing to overwrite {output}")
    mode_name = "smoke" if args.smoke else "extension"
    if args.extend:
        smoke_output = args.smoke_run.resolve()
        manifest = smoke_output / "oauth_manifest.json"
        validation = smoke_output / "oauth-validation.json"
        if not manifest.is_file() or json.loads(manifest.read_text()).get("mode") != "smoke":
            raise SystemExit("--smoke-run is not a schema-10 smoke output")
        if not validation.is_file() or json.loads(validation.read_text()).get("valid") is not True:
            raise SystemExit("refusing extension: the required smoke pair did not pass")

    command = [
        sys.executable,
        str(RUNNER),
        "--registration",
        str(PLAN),
        "--run-id",
        args.run_id,
        "--execute",
        "--suite",
        "bfcl_v4_multi_turn_long_horizon",
        "--condition",
        "forced_cache_burst",
        "--policy",
        "none",
        "--policy",
        "adaptive",
        "--repeat-limit",
        "1" if args.smoke else "3",
    ]
    if args.smoke:
        # The smoke is deliberately non-evidentiary and may run from this
        # shared, intentionally dirty implementation worktree.  Keep the
        # runner's own smoke gate active while still selecting the registered
        # pair explicitly.
        command += ["--repeat-index", "0", "--smoke"]
    return_code = run(command)
    if output.is_dir():
        write_manifest(output, mode=mode_name, run_id=args.run_id)
        validation_code = validate(output)
    else:
        validation_code = 2
    # Preserve a non-zero runner status while still emitting the validator's
    # fail-closed artifact for any partially executed smoke/extension.
    return return_code if return_code != 0 else validation_code


if __name__ == "__main__":
    raise SystemExit(main())
