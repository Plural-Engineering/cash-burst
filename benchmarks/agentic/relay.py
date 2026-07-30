#!/usr/bin/env python3
"""No-log loopback relay for the preregistered forced cache-burst condition.

The relay sits *after* Cash Burst.  Cash Burst therefore observes the original
Codex ``prompt_cache_key`` and keeps its local session identity, while this
process changes that one upstream JSON string only on the first ordinary
resume after a registered idle boundary.  Request/response bodies and headers
are never written to disk.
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
    foreground_count: int = 1


@dataclass(frozen=True)
class Classification:
    classification: str
    rewritten: bool
    forwarded_body: bytes
    session_tag: str
    elapsed_since_foreground: float | None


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


def replace_prompt_cache_key(body: bytes, replacement: str) -> bytes:
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RelaySafetyError("request JSON must be UTF-8") from error
    start, end, _ = _top_level_string_span(text, "prompt_cache_key")
    encoded = json.dumps(replacement, ensure_ascii=True, separators=(",", ":"))
    rewritten = (text[:start] + encoded + text[end:]).encode()
    before = json.loads(body)
    after = json.loads(rewritten)
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise RelaySafetyError("request root must remain an object")
    expected = dict(before)
    expected["prompt_cache_key"] = replacement
    if after != expected:
        raise RelaySafetyError("rewrite changed more than prompt_cache_key")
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

    def __init__(self, *, idle_seconds: float, policy: str):
        if idle_seconds <= 0:
            raise RelaySafetyError("idle boundary must be positive")
        if policy not in {"none", "keep_warm", "always", "adaptive"}:
            raise RelaySafetyError("unknown Cash Burst policy")
        self.idle_seconds = idle_seconds
        self.policy = policy
        self._salt = secrets.token_bytes(32)
        self._states: dict[bytes, SessionState] = {}
        self._lock = threading.Lock()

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
        with self._lock:
            state = self._states.get(private_key)
            elapsed = (
                None if state is None else max(0.0, clock - state.last_foreground_at)
            )
            if background_checkpoint or _is_checkpoint(value):
                return Classification(
                    "background_checkpoint", False, body, session_tag, elapsed
                )
            if (
                state is not None
                and self.policy == "keep_warm"
                and digest == state.last_foreground_digest
            ):
                return Classification(
                    "background_keep_warm", False, body, session_tag, elapsed
                )
            if state is None:
                self._states[private_key] = SessionState(digest, clock)
                return Classification(
                    "foreground_initial", False, body, session_tag, None
                )

            after_idle = elapsed is not None and elapsed >= self.idle_seconds
            replacement = secrets.token_hex(24) if after_idle else None
            forwarded = (
                replace_prompt_cache_key(body, replacement)
                if replacement is not None
                else body
            )
            state.last_foreground_digest = digest
            state.last_foreground_at = clock
            state.foreground_count += 1
            return Classification(
                (
                    "foreground_resume_after_idle"
                    if after_idle
                    else "foreground_resume_before_idle"
                ),
                after_idle,
                forwarded,
                session_tag,
                elapsed,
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
            "schema_version": 1,
            "safe_for_outcomes": True,
            "relay_position": "cash_burst_upstream",
            "rewrite_field": "prompt_cache_key",
            "cash_burst_session_identity_preserved": True,
            "retained_request_bodies": False,
            "retained_response_bodies": False,
            "retained_headers": False,
            "policy": policy,
            "idle_seconds": idle_seconds,
            "upstream_origin": upstream_origin,
            "events": [],
        }
        self._flush()

    def begin(self, result: Classification, body_size: int) -> int:
        event = {
            "sequence": 0,
            "at_seconds": round(time.monotonic() - self.started, 6),
            "classification": result.classification,
            "rewritten": result.rewritten,
            "session_tag": result.session_tag,
            "elapsed_since_foreground_seconds": (
                None
                if result.elapsed_since_foreground is None
                else round(result.elapsed_since_foreground, 6)
            ),
            "request_bytes": body_size,
            "upstream_status": None,
            "complete": False,
        }
        with self._lock:
            event["sequence"] = len(self.value["events"]) + 1
            self.value["events"].append(event)
            self._flush()
            return len(self.value["events"]) - 1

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
                    "session_tag": None,
                    "elapsed_since_foreground_seconds": None,
                    "request_bytes": None,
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
        self.classifier = classifier
        self.ledger = ledger
        self.host = parsed.hostname
        self.port = parsed.port or 443
        self.base_path = parsed.path.rstrip("/")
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
        index = self.runtime.ledger.begin(classified, len(body))
        upstream = http.client.HTTPSConnection(
            self.runtime.host,
            self.runtime.port,
            timeout=60,
            context=self.runtime.ssl_context,
        )
        try:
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
        except (OSError, http.client.HTTPException):
            self.runtime.ledger.unsafe("unsafe_upstream_transport_failure")
            if not self.wfile.closed:
                try:
                    self.send_error(502)
                except OSError:
                    pass
        finally:
            upstream.close()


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
    args = parser.parse_args()
    if args.listen_host != "127.0.0.1" or not 1 <= args.listen_port <= 65535:
        raise SystemExit("relay must bind an explicit IPv4 loopback port")
    classifier = Classifier(idle_seconds=args.idle_seconds, policy=args.policy)
    ledger = Ledger(
        args.ledger,
        policy=args.policy,
        idle_seconds=args.idle_seconds,
        upstream_origin="https://chatgpt.com",
    )
    runtime = RelayRuntime(classifier=classifier, ledger=ledger, upstream=args.upstream)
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
