"""Fail-closed protocol and provenance helpers for the official BFCL adapter."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SOURCE_URL = "https://github.com/ShishirPatil/gorilla.git"
SOURCE_REVISION = "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8"
SOURCE_SUBDIR = "berkeley-function-call-leaderboard"
BFCL_RELEASE = "2026.3.23"
BFCL_WHEEL = "bfcl_eval-2026.3.23-py3-none-any.whl"
BFCL_WHEEL_URL = (
    "https://files.pythonhosted.org/packages/ba/41/"
    "ed458527c770c50225b60bae3b0c3444b26804ee455fa2d8f187018d2cb2/"
    "bfcl_eval-2026.3.23-py3-none-any.whl"
)
BFCL_WHEEL_SHA256 = "3bb6dfa5f0c68ad403c9ec50b00db2bb3b4cc9b38ab1ff33f48fe30d853d3a0a"

TEST_CATEGORY = "multi_turn_long_context"
TASK_ID = "multi_turn_long_context_109"
TASK_SELECTOR = f"{TEST_CATEGORY}/{TASK_ID}"
# Legacy selectors remain registered only so migration and negative tests can
# prove that the long-context campaign never falls back to a base category.
LEGACY_TEST_CATEGORY = "multi_turn_base"
LEGACY_TASK_ID = "multi_turn_base_1"
LEGACY_TASK_SELECTOR = f"{LEGACY_TEST_CATEGORY}/{LEGACY_TASK_ID}"
OFFICIAL_SCORER = (
    "bfcl_eval.eval_checker.multi_turn_eval.multi_turn_checker.multi_turn_checker"
)

COMMON_SOURCE_FILES = {
    "scorer": (
        "bfcl_eval/eval_checker/multi_turn_eval/multi_turn_checker.py",
        "b3b787515eda3bf0e365e39634a8fc7f831763f010f716d35d86f96fd5aab1b5",
    ),
    "scorer_runtime": (
        "bfcl_eval/eval_checker/multi_turn_eval/multi_turn_utils.py",
        "9fdbd779ec715959c310445b54b431e91abaa8b45a302abb6fd8db8d61b62ba2",
    ),
}

# SOURCE_FILES retains the old runtime-marker shape. New callers must use
# source_files_for_task() so dataset and truth files are bound to the exact
# registered selector.
SOURCE_FILES = {
    "dataset": (
        "bfcl_eval/data/BFCL_v4_multi_turn_base.json",
        "1a21a995d06fd6f20ba55de7bced30ef953ec35e998f502ec2ecf4d66ef1c43a",
    ),
    "ground_truth": (
        "bfcl_eval/data/possible_answer/BFCL_v4_multi_turn_base.json",
        "1fee67823b317571649177dd89d63969feaae4e810cc7448ee55ba797fb7c8fc",
    ),
    **COMMON_SOURCE_FILES,
}

_BASE_TASK_FILES = {
    "dataset": SOURCE_FILES["dataset"],
    "ground_truth": SOURCE_FILES["ground_truth"],
}
_LONG_CONTEXT_TASK_FILES = {
    "dataset": (
        "bfcl_eval/data/BFCL_v4_multi_turn_long_context.json",
        "78c3268c5cc8e97c0f4ec6c811b3b9a2bba14323b1830b7a874b06d822749324",
    ),
    "ground_truth": (
        "bfcl_eval/data/possible_answer/BFCL_v4_multi_turn_long_context.json",
        "e82aa0e839c39d23c64a05834f7ae024d7c9738ec21738ecee78dc876e3d0d18",
    ),
}
# The active adapter default is the schema-8 long-context task. Keep the old
# base mapping inside TASK_SPECS, but expose the active source-file pin here.
SOURCE_FILES = {**_LONG_CONTEXT_TASK_FILES, **COMMON_SOURCE_FILES}
TASK_SPECS = {
    LEGACY_TASK_SELECTOR: {
        "task_id": LEGACY_TASK_ID,
        "category": LEGACY_TEST_CATEGORY,
        "long_context": False,
        "turn_count": 4,
        "ground_truth_call_count": 6,
        "classes": ("GorillaFileSystem",),
        "task_sha256": "adbf36cd8ecb38eab1413c434b841f741af6a951903a191b7a940a90cf7ce346",
        "ground_truth_sha256": "0f8d143d8ae2cb533292be8746bbc7e2d1b80966f4e7d0cd91491a507f802905",
        "source_files": _BASE_TASK_FILES,
        "function_docs": {
            "gorilla_file_system.json": "c4c1b741c71e2a17c97a5dc9c4a91d89978c4eaece56494d14272d5df6c650e9"
        },
    },
    "multi_turn_base/multi_turn_base_131": {
        "task_id": "multi_turn_base_131",
        "category": "multi_turn_base",
        "long_context": False,
        "turn_count": 7,
        "ground_truth_call_count": 7,
        "classes": ("MessageAPI", "TradingBot"),
        "task_sha256": "2ea49766caea244141271da82b335db701f5b9a7474235bec651da4406a5f169",
        "ground_truth_sha256": "86bc8dfa29c85ce915fe77f46854c21737410ccb69d14a81acae3889137fbff8",
        "source_files": _BASE_TASK_FILES,
        "function_docs": {
            "message_api.json": "4d58ea933a5d2b280d7a52366617fb47fecd333d7b0e08e724db6fa12fb5f847",
            "trading_bot.json": "1a7933fd8f0cb8fbec38aeae05cb8c24132747cad4904fe1c13ac3d01fc22c2d",
        },
    },
    TASK_SELECTOR: {
        "task_id": TASK_ID,
        "category": TEST_CATEGORY,
        "long_context": True,
        "turn_count": 7,
        "ground_truth_call_count": 7,
        "classes": ("TwitterAPI", "TradingBot"),
        "task_sha256": "d7d66016af3e62698cce6d276e54f2b4c577d270e6bd7116b7075badb1f5ce62",
        "ground_truth_sha256": "6b0271f0d5b9a26011d19bd5118ac209c91e190a5bdeca4fd531eae21f713a38",
        "dataset_sha256": "78c3268c5cc8e97c0f4ec6c811b3b9a2bba14323b1830b7a874b06d822749324",
        "dataset_path": "bfcl_eval/data/BFCL_v4_multi_turn_long_context.json",
        "ground_truth_path": "bfcl_eval/data/possible_answer/BFCL_v4_multi_turn_long_context.json",
        "source_files": _LONG_CONTEXT_TASK_FILES,
        "function_docs": {
            "posting_api.json": "87f9fc404a06e4107d7c366f1399c596440e84c16cb119faf374b2f532d86e8b",
            "trading_bot.json": "1a7933fd8f0cb8fbec38aeae05cb8c24132747cad4904fe1c13ac3d01fc22c2d",
        },
        "history_probe": {
            "older_than_final_turns": 2,
            "serialized_bytes_approximate": 49166,
            "comparison_selector": "multi_turn_base/multi_turn_base_131",
            "comparison_statement": "materially more removable history than the prior seven-turn base task",
        },
        "executor_semantics": {
            "function": "bfcl_eval.eval_checker.multi_turn_eval.multi_turn_utils.execute_multi_turn_func_call",
            "argument": "long_context",
            "value": True,
            "state_scope": "initial_config is deep-copied on first instance and reused across official turns",
        },
    },
    "multi_turn_long_context/multi_turn_long_context_110": {
        "task_id": "multi_turn_long_context_110",
        "category": "multi_turn_long_context",
        "long_context": True,
        "turn_count": 6,
        "ground_truth_call_count": 8,
        "classes": ("TradingBot", "TicketAPI"),
        "task_sha256": "7ada8f90b17df0aa3a23c2e4a074cb53f9ded1de48ed55606997182a28237283",
        "ground_truth_sha256": "fa7f5bbd1393a6bd4bc0fe0e4cf7f5e71626d40f1123f79a58b714347242c51a",
        "dataset_sha256": "78c3268c5cc8e97c0f4ec6c811b3b9a2bba14323b1830b7a874b06d822749324",
        "ground_truth_path": "bfcl_eval/data/possible_answer/BFCL_v4_multi_turn_long_context.json",
        "source_files": _LONG_CONTEXT_TASK_FILES,
        "function_docs": {
            "ticket_api.json": "31324e0380782664fe82ba05bd23517808ad55692b45a5fe7c3d4d395fe4f0f8",
            "trading_bot.json": "1a7933fd8f0cb8fbec38aeae05cb8c24132747cad4904fe1c13ac3d01fc22c2d",
        },
    },
}

ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["tool", "done"]},
        "tool_name": {"type": "string"},
        "arguments_json": {"type": "string"},
    },
    "required": ["kind", "tool_name", "arguments_json"],
    "additionalProperties": False,
}


class ProtocolError(RuntimeError):
    """Input, source, or model output violated the registered adapter contract."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json_sha256(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def task_spec(task_selector: str) -> dict[str, Any]:
    spec = TASK_SPECS.get(task_selector)
    if spec is None:
        raise ProtocolError(f"unregistered BFCL task selector: {task_selector!r}")
    return spec


def source_files_for_task(task_selector: str) -> dict[str, tuple[str, str]]:
    """Return the exact dataset/truth/common files registered for one task."""

    spec = task_spec(task_selector)
    files = dict(spec["source_files"])
    files.update(COMMON_SOURCE_FILES)
    return files


def load_jsonl_entry(path: Path, entry_id: str) -> dict[str, Any]:
    matches: list[dict[str, Any]] = []
    try:
        lines = path.read_text().splitlines()
    except OSError as exc:
        raise ProtocolError(f"official source file is unreadable: {path}") from exc
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ProtocolError(
                f"official JSONL is malformed at {path}:{line_number}"
            ) from exc
        if not isinstance(value, dict) or not isinstance(value.get("id"), str):
            raise ProtocolError(
                f"official JSONL entry is malformed at {path}:{line_number}"
            )
        if value["id"] == entry_id:
            matches.append(value)
    if len(matches) != 1:
        raise ProtocolError(
            f"expected one official entry {entry_id!r}, found {len(matches)}"
        )
    return matches[0]


def load_function_docs(paths: list[Path]) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for path in paths:
        for line_number, line in enumerate(path.read_text().splitlines(), 1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ProtocolError(
                    f"official function docs are malformed at {path.name}:{line_number}"
                ) from exc
            if (
                not isinstance(value, dict)
                or not isinstance(value.get("name"), str)
                or not isinstance(value.get("parameters"), dict)
            ):
                raise ProtocolError(
                    f"official function doc is malformed at {path.name}:{line_number}"
                )
            docs.append(value)
    names = [doc["name"] for doc in docs]
    if not docs or len(names) != len(set(names)):
        raise ProtocolError("official function docs are empty or contain duplicates")
    return docs


def verify_official_payloads(
    package_root: Path, task_selector: str = TASK_SELECTOR
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    spec = task_spec(task_selector)
    registered_category, _, registered_id = task_selector.partition("/")
    if (
        not registered_category
        or not registered_id
        or spec.get("category") != registered_category
        or spec.get("task_id") != registered_id
        or (spec.get("long_context") is True)
        != (registered_category == "multi_turn_long_context")
    ):
        raise ProtocolError("registered BFCL category/task metadata is inconsistent")
    observed: dict[str, str] = {}
    for name, (relative, expected) in source_files_for_task(task_selector).items():
        path = package_root / relative
        if not path.is_file():
            raise ProtocolError(f"pinned official {name} file is missing")
        observed[name] = sha256_file(path)
        if observed[name] != expected:
            raise ProtocolError(
                f"pinned official {name} hash mismatch: {observed[name]}"
            )
    task = load_jsonl_entry(
        package_root / spec["source_files"]["dataset"][0], spec["task_id"]
    )
    ground_truth = load_jsonl_entry(
        package_root / spec["source_files"]["ground_truth"][0], spec["task_id"]
    )
    doc_root = package_root / "bfcl_eval/data/multi_turn_func_doc"
    doc_paths = [doc_root / name for name in sorted(spec["function_docs"])]
    for path in doc_paths:
        if not path.is_file() or sha256_file(path) != spec["function_docs"][path.name]:
            raise ProtocolError(f"registered BFCL function docs changed: {path.name}")
    docs = load_function_docs(doc_paths)
    if canonical_json_sha256(task) != spec["task_sha256"]:
        raise ProtocolError("registered BFCL task payload hash mismatch")
    if canonical_json_sha256(ground_truth) != spec["ground_truth_sha256"]:
        raise ProtocolError("registered BFCL ground truth hash mismatch")
    if tuple(task.get("involved_classes", ())) != spec["classes"]:
        raise ProtocolError("registered BFCL task changed involved classes")
    questions = task.get("question")
    truth_turns = ground_truth.get("ground_truth")
    if (
        not isinstance(questions, list)
        or len(questions) != spec["turn_count"]
        or not isinstance(truth_turns, list)
        or len(truth_turns) != len(questions)
    ):
        raise ProtocolError("registered BFCL task turn structure changed")
    if sum(len(turn) for turn in truth_turns) != spec.get("ground_truth_call_count"):
        raise ProtocolError("registered BFCL ground-truth call count changed")
    return task, ground_truth, docs, spec


def validate_endpoint(endpoint: str) -> str:
    if not isinstance(endpoint, str):
        raise ProtocolError("Cash Burst endpoint must be a string")
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "http"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/", "/v1", "/v1/"}
        or parsed.port is None
    ):
        raise ProtocolError(
            "Cash Burst endpoint must be credential-free HTTP loopback with a port"
        )
    try:
        host = ipaddress.ip_address(parsed.hostname or "")
    except ValueError as exc:
        if parsed.hostname != "localhost":
            raise ProtocolError(
                "Cash Burst endpoint must resolve syntactically to loopback"
            ) from exc
    else:
        if not host.is_loopback:
            raise ProtocolError("Cash Burst endpoint must be loopback")
    return endpoint.rstrip("/")


def validate_idle_seconds(value: float) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ProtocolError("idle duration must be numeric")
    normalized = float(value)
    if not math.isfinite(normalized) or not 0 <= normalized <= 3600:
        raise ProtocolError("idle duration must be finite and between 0 and 3600")
    return normalized


def validate_action(value: Any, tool_docs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "kind",
        "tool_name",
        "arguments_json",
    }:
        raise ProtocolError("Codex output does not match the closed action schema")
    if not all(isinstance(value[key], str) for key in value):
        raise ProtocolError("Codex action fields must all be strings")
    if value["kind"] == "done":
        if value["tool_name"] or value["arguments_json"]:
            raise ProtocolError("done action must leave tool fields empty")
        return {"kind": "done"}
    if value["kind"] != "tool" or value["tool_name"] not in tool_docs:
        raise ProtocolError("Codex selected an unavailable BFCL tool")
    try:
        arguments = json.loads(value["arguments_json"])
    except json.JSONDecodeError as exc:
        raise ProtocolError("Codex emitted malformed tool arguments JSON") from exc
    if not isinstance(arguments, dict):
        raise ProtocolError("BFCL tool arguments must decode to an object")
    _validate_arguments(arguments, tool_docs[value["tool_name"]]["parameters"])
    return {
        "kind": "tool",
        "tool_name": value["tool_name"],
        "arguments": arguments,
        "arguments_json": value["arguments_json"],
    }


def _validate_arguments(arguments: dict[str, Any], schema: dict[str, Any]) -> None:
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise ProtocolError("official BFCL tool schema is malformed")
    if not set(required).issubset(arguments):
        raise ProtocolError("BFCL tool call omits required arguments")
    if not set(arguments).issubset(properties):
        raise ProtocolError("BFCL tool call includes unknown arguments")
    for name, value in arguments.items():
        expected = properties[name].get("type")
        valid = {
            "string": isinstance(value, str),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "float": isinstance(value, (int, float)) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "array": isinstance(value, list),
            "dict": isinstance(value, dict),
            "object": isinstance(value, dict),
        }.get(expected, False)
        if not valid:
            raise ProtocolError(
                f"BFCL tool argument {name!r} does not match official type {expected!r}"
            )
        enum = properties[name].get("enum")
        if enum is not None and value not in enum:
            raise ProtocolError(
                f"BFCL tool argument {name!r} is outside its official enum"
            )


def action_to_official_call(action: dict[str, Any]) -> str:
    if action.get("kind") != "tool":
        raise ProtocolError("only tool actions map to official BFCL calls")
    arguments = action["arguments"]
    serialized = ",".join(f"{key}={value!r}" for key, value in arguments.items())
    return f"{action['tool_name']}({serialized})"


def scrub(text: str) -> str:
    """Bound logs and redact common credential-shaped fields."""
    import re

    result = text
    for marker in (
        "authorization",
        "access_token",
        "refresh_token",
        "api_key",
        "password",
    ):
        result = re.sub(
            rf"(?i)({marker}[\"'\s:=]+)[^\s,\"']+",
            r"\1[redacted]",
            result,
        )
    return result[-32_000:]
