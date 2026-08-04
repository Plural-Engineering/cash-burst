#!/usr/bin/env python3
"""No-log loopback relay for the preregistered controlled cache-burst condition.

The relay sits *after* Cash Burst, so Cash Burst sees the original request and
keeps its local session identity.  Every upstream request receives a short,
inert marker at the start of ``instructions``.  The marker stays stable within
one cache epoch and changes after a registered idle boundary for cache-burst
policies.  Because the changed token is at the beginning of the provider-visible
prompt, later conversation tokens cannot reuse the previous prompt prefix.
Provider counters must confirm that outcome.  Request/response bodies and
headers are never written to disk.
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


def apply_control_marker(body: bytes, marker: str) -> bytes:
    """Prepend one fixed-size inert marker while preserving request semantics."""

    try:
        before = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RelaySafetyError("request body is not valid JSON") from error
    if not isinstance(before, dict):
        raise RelaySafetyError("request root must be a JSON object")
    if not re.fullmatch(r"[0-9a-f]{48}", marker):
        raise RelaySafetyError("control marker must be fixed-size lowercase hex")
    instructions = before.get("instructions")
    if instructions is None:
        instructions = ""
    if not isinstance(instructions, str):
        raise RelaySafetyError("instructions must be a string or null")
    if CONTROL_MARKER_PREFIX in instructions:
        raise RelaySafetyError("request already contains a cache-control marker")
    marked = CONTROL_MARKER_PREFIX + marker + CONTROL_MARKER_SUFFIX
    if instructions:
        marked += "\n\n" + instructions
    expected = dict(before)
    expected["instructions"] = marked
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
        completion_wait_seconds: float = 600,
    ):
        if idle_seconds <= 0:
            raise RelaySafetyError("idle boundary must be positive")
        if policy not in {"none", "keep_warm", "always", "adaptive"}:
            raise RelaySafetyError("unknown Cash Burst policy")
        if not 0 < completion_wait_seconds <= 600:
            raise RelaySafetyError("completion wait must be between 0 and 600 seconds")
        self.idle_seconds = idle_seconds
        self.policy = policy
        self.completion_wait_seconds = completion_wait_seconds
        self._salt = secrets.token_bytes(32)
        self._states: dict[bytes, SessionState] = {}
        self._lock = threading.Lock()
        self._completed = threading.Condition(self._lock)

    @staticmethod
    def _new_marker() -> str:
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
                if background_checkpoint:
                    raise RelaySafetyError(
                        "background checkpoint arrived before its foreground"
                    )
                marker = self._new_marker()
                self._states[private_key] = SessionState(
                    b"", clock, marker, pending_generation=1
                )
                return Classification(
                    "foreground_initial",
                    False,
                    apply_control_marker(body, marker),
                    session_tag,
                    None,
                    True,
                    private_key,
                    1,
                    digest,
                    marker,
                    native_compaction_items=native_compaction_items,
                )
            self._wait_for_prior_foreground(state)
            elapsed = max(0.0, clock - state.last_foreground_at)
            if background_checkpoint or _is_checkpoint(value):
                return Classification(
                    "background_checkpoint",
                    False,
                    apply_control_marker(body, state.marker),
                    session_tag,
                    elapsed,
                    True,
                    private_key,
                    None,
                    native_compaction_items=native_compaction_items,
                )
            if (
                self.policy == "keep_warm"
                and digest == state.last_foreground_digest
            ):
                return Classification(
                    "background_keep_warm",
                    False,
                    apply_control_marker(body, state.marker),
                    session_tag,
                    elapsed,
                    True,
                    private_key,
                    None,
                    native_compaction_items=native_compaction_items,
                )

            after_idle = state.pending_boundary_sequence is not None
            force_burst = after_idle and self.policy != "keep_warm"
            marker = self._new_marker() if force_burst else state.marker
            generation = state.foreground_count + 1
            state.pending_generation = generation
            if after_idle:
                boundary_sequence = state.pending_boundary_sequence
                state.last_boundary_sequence = boundary_sequence
                state.pending_boundary_sequence = None
            else:
                boundary_sequence = None
            return Classification(
                (
                    "foreground_resume_after_idle"
                    if after_idle
                    else "foreground_resume_before_idle"
                ),
                force_burst,
                apply_control_marker(body, marker),
                session_tag,
                elapsed,
                True,
                private_key,
                generation,
                digest,
                marker,
                boundary_sequence,
                native_compaction_items,
            )


class Ledger:
    """Crash-visible, non-sensitive classification/provenance only."""

    def __init__(
        self, path: Path, *, policy: str, idle_seconds: float, upstream_origin: str
    ):
        self.path = path
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self.value: dict[str, Any] = {
            "schema_version": 3,
            "safe_for_outcomes": True,
            "relay_position": "cash_burst_upstream",
            "rewrite_field": "instructions_control_marker",
            "control_marker_semantics": "inert_fixed_size_prefix",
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

    def unsafe(self, classification: str) -> None:
        with self._lock:
            self.value["safe_for_outcomes"] = False
            self.value["events"].append(
                {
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
            )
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
        except RelaySafetyError:
            self.runtime.ledger.unsafe("unsafe_unclassifiable_request")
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
    parser.add_argument("--upstream-timeout-seconds", required=True, type=float)
    parser.add_argument("--control-endpoint", required=True)
    parser.add_argument("--control-secret-file", required=True, type=Path)
    args = parser.parse_args()
    if args.listen_host != "127.0.0.1" or not 1 <= args.listen_port <= 65535:
        raise SystemExit("relay must bind an explicit IPv4 loopback port")
    classifier = Classifier(idle_seconds=args.idle_seconds, policy=args.policy)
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
