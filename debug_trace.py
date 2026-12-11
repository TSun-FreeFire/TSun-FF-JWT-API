"""Verbose debug tracing for the TSun FF JWT API (debug branch only).

Every step of every call is traced to the server log as one structured,
greppable line:

    [DEBUG-TRACE] trace_id=ab12cd34 step=3 +142ms event=upstream.response {...}

and, when a caller asks for it (?debug=1 or X-Debug-Trace: 1), the same
events are attached to the JSON response under "_debug".

Secrets are never traced. Passwords, API keys, access tokens, JWTs,
Authorization headers and similar values are replaced with their length
and a short SHA-256 fingerprint, so two mentions of the same secret can
still be correlated without the secret itself ever appearing in a log
or a response.

Tracing is on by default on this branch. Set DEBUG_TRACE=0 (or false/no)
to switch it off.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger("tsun.debug")
logger.setLevel(logging.INFO)

_MAX_EVENTS = 500
_MAX_STRING = 1000

# Key names (normalised: lower-case, alphanumerics only) whose values are
# always replaced by a fingerprint. Substring match, so "accessToken",
# "guest_password" and "X-API-Key" are all covered.
_SECRET_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "adminkey",
    "authorization",
    "bearerauth",
    "cookie",
    "databaseurl",
    "mainkey",
    "mainiv",
    "aesak",
    "ivi",
    "openid",
)

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_QUERY_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|access_token|token|apikey|api_key|admin_key|secret)=([^&\s\"']+)"
)

_state = threading.local()


def enabled() -> bool:
    """Debug tracing is on unless DEBUG_TRACE explicitly disables it."""
    return os.environ.get("DEBUG_TRACE", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def fingerprint(value: Any) -> dict[str, Any]:
    """Length + short hash of a secret, never the secret itself."""
    if value is None:
        return {"redacted": True, "present": False}
    text = value if isinstance(value, str) else repr(value)
    if not text:
        return {"redacted": True, "present": False, "len": 0}
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    return {"redacted": True, "present": True, "len": len(text), "sha256": digest[:12]}


def _normalised_key(key: Any) -> str:
    if not isinstance(key, str):
        return ""
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _is_secret_key(key: Any) -> bool:
    normalised = _normalised_key(key)
    if not normalised:
        return False
    if normalised == "key" or normalised.endswith("key"):
        # Covers key / new_key / target_key / api_key. Cache keys are
        # already hashes and are passed pre-fingerprinted by the caller.
        return True
    return any(part in normalised for part in _SECRET_KEY_PARTS)


def scrub_text(text: str) -> str:
    """Remove secret-looking substrings from free text (e.g. error messages)."""
    text = _JWT_RE.sub(lambda m: f"<jwt {fingerprint(m.group(0))}>", text)
    text = _BEARER_RE.sub("Bearer <redacted>", text)
    text = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    if len(text) > _MAX_STRING:
        text = text[:_MAX_STRING] + f"...<truncated, total len={len(text)}>"
    return text


def redact(value: Any, key_hint: Any = None) -> Any:
    """Recursively make a value safe to log or return in _debug output."""
    if isinstance(value, dict) and value.get("redacted") is True:
        # Already a fingerprint (e.g. from summarize_body): keep as-is
        # instead of fingerprinting the fingerprint.
        return value
    if isinstance(value, str) and _normalised_key(key_hint).endswith("url"):
        # URLs are context, not secrets (token_grant_url etc.); only
        # secret query parameters inside them are masked.
        return summarize_url(value)
    if _is_secret_key(key_hint):
        return fingerprint(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return summarize_bytes(value)
    if isinstance(value, str):
        if _JWT_RE.fullmatch(value.strip()):
            return fingerprint(value)
        return scrub_text(value)
    if isinstance(value, dict):
        return {str(k): redact(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    # Headers-like objects (httpx.Headers, Flask headers) expose items().
    items = getattr(value, "items", None)
    if callable(items):
        try:
            return {str(k): redact(v, k) for k, v in items()}
        except Exception:
            pass
    return scrub_text(repr(value))


def summarize_bytes(data: bytes) -> dict[str, Any]:
    """Byte length + fingerprint. Never a raw dump: protobuf login
    responses contain the JWT in plain text."""
    return {
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest()[:12] if data else None,
    }


def summarize_url(url: Any) -> str:
    """URL with secret query parameters redacted."""
    text = str(url)
    try:
        parts = urlsplit(text)
    except ValueError:
        return scrub_text(text)
    if not parts.query:
        return scrub_text(text)
    safe_pairs = []
    for name, val in parse_qsl(parts.query, keep_blank_values=True):
        if _is_secret_key(name):
            safe_pairs.append((name, "<redacted>"))
        else:
            safe_pairs.append((name, val))
    return urlunsplit(parts._replace(query=urlencode(safe_pairs)))


def summarize_body(content: bytes | None, content_type: str | None = None) -> Any:
    """Summarise an HTTP body: parsed+redacted JSON, else size+fingerprint."""
    if not content:
        return {"bytes": 0}
    looks_json = bool(content_type and "json" in content_type.lower()) or content[:1] in (
        b"{",
        b"[",
    )
    if looks_json:
        try:
            parsed = json.loads(content.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError):
            parsed = None
        if parsed is not None:
            return {"bytes": len(content), "json": redact(parsed)}
    summary = summarize_bytes(content)
    if content_type:
        summary["content_type"] = content_type
    return summary


def exception_fields(exc: BaseException) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "exc_type": type(exc).__name__,
        "exc_message": scrub_text(str(exc)),
    }
    response = getattr(exc, "response", None)
    if response is not None:
        fields["upstream_status"] = getattr(response, "status_code", None)
        fields["upstream_headers"] = redact(getattr(response, "headers", {}))
        fields["upstream_body"] = summarize_body(
            getattr(response, "content", None),
            response.headers.get("content-type")
            if getattr(response, "headers", None)
            else None,
        )
    request_obj = getattr(exc, "request", None)
    if request_obj is not None:
        fields["upstream_method"] = getattr(request_obj, "method", None)
        fields["upstream_url"] = summarize_url(getattr(request_obj, "url", ""))
    return fields


# === Per-request trace context (thread-local: the async upstream calls
# run via asyncio.run in the request thread, so they share this state) ===


def start(trace_id: str | None = None, collect: bool = False) -> str:
    _state.trace_id = trace_id or uuid.uuid4().hex[:8]
    _state.started = time.monotonic()
    _state.step = 0
    _state.events = []
    _state.collect = collect
    return _state.trace_id


def ensure_started() -> str:
    if not getattr(_state, "trace_id", None):
        return start(trace_id="startup")
    return _state.trace_id


def current_trace_id() -> str | None:
    return getattr(_state, "trace_id", None)


def collecting() -> bool:
    return bool(getattr(_state, "collect", False))


def events() -> list[dict[str, Any]]:
    return list(getattr(_state, "events", []))


def clear() -> None:
    for attr in ("trace_id", "started", "step", "events", "collect"):
        if hasattr(_state, attr):
            delattr(_state, attr)


def trace(event: str, **fields: Any) -> None:
    """Record one step: log it, and keep it for _debug output."""
    if not enabled():
        return
    ensure_started()
    _state.step += 1
    elapsed_ms = int((time.monotonic() - _state.started) * 1000)
    safe_fields = redact(fields)
    record = {
        "step": _state.step,
        "elapsed_ms": elapsed_ms,
        "event": event,
        **safe_fields,
    }
    if len(_state.events) < _MAX_EVENTS:
        _state.events.append(record)
    try:
        rendered = json.dumps(safe_fields, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        rendered = repr(safe_fields)
    logger.info(
        "[DEBUG-TRACE] trace_id=%s step=%d +%dms event=%s %s",
        _state.trace_id,
        _state.step,
        elapsed_ms,
        event,
        rendered,
    )
