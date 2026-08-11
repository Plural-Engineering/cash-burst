#!/usr/bin/env python3
"""Measure chained OpenAI compaction on one intact LongMemEval record."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "benchmarks/agentic/results/cache-strategy-long-context-dataset-20260810/measurement.json"
COMMIT = "98d7416c24c778c2fee6e6f3006e7a073259d48f"
URL = f"https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/{COMMIT}/longmemeval_m_cleaned.json"
REPOSITORY = "https://github.com/xiaowu0162/LongMemEval"
REPOSITORY_COMMIT = "9e0b455f4ef0e2ab8f2e582289761153549043fc"
PAPER = "https://arxiv.org/abs/2410.10813"
SOURCE_SIZE_BYTES = 2_737_100_077
SOURCE_XLINKED_SHA256 = "9d79e5524794a2e6900a3aa9cb7d9152c5a3e8319c9a87c25494ba1eacee495f"
RANGE_BYTES = 8 * 1024 * 1024
DEFAULT_MODEL = "gpt-5.6-terra"
MODEL_RATES = {
    "gpt-5.6-sol": ((5.0, 0.5, 6.25, 30.0), (10.0, 1.0, 12.5, 45.0)),
    "gpt-5.6-terra": ((2.0, 0.2, 2.5, 12.0), (4.0, 0.4, 5.0, 18.0)),
}
UPSTREAM = "https://chatgpt.com/backend-api/codex"
REPLAY_INSTRUCTIONS = "Reply with exactly one period and nothing else."
REPLAY_TURN = {"role": "user", "content": "Reply now."}


class LiveProbeError(RuntimeError):
    pass


def compact_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def load_source(path: Path | None) -> bytes:
    if path:
        return path.read_bytes()
    request = urllib.request.Request(URL, headers={"Range": f"bytes=0-{RANGE_BYTES - 1}"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read(RANGE_BYTES)


def first_record(data: bytes) -> dict[str, Any]:
    text = data.decode("utf-8")
    start = 1 if text.startswith("[") else 0
    while start < len(text) and text[start].isspace():
        start += 1
    record, _ = json.JSONDecoder().raw_decode(text, start)
    if not isinstance(record, dict):
        raise ValueError("first dataset value is not an object")
    return record


def native_boundaries(session_count: int) -> list[int]:
    if session_count < 4:
        raise ValueError("at least four LongMemEval sessions are required")
    return [(session_count * numerator + 3) // 4 for numerator in range(1, 5)]


def validate_record(record: dict[str, Any]) -> tuple[list[list[dict[str, str]]], list[str], list[str]]:
    sessions = record.get("haystack_sessions")
    dates = record.get("haystack_dates")
    session_ids = record.get("haystack_session_ids")
    if not all(isinstance(value, list) for value in (sessions, dates, session_ids)):
        raise ValueError("LongMemEval session arrays are missing")
    if not len(sessions) == len(dates) == len(session_ids):
        raise ValueError("LongMemEval session arrays are misaligned")
    cleaned: list[list[dict[str, str]]] = []
    for session in sessions:
        if not isinstance(session, list):
            raise ValueError("LongMemEval session is not a turn array")
        turns: list[dict[str, str]] = []
        for turn in session:
            if not isinstance(turn, dict):
                raise ValueError("LongMemEval turn is not an object")
            role, content = turn.get("role"), turn.get("content")
            if role not in {"user", "assistant"} or not isinstance(content, str):
                raise ValueError("LongMemEval turn lacks a supported role/content pair")
            turns.append({"role": role, "content": content})
        cleaned.append(turns)
    if not all(isinstance(value, str) for value in dates + session_ids):
        raise ValueError("LongMemEval dates and session ids must be strings")
    return cleaned, dates, session_ids


def build_measurement(record: dict[str, Any], model: str = DEFAULT_MODEL) -> dict[str, Any]:
    sessions, dates, session_ids = validate_record(record)
    role_counts: dict[str, int] = {}
    for session in sessions:
        for turn in session:
            role_counts[turn["role"]] = role_counts.get(turn["role"], 0) + 1
    checkpoints = []
    previous = 0
    for boundary in native_boundaries(len(sessions)):
        new_turns = [turn for session in sessions[previous:boundary] for turn in session]
        cumulative_turns = [turn for session in sessions[:boundary] for turn in session]
        checkpoints.append(
            {
                "session_boundary": boundary,
                "fraction_of_record": boundary / len(sessions),
                "new_sessions": boundary - previous,
                "new_turns": len(new_turns),
                "cumulative_turns": len(cumulative_turns),
                "new_turns_sha256": hashlib.sha256(compact_json(new_turns)).hexdigest(),
                "cumulative_history_sha256": hashlib.sha256(compact_json(cumulative_turns)).hexdigest(),
                "provider_status": "PENDING_LIVE_RUN",
            }
        )
        previous = boundary
    return {
        "schema_version": 2,
        "evidence_class": "public_dataset_protocol_registered_no_provider_telemetry",
        "status": "READY_FOR_LIVE_RUN",
        "source": {
            "name": "LongMemEval cleaned medium",
            "repository": REPOSITORY,
            "repository_commit": REPOSITORY_COMMIT,
            "paper": PAPER,
            "license": "MIT",
            "dataset_url": URL,
            "dataset_commit": COMMIT,
            "source_file_size_bytes": SOURCE_SIZE_BYTES,
            "source_file_sha256_from_huggingface_xlinked_etag": SOURCE_XLINKED_SHA256,
            "locally_downloaded_bytes": RANGE_BYTES,
            "selection": "first complete evaluation record; every original role/content turn used once in original session order",
            "metadata_handling": "session dates and ids are hashed for provenance but were not inserted into message content; this measures transcript compaction, not LongMemEval QA scoring",
        },
        "record": {
            "canonical_record_sha256": hashlib.sha256(compact_json(record)).hexdigest(),
            "history_sha256": hashlib.sha256(compact_json(sessions)).hexdigest(),
            "dates_sha256": hashlib.sha256(compact_json(dates)).hexdigest(),
            "session_ids_sha256": hashlib.sha256(compact_json(session_ids)).hexdigest(),
            "sessions": len(sessions),
            "turns": sum(map(len, sessions)),
            "role_counts": role_counts,
            "content_bodies_emitted": False,
        },
        "protocol": {
            "model": model,
            "pricing_source": f"https://developers.openai.com/api/docs/models/{model}",
            "route": "OpenAI ChatGPT OAuth Responses endpoint",
            "checkpoint_rule": "ceil(25%), ceil(50%), ceil(75%), and 100% of native session count",
            "chaining": "carry each canonical compact output forward, then append the next original sessions",
            "replay_measurement": "POST canonical compact output plus one fixed tiny resume turn to /responses with store=false, reasoning none, and low verbosity; record terminal usage only",
            "replay_probe_instructions_sha256": hashlib.sha256(REPLAY_INSTRUCTIONS.encode()).hexdigest(),
            "replay_probe_turn_sha256": hashlib.sha256(compact_json(REPLAY_TURN)).hexdigest(),
            "automatic_retries": False,
            "synthetic_keepalive_traffic": False,
            "provider_bodies_persisted": False,
            "semantic_contents_inspected": False,
        },
        "checkpoints": checkpoints,
    }


def _usage(value: dict[str, Any]) -> dict[str, int]:
    details = value.get("input_tokens_details") or {}
    result = {
        "input_tokens": int(value["input_tokens"]),
        "output_tokens": int(value.get("output_tokens", 0)),
        "cached_tokens": int(details.get("cached_tokens", 0)),
        "cache_write_tokens": int(details.get("cache_write_tokens", 0)),
    }
    if min(result.values()) < 0 or result["cached_tokens"] + result["cache_write_tokens"] > result["input_tokens"]:
        raise LiveProbeError("provider returned invalid usage counters")
    return result


def api_equivalent_cost_micro_usd(usage: dict[str, int], model: str) -> int:
    rates = MODEL_RATES.get(model)
    if rates is None:
        raise ValueError(f"missing pricing for {model}")
    input_rate, cached_rate, write_rate, output_rate = rates[usage["input_tokens"] > 272_000]
    uncached = usage["input_tokens"] - usage["cached_tokens"] - usage["cache_write_tokens"]
    return round(
        uncached * input_rate
        + usage["cached_tokens"] * cached_rate
        + usage["cache_write_tokens"] * write_rate
        + usage["output_tokens"] * output_rate
    )


class OpenAIClient:
    def __init__(self, auth_path: Path, model: str):
        auth = json.loads(auth_path.read_text())
        tokens = auth.get("tokens") or {}
        access_token, account_id = tokens.get("access_token"), tokens.get("account_id")
        if not isinstance(access_token, str) or not access_token or not isinstance(account_id, str) or not account_id:
            raise LiveProbeError("authenticated ChatGPT OAuth tokens are unavailable")
        self.headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id,
            "originator": "codex_cli_rs",
            "Content-Type": "application/json",
        }
        self.model = model

    def post(self, path: str, body: dict[str, Any], *, accept: str, timeout: int = 600) -> tuple[bytes, float]:
        request = urllib.request.Request(
            UPSTREAM + path,
            data=compact_json(body),
            headers={**self.headers, "Accept": accept},
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read(), round(time.monotonic() - started, 3)
        except urllib.error.HTTPError as error:
            raw = error.read(16_384)
            try:
                value = json.loads(raw)
                detail = value.get("detail") or (value.get("error") or {}).get("message")
            except Exception:
                detail = None
            raise LiveProbeError(f"OpenAI {path} returned HTTP {error.code}" + (f": {detail}" if detail else "")) from error

    def compact(self, context: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int], float]:
        raw, elapsed = self.post(
            "/responses/compact",
            {"model": self.model, "input": context},
            accept="application/json",
        )
        value = json.loads(raw)
        output = value.get("output")
        if value.get("object") != "response.compaction" or not isinstance(output, list) or not output:
            raise LiveProbeError("OpenAI returned an invalid compaction envelope")
        return output, _usage(value.get("usage") or {}), elapsed

    def replay(self, compacted: list[dict[str, Any]]) -> tuple[dict[str, int], float]:
        raw, elapsed = self.post(
            "/responses",
            {
                "model": self.model,
                "instructions": REPLAY_INSTRUCTIONS,
                "input": [*compacted, REPLAY_TURN],
                "store": False,
                "stream": True,
                "reasoning": {"effort": "none"},
                "text": {"verbosity": "low"},
            },
            accept="text/event-stream",
        )
        terminal = None
        event_types: list[str] = []
        for line in raw.splitlines():
            if not line.startswith(b"data: "):
                continue
            try:
                event = json.loads(line[6:])
            except json.JSONDecodeError:
                continue
            if isinstance(event.get("type"), str):
                event_types.append(event["type"])
            if event.get("type") == "response.completed":
                terminal = event.get("response")
        if not isinstance(terminal, dict) or terminal.get("status") != "completed":
            raise LiveProbeError(
                "OpenAI replay lacked a terminal completed response; events="
                + ",".join(dict.fromkeys(event_types))
            )
        return _usage(terminal.get("usage") or {}), elapsed


def run_live(record: dict[str, Any], measurement: dict[str, Any], client: OpenAIClient, out: Path) -> dict[str, Any]:
    model = measurement["protocol"]["model"]
    if out.is_file():
        prior = json.loads(out.read_text())
        if prior.get("completed_checkpoints"):
            measurement["prior_attempt"] = {
                "status": prior.get("status"),
                "completed_checkpoints": prior.get("completed_checkpoints"),
                "checkpoint_summaries": [
                    {
                        "session_boundary": row.get("session_boundary"),
                        "provider_status": row.get("provider_status"),
                        "compact_input_tokens": (row.get("compact_usage") or {}).get("input_tokens"),
                        "compacted_replay_input_tokens": row.get("compacted_replay_input_tokens"),
                    }
                    for row in prior.get("checkpoints", [])
                    if row.get("provider_status") == "MEASURED_OPENAI_LIVE"
                ],
                "reason": "replay after checkpoint 3 lacked a terminal completed response when no new user turn was supplied",
            }
    sessions, _, _ = validate_record(record)
    context: list[dict[str, Any]] = []
    previous = 0
    total_cost = 0
    for index, checkpoint in enumerate(measurement["checkpoints"]):
        boundary = checkpoint["session_boundary"]
        context.extend(turn for session in sessions[previous:boundary] for turn in session)
        input_hash = hashlib.sha256(compact_json(context)).hexdigest()
        compacted, compact_usage, compact_seconds = client.compact(context)
        try:
            replay_usage, replay_seconds = client.replay(compacted)
        except LiveProbeError as error:
            checkpoint.update(
                {
                    "provider_status": "COMPACT_MEASURED_REPLAY_FAILED",
                    "chained_input_items": len(context),
                    "chained_input_sha256": input_hash,
                    "compact_usage": compact_usage,
                    "compact_output_items": len(compacted),
                    "compact_output_sha256": hashlib.sha256(compact_json(compacted)).hexdigest(),
                    "replay_error": str(error),
                    "latency_seconds": {"compact": compact_seconds},
                }
            )
            context = compacted
            previous = boundary
            measurement["status"] = "PARTIAL_REPLAY_TELEMETRY"
            measurement["evidence_class"] = "live_openai_provider_telemetry_public_dataset_content_blind"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(measurement, indent=2, sort_keys=True) + "\n")
            print(f"checkpoint {index + 1}/{len(measurement['checkpoints'])}: sessions={boundary} replay_failed")
            continue
        compact_cost = api_equivalent_cost_micro_usd(compact_usage, model)
        replay_cost = api_equivalent_cost_micro_usd(replay_usage, model)
        total_cost += compact_cost + replay_cost
        checkpoint.update(
            {
                "provider_status": "MEASURED_OPENAI_LIVE",
                "chained_input_items": len(context),
                "chained_input_sha256": input_hash,
                "compact_usage": compact_usage,
                "compact_output_items": len(compacted),
                "compact_output_sha256": hashlib.sha256(compact_json(compacted)).hexdigest(),
                "compacted_replay_usage": replay_usage,
                "compacted_replay_input_tokens": replay_usage["input_tokens"],
                "replay_includes_fixed_probe_turn": True,
                "reduction_vs_compact_input_percent": round(
                    (1 - replay_usage["input_tokens"] / compact_usage["input_tokens"]) * 100,
                    6,
                ),
                "latency_seconds": {"compact": compact_seconds, "replay": replay_seconds},
                "api_equivalent_cost_micro_usd": {"compact": compact_cost, "replay": replay_cost},
            }
        )
        context = compacted
        previous = boundary
        has_failure = any(row.get("provider_status") == "COMPACT_MEASURED_REPLAY_FAILED" for row in measurement["checkpoints"])
        measurement["status"] = (
            "RUNNING"
            if index + 1 < len(measurement["checkpoints"])
            else "PARTIAL_REPLAY_TELEMETRY"
            if has_failure
            else "COMPLETE"
        )
        measurement["evidence_class"] = "live_openai_provider_telemetry_public_dataset_content_blind"
        measurement["completed_checkpoints"] = index + 1
        measurement["api_equivalent_cost_micro_usd"] = total_cost
        measurement["api_equivalent_cost_usd"] = round(total_cost / 1_000_000, 6)
        measurement["actual_billing"] = "ChatGPT OAuth route; token-priced API-equivalent cost only, not an invoice claim"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(measurement, indent=2, sort_keys=True) + "\n")
        print(
            f"checkpoint {index + 1}/{len(measurement['checkpoints'])}: "
            f"sessions={boundary} compact_input={compact_usage['input_tokens']} "
            f"replay_input={replay_usage['input_tokens']}"
        )
    return measurement


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="Optional local JSON prefix/full file")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--live", action="store_true", help="Issue the preregistered no-retry OpenAI calls")
    parser.add_argument("--auth", type=Path, default=Path.home() / ".codex/auth.json")
    parser.add_argument("--model", choices=tuple(MODEL_RATES), default=DEFAULT_MODEL)
    args = parser.parse_args(argv)
    out = args.out or (OUT if args.live else None)
    if out is None:
        parser.error("--out is required for an offline protocol preview; the default path preserves live evidence")
    record = first_record(load_source(args.input))
    measurement = build_measurement(record, args.model)
    if args.live:
        run_live(record, measurement, OpenAIClient(args.auth, args.model), out)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(measurement, indent=2, sort_keys=True) + "\n")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
