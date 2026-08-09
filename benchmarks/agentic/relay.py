#!/usr/bin/env python3
"""No-log loopback relay for preregistered controlled cache-burst conditions.

The relay sits *after* Cash Burst, so Cash Burst sees the original request and
keeps its local session identity. Marker modes may apply a short inert prefix,
while the explicit ``none`` mode forwards the caller JSON byte-for-byte and
rejects any marker. The caller-supplied ChatGPT OAuth ``prompt_cache_key``
remains stable. API-only options and content-block breakpoints are intentionally
absent. Request/response bodies and headers are never written to disk.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import secrets
import signal
import ssl
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CHECKPOINT_INSTRUCTION = (
    "Return only a JSON object with required fields facts, decisions, constraints, "
    "open_tasks, artifacts, recent_context. Do not include credentials, secrets, "
    "hidden reasoning, or claims unsupported by the conversation."
)
CONTROL_MARKER_PREFIX = "<!-- cash-burst-cache-control:"
CONTROL_MARKER_SUFFIX = (
    " -->\nThe preceding marker is inert evaluation metadata; ignore it and "
    "follow the original instructions below."
)
CONTROL_MARKER_LOCATION = "instructions_or_developer_prefix"
CONTROL_MARKER_TOKEN_LENGTH_METHOD = "fixed_ascii_codepoint_length"
HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_ERROR_DIAGNOSTIC_BODY_BYTES = 64 * 1024
MAX_ERROR_MESSAGE_CHARS = 240
_SAFE_ERROR_ATOM = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-/\[\]]{0,95}$")
_SECRET_SHAPED_ATOM = re.compile(
    r"(?i)(?:bearer|authorization|password|secret|api[_-]?key|sk-[A-Za-z0-9_-]+)"
)
_UUID_OR_LONG_HEX = re.compile(
    r"(?i)(?:[0-9a-f]{8}-[0-9a-f-]{27,}|[0-9a-f]{16,})"
)
_SAFE_MESSAGE_WORDS = frozenset(
    """a additional allowed an and are array at be boolean but cannot code context
    does error expected false field for format has in include includes integer invalid
    is length long maximum minimum missing model must not null number object of one
    only or parameter properties property provided required response schema short
    strict string supplied support supported supports the to too true type unknown
    unsupported valid value was were with without""".split()
)


class RelaySafetyError(ValueError):
    """The requested forced-burst manipulation cannot be performed exactly."""


def _safe_error_atom(value: Any) -> str | None:
    if not isinstance(value, str) or not _SAFE_ERROR_ATOM.fullmatch(value):
        return None
    if _SECRET_SHAPED_ATOM.search(value) or _UUID_OR_LONG_HEX.search(value):
        return None
    return value


def _scrub_error_message(value: Any) -> str | None:
    """Return a diagnostic template without retaining arbitrary upstream text."""

    if not isinstance(value, str):
        return None
    # Quoted spans are where providers commonly echo field values or input.
    without_values = re.sub(r"""(?s)(["']).*?\1""", " redacted ", value)
    # Never retain anything following an explicit sensitive-value marker.
    without_values = re.sub(
        r"(?is)\b(?:authorization|bearer|password|secret|api[_ -]?key|"
        r"request[ _-]?id|prompt|input|content|body)\b.*",
        " redacted ",
        without_values,
    )
    words = re.findall(r"[A-Za-z]+", without_values.casefold())
    scrubbed: list[str] = []
    for word in words:
        replacement = word if word in _SAFE_MESSAGE_WORDS else "[redacted]"
        if not scrubbed or scrubbed[-1] != replacement:
            scrubbed.append(replacement)
    if not scrubbed:
        return None
    return " ".join(scrubbed)[:MAX_ERROR_MESSAGE_CHARS].rstrip()


def _relay_safety_reason(error: RelaySafetyError) -> str:
    """Classify a relay rejection without retaining request-derived text."""

    message = str(error)
    exact = (
        ("request already contains a cache-control marker", "existing_control_marker"),
        (
            "request contains a cache-control marker in no-marker mode",
            "control_marker_present_no_marker_mode",
        ),
        (
            "no-marker passthrough changed request semantics",
            "no_marker_semantics_validation",
        ),
        ("forwarded marker proof is missing", "marker_proof_missing"),
        ("control marker must be fixed-size lowercase hex", "marker_format_validation"),
        ("control marker rewrite changed request semantics", "marker_semantics_validation"),
        ("generated control marker could not be removed", "marker_remove_validation"),
        ("generated control marker is not an instructions prefix", "marker_prefix_validation"),
        ("developer prefix lacks text content", "developer_prefix_no_text"),
        ("instructions prefix lacks text content", "instructions_prefix_no_text"),
    )
    for needle, category in exact:
        if needle in message:
            return category
    if message.startswith("prompt content, task payload, or tool relationships changed"):
        return message
    if "marker" in message:
        return message
    categories = (
        ("prompt_cache_key", "prompt_cache_key_validation"),
        ("marker", "control_marker_validation"),
        ("prompt content", "prompt_content_preservation"),
        ("task payload", "prompt_content_preservation"),
        ("tool relationships", "prompt_content_preservation"),
        ("request body", "request_json_validation"),
        ("request root", "request_json_validation"),
        ("instructions prefix", "prefix_validation"),
        ("developer prefix", "prefix_validation"),
    )
    for needle, category in categories:
        if needle in message:
            return category
    return "relay_safety_error"


def _documented_error_object(value: Any) -> dict[str, Any] | None:
    """Return one unambiguous error object from a Responses error envelope."""

    if not isinstance(value, dict):
        return None
    candidates: list[dict[str, Any]] = []
    if value.get("type") == "error":
        candidates.append(value)
    if isinstance(value.get("error"), dict):
        candidates.append(value["error"])
    if value.get("type") == "response.failed":
        response = value.get("response")
        if isinstance(response, dict) and isinstance(response.get("error"), dict):
            candidates.append(response["error"])
    if len(candidates) != 1:
        return None
    return candidates[0]


def _single_sse_data_value(body: bytes) -> Any:
    """Decode exactly one bounded SSE data event, rejecting ambiguous streams."""

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    events: list[str] = []
    data_lines: list[str] = []
    saw_sse_field = False
    for line in text.splitlines():
        if not line:
            if data_lines:
                events.append("\n".join(data_lines))
                data_lines = []
            continue
        if line.startswith(":"):
            saw_sse_field = True
            continue
        field, separator, value = line.partition(":")
        if not separator or field not in {"data", "event", "id", "retry"}:
            return None
        saw_sse_field = True
        if field == "data":
            data_lines.append(value[1:] if value.startswith(" ") else value)
    if data_lines:
        events.append("\n".join(data_lines))
    if not saw_sse_field or len(events) != 1:
        return None
    try:
        return json.loads(events[0])
    except json.JSONDecodeError:
        return None


def _error_object_from_body(body: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        value = _single_sse_data_value(body)
    return _documented_error_object(value)


def upstream_error_diagnostic(
    status: int, body: bytes, *, body_truncated: bool = False
) -> dict[str, Any] | None:
    """Extract a fixed, privacy-safe subset from a non-2xx JSON or SSE error."""

    if 200 <= status < 300:
        return None
    diagnostic: dict[str, Any] = {"status": status}
    if body_truncated or len(body) > MAX_ERROR_DIAGNOSTIC_BODY_BYTES:
        return diagnostic
    error = _error_object_from_body(body)
    if error is None:
        return diagnostic
    for field in ("type", "code", "param"):
        safe_value = _safe_error_atom(error.get(field))
        if safe_value is not None:
            diagnostic[field] = safe_value
    message = _scrub_error_message(error.get("message"))
    if message is not None:
        diagnostic["message"] = message
    return diagnostic


@dataclass
class SessionState:
    last_foreground_digest: bytes
    last_foreground_at: float
    marker: str
    foreground_count: int = 0
    pending_generation: int | None = None
    failed_generation: int | None = None
    pending_boundary_sequence: int | None = None
    last_boundary_sequence: int = 0
    prompt_cache_key_phase: str = "A"
    phase_prompt_cache_key: str = ""
    control_marker_phase: str = "A"


@dataclass(frozen=True)
class Classification:
    classification: str
    rewritten: bool
    forwarded_body: bytes
    session_tag: str
    elapsed_since_foreground: float | None
    control_marker_applied: bool
    session_key: bytes
    foreground_generation: int | None
    foreground_digest: bytes | None = None
    foreground_marker: str | None = None
    boundary_sequence: int | None = None
    # Structural-only observation; opaque provider bytes are never retained.
    native_compaction_items: int = 0
    prompt_cache_key_phase: str = "A"
    prompt_cache_key_rotated: bool = False
    prompt_cache_key_rewritten: bool = False
    prompt_cache_key_digest: str | None = None
    prompt_content_digest: str | None = None
    prompt_content_preserved: bool = False
    request_semantics_preserved: bool = False
    control_marker_phase: str = "A"
    control_marker_changed: bool = False
    control_marker_digest: str | None = None
    control_marker_location: str | None = None
    control_marker_byte_length: int | None = None
    control_marker_token_length: int | None = None
    control_marker_token_length_method: str | None = None
    task_payload_digest: str | None = None
    tool_relationship_digest: str | None = None


def _top_level_string_span(text: str, wanted: str) -> tuple[int, int, str]:
    """Return the source span for one top-level JSON string without reencoding.

    ``json.loads`` alone cannot prove that only one field's bytes changed.  This
    small object walker uses the standard decoder to locate value boundaries,
    rejects duplicate target fields, and leaves every other source byte intact.
    """

    decoder = json.JSONDecoder()
    length = len(text)

    def whitespace(position: int) -> int:
        while position < length and text[position] in " \t\r\n":
            position += 1
        return position

    position = whitespace(0)
    if position >= length or text[position] != "{":
        raise RelaySafetyError("request root must be a JSON object")
    position = whitespace(position + 1)
    found: tuple[int, int, str] | None = None
    if position < length and text[position] == "}":
        raise RelaySafetyError("prompt_cache_key is missing")
    while True:
        key, key_end = decoder.raw_decode(text, position)
        if not isinstance(key, str):
            raise RelaySafetyError("top-level JSON member name is not a string")
        position = whitespace(key_end)
        if position >= length or text[position] != ":":
            raise RelaySafetyError("malformed top-level JSON object")
        value_start = whitespace(position + 1)
        value, value_end = decoder.raw_decode(text, value_start)
        if key == wanted:
            if found is not None:
                raise RelaySafetyError("duplicate prompt_cache_key is unsafe")
            if not isinstance(value, str) or not value:
                raise RelaySafetyError("prompt_cache_key must be a non-empty string")
            found = (value_start, value_end, value)
        position = whitespace(value_end)
        if position >= length:
            raise RelaySafetyError("unterminated top-level JSON object")
        if text[position] == "}":
            position = whitespace(position + 1)
            if position != length:
                raise RelaySafetyError("trailing JSON data is unsafe")
            break
        if text[position] != ",":
            raise RelaySafetyError("malformed top-level JSON object")
        position = whitespace(position + 1)
    if found is None:
        raise RelaySafetyError("prompt_cache_key is missing")
    return found


def _replace_top_level_string(body: bytes, wanted: str, replacement: str) -> bytes:
    """Replace only one top-level JSON string, preserving all other members."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", replacement):
        raise RelaySafetyError("rotated prompt_cache_key is invalid")
    try:
        text = body.decode("utf-8")
        before = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("request body is not valid JSON") from error
    start, end, current = _top_level_string_span(text, wanted)
    if current == replacement:
        return body
    encoded = json.dumps(replacement, ensure_ascii=False, separators=(",", ":"))
    rewritten = (text[:start] + encoded + text[end:]).encode()
    try:
        after = json.loads(rewritten)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("rotated request body is not valid JSON") from error
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise RelaySafetyError("request root must be a JSON object")
    expected = dict(before)
    expected[wanted] = replacement
    if after != expected:
        raise RelaySafetyError("prompt_cache_key rotation changed request content")
    return rewritten


def _prompt_key_digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _marker_digest(marker: str) -> str:
    return hashlib.sha256(marker.encode()).hexdigest()[:16]


def _marker_lengths(marker: str) -> tuple[int, int]:
    """Return fixed byte/token lengths for the ASCII marker envelope.

    The relay deliberately uses an ASCII envelope with a fixed-size hex atom.
    There is no provider tokenizer in the relay process, so the registered
    token-length proof is the conservative fixed ASCII codepoint length.  A
    phase change is admitted only when both the byte and codepoint lengths
    match exactly.
    """

    text = _marker_text(marker)
    encoded = text.encode()
    return len(encoded), len(text)


def _marker_prefix(text: str, marker: str) -> str:
    marked = _marker_text(marker)
    if text == marked:
        return ""
    prefix = marked + "\n\n"
    if text.startswith(prefix):
        return text[len(prefix) :]
    raise RelaySafetyError("generated control marker is not an instructions prefix")


def _marker_text_part(content: Any, marker: str, *, remove: bool = False) -> tuple[Any, bool]:
    """Rewrite the first text-bearing developer/system content part."""

    if isinstance(content, str):
        try:
            return _marker_prefix(content, marker), True
        except RelaySafetyError:
            return content, False
    if not isinstance(content, list):
        return content, False
    rewritten = list(content)
    for index, part in enumerate(rewritten):
        if not isinstance(part, dict) or not isinstance(part.get("text"), str):
            continue
        try:
            text = _marker_prefix(part["text"], marker)
        except RelaySafetyError:
            continue
        changed = dict(part)
        changed["text"] = text
        rewritten[index] = changed
        return rewritten, True
    return content, False


def _safe_prefix_item(value: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Find the earliest developer/system item in a tokenized prompt."""

    for field in ("input", "messages"):
        items = value.get(field)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            if isinstance(role, str) and role.casefold() in {"developer", "system"}:
                return field, item
    return None


def _content_digest(value: dict[str, Any]) -> bytes:
    """Hash prompt structure while excluding the provider cache key."""
    without_key = dict(value)
    without_key.pop("prompt_cache_key", None)
    return _canonical_digest(without_key)


def _tool_relationship_digest(value: dict[str, Any]) -> str:
    """Hash tool declarations and their relationship-bearing prompt fields."""

    relationship = {
        key: value.get(key)
        for key in ("tools", "tool_choice", "parallel_tool_calls", "input", "messages")
        if key in value
    }
    return _canonical_digest(relationship).hex()


def _remove_control_marker(value: dict[str, Any], marker: str) -> bool:
    """Remove exactly the generated instructions/developer prefix marker."""

    instructions = value.get("instructions")
    if isinstance(instructions, str):
        try:
            marked_only = _marker_text(marker) + "\n\n"
            if instructions == marked_only:
                # A request without an instructions field receives a synthetic
                # inert prefix.  Removing the marker must restore that exact
                # original shape, including field absence.
                value.pop("instructions", None)
            else:
                value["instructions"] = _marker_prefix(instructions, marker)
            return True
        except RelaySafetyError:
            pass
    developer = value.get("developer")
    if isinstance(developer, str):
        try:
            value["developer"] = _marker_prefix(developer, marker)
            return True
        except RelaySafetyError:
            pass
    # When the wire request has no textual top-level prefix, the marker is a
    # synthetic developer item at the head of the Responses/Chat Completions
    # conversation.  Remove that exact item so the original list shape and
    # every task/tool item are restored byte-for-byte.
    marked = _marker_text(marker)
    for field in ("input", "messages"):
        items = value.get(field)
        if not isinstance(items, list) or not items:
            continue
        item = items[0]
        if field == "input":
            expected = {
                "role": "developer",
                "content": [{"type": "input_text", "text": marked}],
            }
        else:
            expected = {"role": "developer", "content": marked}
        if item == expected:
            items.pop(0)
            return True
    safe = _safe_prefix_item(value)
    if safe is None:
        return False
    field, item = safe
    original = item.get("content")
    rewritten, changed = _marker_text_part(original, marker, remove=True)
    if not changed:
        return False
    item["content"] = rewritten
    # ``field`` is intentionally retained in the return path for auditability;
    # the item is already a member of the parsed request object.
    _ = field
    return True


def _prepare_forwarded_body(
    body: bytes, *, effective_key: str, marker: str
) -> tuple[bytes, bytes, bool]:
    """Apply the inert prefix marker and prove that it is the only mutation."""
    try:
        before = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("request body is not valid JSON") from error
    if not isinstance(before, dict):
        raise RelaySafetyError("request root must be a JSON object")
    original_digest = _content_digest(before)
    _, _, incoming_key = _top_level_string_span(body.decode(), "prompt_cache_key")
    key_rewritten = incoming_key != effective_key
    keyed_body = (
        _replace_top_level_string(body, "prompt_cache_key", effective_key)
        if key_rewritten
        else body
    )
    forwarded = apply_control_marker(keyed_body, marker)
    try:
        after = json.loads(forwarded)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("forwarded request body is not valid JSON") from error
    if not isinstance(after, dict) or not _remove_control_marker(after, marker):
        raise RelaySafetyError("generated control marker could not be removed")
    expected = dict(before)
    expected["prompt_cache_key"] = effective_key
    if after != expected:
        changed_fields = [
            field
            for field in ("instructions", "developer", "input", "messages", "tools", "prompt_cache_key")
            if after.get(field) != expected.get(field)
        ]
        field_note = ",".join(changed_fields) or "unknown_structural_field"
        if "input" in changed_fields:
            before_input = before.get("input")
            after_input = after.get("input")
            if isinstance(before_input, list) and isinstance(after_input, list):
                changed_indexes = [
                    str(index)
                    for index in range(max(len(before_input), len(after_input)))
                    if (before_input[index] if index < len(before_input) else None)
                    != (after_input[index] if index < len(after_input) else None)
                ]
                field_note += (
                    f"; input_count={len(before_input)}/{len(after_input)}"
                    f"; input_changed_indexes={','.join(changed_indexes) or 'none'}"
                )
                if 0 < len(before_input) and 0 < len(after_input):
                    before_zero = before_input[0]
                    after_zero = after_input[0]
                    before_role = (
                        before_zero.get("role")
                        if isinstance(before_zero, dict)
                        else None
                    )
                    after_role = (
                        after_zero.get("role")
                        if isinstance(after_zero, dict)
                        else None
                    )
                    def _content_shape(item: Any) -> str:
                        if not isinstance(item, dict):
                            return type(item).__name__
                        content = item.get("content")
                        if isinstance(content, list):
                            return f"list:{len(content)}"
                        return type(content).__name__

                    field_note += (
                        f"; input0_role={before_role}/{after_role}"
                        f"; input0_content={_content_shape(before_zero)}/{_content_shape(after_zero)}"
                    )
        raise RelaySafetyError(
            "prompt content, task payload, or tool relationships changed during marker rewrite "
            f"({field_note})"
        )
    if _content_digest(after) != original_digest:
        raise RelaySafetyError("prompt content changed during marker rewrite")
    return forwarded, original_digest, key_rewritten


def _prepare_no_marker_body(
    body: bytes, *, effective_key: str
) -> tuple[bytes, bytes]:
    """Pass a caller request through byte-for-byte after fail-closed checks."""

    try:
        before = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("request body is not valid JSON") from error
    if not isinstance(before, dict):
        raise RelaySafetyError("request root must be a JSON object")
    _, _, caller_key = _top_level_string_span(body.decode(), "prompt_cache_key")
    if caller_key != effective_key:
        raise RelaySafetyError("no-marker mode cannot rewrite caller prompt_cache_key")
    if _marker_present(before):
        raise RelaySafetyError("request contains a cache-control marker in no-marker mode")

    # Do not reserialize, insert, remove, or substitute any request field in
    # this mode. Retaining the original bytes makes the semantics proof exact.
    forwarded = bytes(body)
    try:
        after = json.loads(forwarded)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("forwarded request body is not valid JSON") from error
    if forwarded != body or after != before or _content_digest(after) != _content_digest(before):
        raise RelaySafetyError("no-marker passthrough changed request semantics")
    return forwarded, _content_digest(before)


def _marker_metadata(body: bytes, marker: str) -> dict[str, Any]:
    """Return non-sensitive proof fields for one forwarded marker."""

    try:
        value = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("forwarded request body is not valid JSON") from error
    if not isinstance(value, dict):
        raise RelaySafetyError("forwarded request root is not an object")
    descriptor = _marker_descriptor(value)
    if descriptor is None or descriptor[0] != marker:
        raise RelaySafetyError("forwarded marker proof is missing")
    byte_length, token_length = _marker_lengths(marker)
    return {
        "control_marker_digest": _marker_digest(marker),
        "control_marker_location": descriptor[1],
        "control_marker_byte_length": byte_length,
        "control_marker_token_length": token_length,
        "control_marker_token_length_method": CONTROL_MARKER_TOKEN_LENGTH_METHOD,
    }


def _marker_text(marker: str) -> str:
    return CONTROL_MARKER_PREFIX + marker + CONTROL_MARKER_SUFFIX


def _prepend_prefix_marker(value: dict[str, Any], marker: str) -> str:
    """Place one inert, fixed-size marker in the earliest safe prefix.

    The marker is inserted into the top-level ``instructions``/``developer``
    text when present, otherwise into the first developer/system item.  If a
    provider request has no safe prefix field, a synthetic top-level
    ``instructions`` field contains only the inert marker; marker removal
    restores the original field absence.  A suffix user item is deliberately
    not synthesized: changing the reusable prefix is the registered
    cache-burst fault and task/tool relationships must remain byte-for-byte
    recoverable after marker removal.
    """

    marked = _marker_text(marker)
    if _marker_present(value):
        raise RelaySafetyError("request already contains a cache-control marker")
    instructions = value.get("instructions")
    if isinstance(instructions, str):
        value["instructions"] = marked + ("\n\n" if instructions else "") + instructions
        return "instructions"
    developer = value.get("developer")
    if isinstance(developer, str):
        value["developer"] = marked + ("\n\n" if developer else "") + developer
        return "developer"
    safe = _safe_prefix_item(value)
    if safe is None:
        # Prefer a synthetic developer item when the request has a tokenized
        # conversation but no existing developer/system prefix.  Responses
        # accepts this role, and exact removal restores the original list.
        for field in ("input", "messages"):
            items = value.get(field)
            if not isinstance(items, list):
                continue
            if field == "input":
                items.insert(
                    0,
                    {
                        "role": "developer",
                        "content": [{"type": "input_text", "text": marked}],
                    },
                )
            else:
                items.insert(0, {"role": "developer", "content": marked})
            return field + ".developer"
        # The Responses wire schema also accepts top-level instructions as the
        # earliest developer prefix.  Keep the separator so this synthetic
        # field is distinguishable from an original empty instructions value
        # when the proof removes the marker.
        value["instructions"] = marked + "\n\n"
        return "instructions"
    field, item = safe
    original = item.get("content")
    if isinstance(original, str):
        item["content"] = marked + ("\n\n" if original else "") + original
        return field + ".developer"
    if isinstance(original, list):
        rewritten = list(original)
        for index, part in enumerate(rewritten):
            if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                continue
            changed = dict(part)
            text = changed["text"]
            changed["text"] = marked + ("\n\n" if text else "") + text
            rewritten[index] = changed
            item["content"] = rewritten
            return field + ".developer"
    # A provider may emit a developer/system envelope whose content is
    # metadata-only.  Keep that payload untouched and add a synthetic textual
    # developer item immediately before it; exact removal restores the list.
    items = value.get(field)
    if isinstance(items, list):
        if field == "input":
            items.insert(
                0,
                {
                    "role": "developer",
                    "content": [{"type": "input_text", "text": marked}],
                },
            )
        else:
            items.insert(0, {"role": "developer", "content": marked})
        return field + ".developer"
    raise RelaySafetyError("developer prefix lacks text content")


def _marker_present(value: Any) -> bool:
    """Detect a prior marker without retaining any prompt text."""

    if isinstance(value, str):
        return CONTROL_MARKER_PREFIX in value
    if isinstance(value, list):
        return any(_marker_present(item) for item in value)
    if isinstance(value, dict):
        return any(_marker_present(item) for item in value.values())
    return False


def _marker_descriptor(value: dict[str, Any]) -> tuple[str, str] | None:
    """Return the prefix marker and its structural location, if present."""

    pattern = re.compile(
        re.escape(CONTROL_MARKER_PREFIX) + r"([0-9a-f]{48})" + re.escape(CONTROL_MARKER_SUFFIX)
    )

    def text_marker(text: Any) -> str | None:
        if not isinstance(text, str):
            return None
        match = pattern.match(text)
        return match.group(1) if match else None

    for field in ("instructions", "developer"):
        marker = text_marker(value.get(field))
        if marker is not None:
            return marker, field
    safe = _safe_prefix_item(value)
    if safe is None:
        return None
    field, item = safe
    content = item.get("content")
    marker = text_marker(content)
    if marker is not None:
        return marker, field + ".developer"
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            marker = text_marker(part.get("text"))
            if marker is not None:
                return marker, field + ".developer"
    return None


def _explicit_breakpoint_count(value: Any) -> int:
    if isinstance(value, list):
        return sum(_explicit_breakpoint_count(item) for item in value)
    if not isinstance(value, dict):
        return 0
    own = int(
        value.get("prompt_cache_breakpoint")
        == {"mode": "explicit"}
    )
    return own + sum(_explicit_breakpoint_count(item) for item in value.values())


def cache_control_proof(body: bytes) -> dict[str, Any]:
    """Return structural prompt-cache evidence without retaining prompt data."""

    try:
        value = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"available": False}
    if not isinstance(value, dict):
        return {"available": False}
    key = value.get("prompt_cache_key")
    options = value.get("prompt_cache_options")
    mode = options.get("mode") if isinstance(options, dict) else None
    ttl = options.get("ttl") if isinstance(options, dict) else None
    marker_descriptor = _marker_descriptor(value)
    marker = marker_descriptor[0] if marker_descriptor else None
    marker_location = marker_descriptor[1] if marker_descriptor else None
    marker_bytes, marker_tokens = _marker_lengths(marker) if marker else (None, None)
    breakpoints = _explicit_breakpoint_count(value)
    return {
        "available": True,
        "prompt_cache_key_present": isinstance(key, str) and bool(key),
        "prompt_cache_key_digest": (
            _prompt_key_digest(key) if isinstance(key, str) and key else None
        ),
        "prompt_cache_options_mode": mode if mode in {"implicit", "explicit"} else None,
        "prompt_cache_options_ttl": ttl if ttl == "30m" else None,
        "prompt_cache_breakpoint_count": breakpoints,
        "control_marker_digest": _marker_digest(marker) if marker else None,
        "control_marker_location": marker_location,
        "control_marker_byte_length": marker_bytes,
        "control_marker_token_length": marker_tokens,
        "control_marker_token_length_method": (
            CONTROL_MARKER_TOKEN_LENGTH_METHOD if marker else None
        ),
        "control_marker_present": marker is not None,
        "suffix_marker_field": None,
        "suffix_marker_present": False,
        "suffix_marker_after_breakpoint": False,
    }


def apply_control_marker(body: bytes, marker: str) -> bytes:
    """Prepend one fixed-size inert marker to the reusable prompt prefix."""

    try:
        before = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("request body is not valid JSON") from error
    if not isinstance(before, dict):
        raise RelaySafetyError("request root must be a JSON object")
    if not re.fullmatch(r"[0-9a-f]{48}", marker):
        raise RelaySafetyError("control marker must be fixed-size lowercase hex")
    expected = dict(before)
    # Copy mutable request containers before appending so callers never see a
    # partially modified object if validation fails.
    for field in ("input", "messages"):
        if isinstance(expected.get(field), list):
            expected[field] = [dict(item) if isinstance(item, dict) else item for item in expected[field]]
    # Copy the first safe item's nested content before mutating it.
    safe = _safe_prefix_item(expected)
    if safe is not None:
        _, item = safe
        if "content" in item:
            item["content"] = (
                list(item["content"])
                if isinstance(item.get("content"), list)
                else item.get("content")
            )
    _prepend_prefix_marker(expected, marker)
    rewritten = json.dumps(
        expected, ensure_ascii=False, separators=(",", ":")
    ).encode()
    after = json.loads(rewritten)
    if after != expected:
        raise RelaySafetyError("control marker rewrite changed request semantics")
    return rewritten


def _canonical_digest(value: dict[str, Any]) -> bytes:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).digest()


def _checkpoint_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "facts": {"type": "array", "items": {"type": "string"}},
            "decisions": {"type": "array", "items": {"type": "string"}},
            "constraints": {"type": "array", "items": {"type": "string"}},
            "open_tasks": {"type": "array", "items": {"type": "string"}},
            "artifacts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "reference": {"type": "string"},
                        "state": {"type": "string"},
                    },
                    "required": ["name", "reference", "state"],
                    "additionalProperties": False,
                },
            },
            "recent_context": {"type": "string"},
        },
        "required": [
            "facts",
            "decisions",
            "constraints",
            "open_tasks",
            "artifacts",
            "recent_context",
        ],
        "additionalProperties": False,
    }


def _is_checkpoint(value: dict[str, Any]) -> bool:
    inputs = value.get("input")
    if not isinstance(inputs, list) or not inputs:
        return False
    if inputs[-1] != {
        "role": "user",
        "content": [{"type": "input_text", "text": CHECKPOINT_INSTRUCTION}],
    }:
        return False
    text = value.get("text")
    if not isinstance(text, dict):
        return False
    expected_format = {
        "type": "json_schema",
        "name": "cash_burst_checkpoint",
        "strict": True,
        "schema": _checkpoint_schema(),
    }
    output_limit = value.get("max_output_tokens")
    return (
        text.get("format") == expected_format
        and isinstance(output_limit, int)
        and not isinstance(output_limit, bool)
        and output_limit > 0
    )


class Classifier:
    """Classify requests in memory and force a miss only at the safe boundary."""

    def __init__(
        self,
        *,
        idle_seconds: float,
        policy: str,
        marker_phase_mode: str = "single_flip",
        completion_wait_seconds: float = 600,
    ):
        if idle_seconds <= 0:
            raise RelaySafetyError("idle boundary must be positive")
        if policy not in {"none", "keep_warm", "always", "adaptive"}:
            raise RelaySafetyError("unknown Cash Burst policy")
        if marker_phase_mode not in {"single_flip", "per_boundary", "stable", "none"}:
            raise RelaySafetyError("unknown marker phase mode")
        if not 0 < completion_wait_seconds <= 600:
            raise RelaySafetyError("completion wait must be between 0 and 600 seconds")
        self.idle_seconds = idle_seconds
        self.policy = policy
        self.marker_phase_mode = marker_phase_mode
        self.completion_wait_seconds = completion_wait_seconds
        self._salt = secrets.token_bytes(32)
        self._states: dict[bytes, SessionState] = {}
        self._lock = threading.Lock()
        self._completed = threading.Condition(self._lock)

    @staticmethod
    def _new_marker() -> str:
        return secrets.token_hex(24)

    @staticmethod
    def _new_prompt_cache_key() -> str:
        return secrets.token_hex(24)

    @staticmethod
    def _native_compaction_items(value: Any) -> int:
        """Count opaque native compaction items without retaining their bytes."""

        def walk(node: Any) -> int:
            if isinstance(node, list):
                return sum(walk(item) for item in node)
            if not isinstance(node, dict):
                return 0
            own = int(
                node.get("type")
                in {"compaction", "compaction_summary", "context_compaction"}
                and isinstance(node.get("encrypted_content"), str)
                and bool(node["encrypted_content"])
            )
            return own + sum(walk(item) for item in node.values())

        return walk(value)

    @staticmethod
    def _marker_fields(
        forwarded: bytes,
        marker: str,
        *,
        phase: str,
        changed: bool,
        content_digest: bytes,
        value: dict[str, Any],
    ) -> dict[str, Any]:
        proof = _marker_metadata(forwarded, marker)
        return {
            "control_marker_phase": phase,
            "control_marker_changed": changed,
            **proof,
            "task_payload_digest": content_digest.hex(),
            "tool_relationship_digest": _tool_relationship_digest(value),
        }

    @staticmethod
    def _no_marker_fields(
        *, content_digest: bytes, value: dict[str, Any]
    ) -> dict[str, Any]:
        """Record explicit absence rather than synthesizing marker evidence."""

        return {
            "control_marker_phase": "none",
            "control_marker_changed": False,
            "control_marker_digest": None,
            "control_marker_location": None,
            "control_marker_byte_length": None,
            "control_marker_token_length": None,
            "control_marker_token_length_method": None,
            "task_payload_digest": content_digest.hex(),
            "tool_relationship_digest": _tool_relationship_digest(value),
        }

    def _prepare_request(
        self,
        body: bytes,
        *,
        effective_key: str,
        marker: str,
        phase: str,
        changed: bool,
        value: dict[str, Any],
    ) -> tuple[bytes, bytes, bool, dict[str, Any]]:
        """Prepare one provider request under the registered relay mode."""

        if self.marker_phase_mode == "none":
            if marker or phase != "none" or changed:
                raise RelaySafetyError("no-marker mode attempted control-marker mutation")
            forwarded, content_digest = _prepare_no_marker_body(
                body, effective_key=effective_key
            )
            return (
                forwarded,
                content_digest,
                False,
                self._no_marker_fields(content_digest=content_digest, value=value),
            )
        forwarded, content_digest, key_rewritten = _prepare_forwarded_body(
            body, effective_key=effective_key, marker=marker
        )
        return (
            forwarded,
            content_digest,
            key_rewritten,
            self._marker_fields(
                forwarded,
                marker,
                phase=phase,
                changed=changed,
                content_digest=content_digest,
                value=value,
            ),
        )

    def complete(
        self,
        result: Classification,
        *,
        successful: bool = True,
        now: float | None = None,
    ) -> None:
        """Publish one foreground request's terminal decision.

        A later request may only measure idle time after this decision.  Failed
        or abandoned foreground work poisons the session rather than advancing
        its activity anchor.
        """

        if result.foreground_generation is None:
            return
        clock = time.monotonic() if now is None else now
        with self._completed:
            state = self._states.get(result.session_key)
            if (
                state is not None
                and state.pending_generation == result.foreground_generation
            ):
                if successful:
                    if (
                        result.foreground_digest is None
                        or result.foreground_marker is None
                    ):
                        raise RelaySafetyError("foreground completion is missing state")
                    state.last_foreground_digest = result.foreground_digest
                    state.last_foreground_at = clock
                    state.marker = result.foreground_marker
                    state.foreground_count = result.foreground_generation
                else:
                    state.failed_generation = result.foreground_generation
                state.pending_generation = None
                self._completed.notify_all()

    def signal_idle_boundary(self, sequence: int) -> None:
        """Admit one driver-authenticated user-idle boundary.

        Elapsed relay time is deliberately not used for this decision: only the
        pinned official driver can assert that an outer BFCL user turn completed
        and its registered idle/settle interval elapsed.
        """

        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
            raise RelaySafetyError("boundary sequence is invalid")
        with self._completed:
            if len(self._states) != 1:
                raise RelaySafetyError("boundary requires exactly one session")
            state = next(iter(self._states.values()))
            self._wait_for_prior_foreground(state)
            if state.failed_generation is not None:
                raise RelaySafetyError("boundary session is failed")
            if state.foreground_count < 1:
                raise RelaySafetyError("boundary arrived before foreground completion")
            if state.pending_boundary_sequence is not None:
                raise RelaySafetyError("boundary is already pending")
            if sequence != state.last_boundary_sequence + 1:
                raise RelaySafetyError("boundary is replayed or out of order")
            state.pending_boundary_sequence = sequence

    def _wait_for_prior_foreground(self, state: SessionState) -> None:
        """Wait for the preceding foreground decision or fail closed."""

        deadline = time.monotonic() + self.completion_wait_seconds
        while state.pending_generation is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RelaySafetyError("previous foreground completion timed out")
            self._completed.wait(remaining)
        if state.failed_generation is not None:
            raise RelaySafetyError("previous foreground did not complete successfully")

    def classify(
        self, body: bytes, *, now: float | None = None, background_checkpoint: bool = False
    ) -> Classification:
        clock = time.monotonic() if now is None else now
        try:
            value = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RelaySafetyError("request body is not valid JSON") from error
        if not isinstance(value, dict):
            raise RelaySafetyError("request root must be a JSON object")
        _, _, prompt_key = _top_level_string_span(body.decode(), "prompt_cache_key")
        private_key = hashlib.sha256(self._salt + prompt_key.encode()).digest()
        session_tag = private_key.hex()[:16]
        digest = _canonical_digest(value)
        native_compaction_items = self._native_compaction_items(value)
        with self._completed:
            state = self._states.get(private_key)
            if state is None:
                if self._states:
                    raise RelaySafetyError(
                        "prompt_cache_key changed outside the registered boundary"
                    )
                if background_checkpoint:
                    raise RelaySafetyError(
                        "background checkpoint arrived before its foreground"
                    )
                no_marker_mode = self.marker_phase_mode == "none"
                marker = "" if no_marker_mode else self._new_marker()
                phase = "none" if no_marker_mode else "A"
                forwarded, content_digest, key_rewritten, marker_fields = (
                    self._prepare_request(
                        body,
                        effective_key=prompt_key,
                        marker=marker,
                        phase=phase,
                        changed=False,
                        value=value,
                    )
                )
                self._states[private_key] = SessionState(
                    b"",
                    clock,
                    marker,
                    pending_generation=1,
                    phase_prompt_cache_key=prompt_key,
                    control_marker_phase=phase,
                )
                return Classification(
                    classification="foreground_initial",
                    rewritten=False,
                    forwarded_body=forwarded,
                    session_tag=session_tag,
                    elapsed_since_foreground=None,
                    control_marker_applied=not no_marker_mode,
                    session_key=private_key,
                    foreground_generation=1,
                    foreground_digest=digest,
                    foreground_marker=marker,
                    native_compaction_items=native_compaction_items,
                    prompt_cache_key_phase="A",
                    prompt_cache_key_rewritten=key_rewritten,
                    prompt_cache_key_digest=_prompt_key_digest(prompt_key),
                    prompt_content_digest=content_digest.hex(),
                    prompt_content_preserved=True,
                    request_semantics_preserved=True,
                    **marker_fields,
                )
            self._wait_for_prior_foreground(state)
            elapsed = max(0.0, clock - state.last_foreground_at)
            # The caller-supplied OAuth cache key is intentionally stable.  A
            # marker phase flip, not key rotation, is the registered burst.
            effective_key = prompt_key
            if background_checkpoint or _is_checkpoint(value):
                forwarded, content_digest, key_rewritten, marker_fields = self._prepare_request(
                    body,
                    effective_key=effective_key,
                    marker=state.marker,
                    phase=state.control_marker_phase,
                    changed=False,
                    value=value,
                )
                return Classification(
                    classification="background_checkpoint",
                    rewritten=False,
                    forwarded_body=forwarded,
                    session_tag=session_tag,
                    elapsed_since_foreground=elapsed,
                    control_marker_applied=self.marker_phase_mode != "none",
                    session_key=private_key,
                    foreground_generation=None,
                    native_compaction_items=native_compaction_items,
                    prompt_cache_key_phase=state.prompt_cache_key_phase,
                    prompt_cache_key_rewritten=key_rewritten,
                    prompt_cache_key_digest=_prompt_key_digest(effective_key),
                    prompt_content_digest=content_digest.hex(),
                    prompt_content_preserved=True,
                    request_semantics_preserved=True,
                    **marker_fields,
                )
            if (
                self.policy == "keep_warm"
                and digest == state.last_foreground_digest
            ):
                forwarded, content_digest, key_rewritten, marker_fields = self._prepare_request(
                    body,
                    effective_key=effective_key,
                    marker=state.marker,
                    phase=state.control_marker_phase,
                    changed=False,
                    value=value,
                )
                return Classification(
                    classification="background_keep_warm",
                    rewritten=False,
                    forwarded_body=forwarded,
                    session_tag=session_tag,
                    elapsed_since_foreground=elapsed,
                    control_marker_applied=self.marker_phase_mode != "none",
                    session_key=private_key,
                    foreground_generation=None,
                    native_compaction_items=native_compaction_items,
                    prompt_cache_key_phase=state.prompt_cache_key_phase,
                    prompt_cache_key_rewritten=key_rewritten,
                    prompt_cache_key_digest=_prompt_key_digest(effective_key),
                    prompt_content_digest=content_digest.hex(),
                    prompt_content_preserved=True,
                    request_semantics_preserved=True,
                    **marker_fields,
                )

            after_idle = state.pending_boundary_sequence is not None
            force_burst = (
                after_idle
                and self.policy != "keep_warm"
                and self.marker_phase_mode not in {"stable", "none"}
            )
            key_rotated = False
            marker_changed = False
            pending_boundary = state.pending_boundary_sequence
            if force_burst and pending_boundary is not None:
                if self.marker_phase_mode == "per_boundary":
                    state.control_marker_phase = f"P{pending_boundary:03d}"
                    marker_changed = True
                elif state.control_marker_phase == "A":
                    state.control_marker_phase = "B"
                    marker_changed = True
            marker = self._new_marker() if marker_changed else state.marker
            generation = state.foreground_count + 1
            state.pending_generation = generation
            if after_idle:
                boundary_sequence = pending_boundary
                state.last_boundary_sequence = boundary_sequence
                state.pending_boundary_sequence = None
            else:
                boundary_sequence = None
            forwarded, content_digest, key_rewritten, marker_fields = self._prepare_request(
                body,
                effective_key=effective_key,
                marker=marker,
                phase=state.control_marker_phase,
                changed=marker_changed,
                value=value,
            )
            return Classification(
                classification=(
                    "foreground_resume_after_idle"
                    if after_idle
                    else "foreground_resume_before_idle"
                ),
                rewritten=force_burst,
                forwarded_body=forwarded,
                session_tag=session_tag,
                elapsed_since_foreground=elapsed,
                control_marker_applied=self.marker_phase_mode != "none",
                session_key=private_key,
                foreground_generation=generation,
                foreground_digest=digest,
                foreground_marker=marker,
                boundary_sequence=boundary_sequence,
                native_compaction_items=native_compaction_items,
                prompt_cache_key_phase=state.prompt_cache_key_phase,
                prompt_cache_key_rotated=key_rotated,
                prompt_cache_key_rewritten=key_rewritten,
                prompt_cache_key_digest=_prompt_key_digest(effective_key),
                prompt_content_digest=content_digest.hex(),
                prompt_content_preserved=True,
                request_semantics_preserved=True,
                **marker_fields,
            )


class Ledger:
    """Crash-visible, non-sensitive classification/provenance only."""

    def __init__(
        self,
        path: Path,
        *,
        policy: str,
        idle_seconds: float,
        upstream_origin: str,
        marker_phase_mode: str = "single_flip",
    ):
        self.path = path
        self.started = time.monotonic()
        self._lock = threading.Lock()
        no_marker_mode = marker_phase_mode == "none"
        self.value: dict[str, Any] = {
            "schema_version": 4,
            "safe_for_outcomes": True,
            "relay_position": "cash_burst_upstream",
            "rewrite_field": (
                None if no_marker_mode else "instructions_or_developer_control_marker"
            ),
            "control_marker_semantics": (
                "no_marker_byte_preserving_passthrough"
                if no_marker_mode
                else "inert_fixed_size_instructions_or_developer_prefix"
            ),
            "control_marker_location": (
                None if no_marker_mode else CONTROL_MARKER_LOCATION
            ),
            "control_marker_phase": (
                "none"
                if no_marker_mode
                else "phase_A_from_initial_phase_B_from_first_post_boundary_foreground"
            ),
            "control_marker_token_length_method": (
                None if no_marker_mode else CONTROL_MARKER_TOKEN_LENGTH_METHOD
            ),
            "prompt_cache_key_rotation": "stable_caller_supplied_key_no_rotation",
            "marker_phase_mode": marker_phase_mode,
            "no_marker_passthrough": no_marker_mode,
            "cash_burst_session_identity_preserved": True,
            "retained_request_bodies": False,
            "retained_response_bodies": False,
            "retained_headers": False,
            "policy": policy,
            "idle_seconds": idle_seconds,
            "upstream_origin": upstream_origin,
            "boundary_signals": [],
            "events": [],
        }
        self._flush()

    def begin(
        self,
        result: Classification,
        body_size: int,
        *,
        upstream_path: str = "/responses",
    ) -> int:
        event = {
            "sequence": 0,
            "at_seconds": round(time.monotonic() - self.started, 6),
            "classification": result.classification,
            "rewritten": result.rewritten,
            "control_marker_applied": result.control_marker_applied,
            "prompt_cache_key_phase": result.prompt_cache_key_phase,
            "prompt_cache_key_rotated": result.prompt_cache_key_rotated,
            "prompt_cache_key_rewritten": result.prompt_cache_key_rewritten,
            "prompt_cache_key_digest": result.prompt_cache_key_digest,
            "prompt_content_digest": result.prompt_content_digest,
            "prompt_content_preserved": result.prompt_content_preserved,
            "request_semantics_preserved": result.request_semantics_preserved,
            "control_marker_phase": result.control_marker_phase,
            "control_marker_changed": result.control_marker_changed,
            "control_marker_digest": result.control_marker_digest,
            "control_marker_location": result.control_marker_location,
            "control_marker_byte_length": result.control_marker_byte_length,
            "control_marker_token_length": result.control_marker_token_length,
            "control_marker_token_length_method": result.control_marker_token_length_method,
            "task_payload_digest": result.task_payload_digest,
            "tool_relationship_digest": result.tool_relationship_digest,
            "session_tag": result.session_tag,
            "elapsed_since_foreground_seconds": (
                None
                if result.elapsed_since_foreground is None
                else round(result.elapsed_since_foreground, 6)
            ),
            "boundary_sequence": result.boundary_sequence,
            "request_bytes": body_size,
            "forwarded_request_bytes": len(result.forwarded_body),
            "upstream_path": upstream_path,
            "native_compaction_items_in_request": result.native_compaction_items,
            "cache_control_proof": cache_control_proof(result.forwarded_body),
            "upstream_status": None,
            "complete": False,
        }
        with self._lock:
            event["sequence"] = len(self.value["events"]) + 1
            self.value["events"].append(event)
            self._flush()
            return len(self.value["events"]) - 1

    def boundary(self, sequence: int) -> None:
        with self._lock:
            self.value["boundary_signals"].append({"sequence": sequence})
            self._flush()

    def finish(
        self,
        index: int,
        status: int,
        *,
        response_body: bytes = b"",
        response_body_truncated: bool = False,
    ) -> None:
        diagnostic = upstream_error_diagnostic(
            status, response_body, body_truncated=response_body_truncated
        )
        with self._lock:
            self.value["events"][index]["upstream_status"] = status
            if diagnostic is not None:
                self.value["events"][index][
                    "upstream_error_diagnostic"
                ] = diagnostic
            self.value["events"][index]["complete"] = True
            self._flush()

    def unsafe(self, classification: str, *, reason: str | None = None) -> None:
        with self._lock:
            self.value["safe_for_outcomes"] = False
            event = {
                "sequence": len(self.value["events"]) + 1,
                "at_seconds": round(time.monotonic() - self.started, 6),
                "classification": classification,
                "rewritten": False,
                "control_marker_applied": False,
                "session_tag": None,
                "elapsed_since_foreground_seconds": None,
                "request_bytes": None,
                "forwarded_request_bytes": None,
                "upstream_status": None,
                "complete": True,
            }
            if reason is not None:
                event["safe_diagnostic"] = reason
            self.value["events"].append(event)
            self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.value, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, self.path)


def forward_request_headers(headers: Any) -> dict[str, str]:
    connection_named = {
        value.strip().lower()
        for value in headers.get("Connection", "").split(",")
        if value.strip()
    }
    result: dict[str, str] = {}
    for name, value in headers.items():
        lower = name.lower()
        if (
            lower not in HOP_HEADERS
            and lower not in connection_named
            and lower not in {"host", "content-length", "accept-encoding"}
        ):
            result[name] = value
    result["Accept-Encoding"] = "identity"
    return result


class RelayRuntime:
    def __init__(
        self,
        *,
        classifier: Classifier,
        ledger: Ledger,
        upstream: str,
        timeout_seconds: float,
        control_endpoint: str,
        control_secret: str,
        ssl_context: ssl.SSLContext | None = None,
    ):
        parsed = urlsplit(upstream)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "chatgpt.com"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path.rstrip("/") != "/backend-api/codex"
        ):
            raise RelaySafetyError(
                "relay upstream must be https://chatgpt.com/backend-api/codex"
            )
        if not 1 <= timeout_seconds <= 600:
            raise RelaySafetyError("upstream timeout must be between 1 and 600 seconds")
        self.classifier = classifier
        self.ledger = ledger
        self.host = parsed.hostname
        self.port = parsed.port or 443
        self.base_path = parsed.path.rstrip("/")
        self.timeout_seconds = timeout_seconds
        if not re.fullmatch(r"/control/[A-Za-z0-9_-]{24,96}", control_endpoint):
            raise RelaySafetyError("control endpoint is invalid")
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", control_secret):
            raise RelaySafetyError("control secret is invalid")
        self.control_endpoint = control_endpoint
        self.control_secret = control_secret
        self.ssl_context = ssl_context or ssl.create_default_context()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cash-burst-eval-relay/1"
    sys_version = ""

    @property
    def runtime(self) -> RelayRuntime:
        return self.server.runtime  # type: ignore[attr-defined]

    def log_message(self, _format: str, *_args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path != "/health":
            self.send_error(404)
            return
        body = json.dumps(
            {
                "ready": True,
                "safe_for_outcomes": self.runtime.ledger.value["safe_for_outcomes"],
                "retains_sensitive_traffic": False,
            },
            separators=(",", ":"),
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path == self.runtime.control_endpoint:
            self._handle_boundary()
            return
        if self.path not in {"/responses", "/responses/compact"}:
            self.runtime.ledger.unsafe("unsafe_unexpected_path")
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 1 or length > MAX_BODY_BYTES:
            self.runtime.ledger.unsafe("unsafe_body_length")
            self.send_error(413)
            return
        body = self.rfile.read(length)
        if len(body) != length:
            self.runtime.ledger.unsafe("unsafe_truncated_body")
            self.send_error(400)
            return
        try:
            classified = self.runtime.classifier.classify(
                body, background_checkpoint=self.path == "/responses/compact"
            )
        except RelaySafetyError as error:
            self.runtime.ledger.unsafe(
                "unsafe_unclassifiable_request",
                reason=_relay_safety_reason(error),
            )
            self.send_error(422)
            return
        upstream: http.client.HTTPSConnection | None = None
        successful_foreground = False
        try:
            index = self.runtime.ledger.begin(
                classified, len(body), upstream_path=self.path
            )
            upstream = http.client.HTTPSConnection(
                self.runtime.host,
                self.runtime.port,
                timeout=self.runtime.timeout_seconds,
                context=self.runtime.ssl_context,
            )
            headers = forward_request_headers(self.headers)
            headers["Content-Length"] = str(len(classified.forwarded_body))
            upstream.request(
                "POST",
                self.runtime.base_path + self.path,
                body=classified.forwarded_body,
                headers=headers,
            )
            response = upstream.getresponse()
            self.send_response(response.status, response.reason)
            response_headers = response.getheaders()
            response_connection = {
                token.strip().lower()
                for name, value in response_headers
                if name.lower() == "connection"
                for token in value.split(",")
                if token.strip()
            }
            content_length = None
            for name, value in response_headers:
                lower = name.lower()
                if lower == "content-length":
                    content_length = value
                if (
                    lower not in HOP_HEADERS
                    and lower not in response_connection
                    and lower not in {"content-length", "content-encoding"}
                ):
                    self.send_header(name, value)
            if content_length is not None:
                self.send_header("Content-Length", content_length)
                chunked = False
            else:
                self.send_header("Transfer-Encoding", "chunked")
                chunked = True
            self.end_headers()
            diagnostic_body = bytearray()
            diagnostic_body_truncated = False
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                if not 200 <= response.status < 300:
                    remaining = (
                        MAX_ERROR_DIAGNOSTIC_BODY_BYTES - len(diagnostic_body)
                    )
                    if remaining > 0:
                        diagnostic_body.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        diagnostic_body_truncated = True
                if chunked:
                    self.wfile.write(f"{len(chunk):X}\r\n".encode())
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            self.runtime.ledger.finish(
                index,
                response.status,
                response_body=bytes(diagnostic_body),
                response_body_truncated=diagnostic_body_truncated,
            )
            # Completion is only published after every response byte (and the
            # terminating chunk, when applicable) reached the downstream
            # client.  Non-2xx, truncation, writer failures, and transport
            # errors all leave this false and therefore fail the session closed.
            successful_foreground = 200 <= response.status < 300
        except (OSError, http.client.HTTPException):
            self.runtime.ledger.unsafe("unsafe_upstream_transport_failure")
            if not self.wfile.closed:
                try:
                    self.send_error(502)
                except OSError:
                    pass
        finally:
            self.runtime.classifier.complete(
                classified, successful=successful_foreground
            )
            if upstream is not None:
                upstream.close()

    def _handle_boundary(self) -> None:
        if self.client_address[0] != "127.0.0.1":
            self.runtime.ledger.unsafe("unsafe_boundary_nonloopback")
            self.send_error(403)
            return
        supplied = self.headers.get("X-Cash-Burst-Boundary-Secret")
        if supplied is None or not secrets.compare_digest(supplied, self.runtime.control_secret):
            self.runtime.ledger.unsafe("unsafe_boundary_auth")
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 1 <= length <= 64:
            self.runtime.ledger.unsafe("unsafe_boundary_body")
            self.send_error(400)
            return
        try:
            value = json.loads(self.rfile.read(length))
            if set(value) != {"sequence"}:
                raise ValueError
            sequence = value["sequence"]
            self.runtime.classifier.signal_idle_boundary(sequence)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, RelaySafetyError):
            self.runtime.ledger.unsafe("unsafe_boundary_signal")
            self.send_error(422)
            return
        self.runtime.ledger.boundary(sequence)
        self.send_response(204)
        self.end_headers()


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], runtime: RelayRuntime):
        self.runtime = runtime
        super().__init__(address, Handler)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", required=True, type=int)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--idle-seconds", required=True, type=float)
    parser.add_argument("--policy", required=True)
    parser.add_argument(
        "--marker-phase-mode",
        choices=("single_flip", "per_boundary", "stable", "none"),
        default="single_flip",
    )
    parser.add_argument("--upstream-timeout-seconds", required=True, type=float)
    parser.add_argument("--control-endpoint", required=True)
    parser.add_argument("--control-secret-file", required=True, type=Path)
    args = parser.parse_args()
    if args.listen_host != "127.0.0.1" or not 1 <= args.listen_port <= 65535:
        raise SystemExit("relay must bind an explicit IPv4 loopback port")
    classifier = Classifier(
        idle_seconds=args.idle_seconds,
        policy=args.policy,
        marker_phase_mode=args.marker_phase_mode,
    )
    try:
        control_secret = args.control_secret_file.read_text().strip()
        args.control_secret_file.unlink()
    except OSError as error:
        raise SystemExit("control secret file is unavailable") from error
    ledger = Ledger(
        args.ledger,
        policy=args.policy,
        idle_seconds=args.idle_seconds,
        upstream_origin="https://chatgpt.com/backend-api/codex",
        marker_phase_mode=args.marker_phase_mode,
    )
    runtime = RelayRuntime(
        classifier=classifier,
        ledger=ledger,
        upstream=args.upstream,
        timeout_seconds=args.upstream_timeout_seconds,
        control_endpoint=args.control_endpoint,
        control_secret=control_secret,
    )
    server = RelayServer((args.listen_host, args.listen_port), runtime)

    def terminate(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    server.serve_forever(poll_interval=0.2)
    server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
