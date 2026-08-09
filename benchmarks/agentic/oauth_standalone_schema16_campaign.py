#!/usr/bin/env python3
"""Execute the preregistered schema-16 OAuth no-marker smoke or extension."""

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
VALIDATOR = HERE / "oauth_standalone_schema16_validate.py"
PLAN = HERE / "preregistration.oauth.schema16.json"
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv: list[str]) -> int:
    return subprocess.run(argv, cwd=REPO, check=False).returncode


def write_manifest(output: Path, *, mode: str, run_id: str) -> None:
    output.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 16,
        "mode": mode,
        "run_id": run_id,
        "plan_sha256": sha256(PLAN),
        "route": "codex_app_server -> cash_burst -> no_marker_loopback -> chatgpt_oauth_responses",
        "provider_scope": "supported ChatGPT OAuth standalone route only",
        "policies": ["none", "adaptive"],
        "condition": "one_hour_idle_boundary",
    }
    (output / "oauth_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )


def merge_passing_smoke_pair(smoke_output: Path, output: Path) -> None:
    smoke_records = smoke_output / "trajectories.jsonl"
    extension_records = output / "trajectories.jsonl"
    if not smoke_records.is_file() or not extension_records.is_file():
        raise SystemExit("schema-16 extension records are missing")
    smoke_lines = [line for line in smoke_records.read_text().splitlines() if line]
    extension_lines = [line for line in extension_records.read_text().splitlines() if line]
    smoke_ids = {json.loads(line)["trajectory_id"] for line in smoke_lines}
    extension_ids = {json.loads(line)["trajectory_id"] for line in extension_lines}
    if len(smoke_lines) != 2 or len(smoke_ids) != 2 or smoke_ids & extension_ids:
        raise SystemExit("schema-16 smoke pair cannot be merged without duplication")
    extension_records.write_text("\n".join([*smoke_lines, *extension_lines]) + "\n")


def validate(output: Path) -> int:
    completed = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR),
            str(output),
            "--plan",
            str(PLAN),
        ],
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
    smoke_output: Path | None = None
    if args.extend:
        smoke_output = args.smoke_run.resolve()
        manifest = smoke_output / "oauth_manifest.json"
        validation = smoke_output / "oauth-validation.json"
        if not manifest.is_file() or json.loads(manifest.read_text()).get("mode") != "smoke":
            raise SystemExit("--smoke-run is not a schema-16 smoke output")
        manifest_value = json.loads(manifest.read_text())
        if manifest_value.get("schema_version") != 16 or manifest_value.get(
            "plan_sha256"
        ) != sha256(PLAN):
            raise SystemExit("--smoke-run is not registered to schema 16")
        if not validation.is_file():
            raise SystemExit("refusing extension: the required smoke validation is missing")
        smoke_validation = json.loads(validation.read_text())
        if (
            smoke_validation.get("valid") is not True
            or smoke_validation.get("decision") != "SMOKE_PASS_OAUTH_STANDALONE"
        ):
            raise SystemExit(
                "refusing extension: the smoke pair did not prove both strictly lower "
                "raw provider tokens and canonical normalized total"
            )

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
        "one_hour_idle_boundary",
        "--policy",
        "none",
        "--policy",
        "adaptive",
        "--repeat-limit",
        "3",
    ]
    if args.smoke:
        command += ["--repeat-index", "0", "--smoke-pair"]
    else:
        # The passing smoke pair is copied into the extension ledger. Only
        # newly independent repeats are executed here; repeat 0 is never rerun.
        command += ["--repeat-index", "1", "--repeat-index", "2"]
    return_code = run(command)
    if output.is_dir():
        if smoke_output is not None:
            merge_passing_smoke_pair(smoke_output, output)
        write_manifest(output, mode=mode_name, run_id=args.run_id)
        validation_code = validate(output)
    else:
        validation_code = 2
    return return_code if return_code != 0 else validation_code


if __name__ == "__main__":
    raise SystemExit(main())
