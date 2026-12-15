"""Request-scoped correlation ids, carried in contextvars and propagated over HTTP.

Wire format: W3C ``traceparent`` (``00-<32 hex trace id>-<16 hex span id>-<2 hex flags>``) for the
trace, plus ``X-Request-ID`` for the caller-visible request id. No tracing backend is involved; the
trace id exists so one user request can be followed through both services' logs in Loki.
"""

from __future__ import annotations

import re
import secrets
from contextvars import ContextVar
from dataclasses import dataclass

REQUEST_ID_HEADER = "x-request-id"
TRACEPARENT_HEADER = "traceparent"

_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)
span_id_var: ContextVar[str | None] = ContextVar("span_id", default=None)
parent_span_id_var: ContextVar[str | None] = ContextVar("parent_span_id", default=None)


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    request_id: str


def parse_traceparent(value: str | None) -> tuple[str, str] | None:
    """Return (trace_id, parent_span_id) or None if absent/invalid (all-zero ids are invalid per spec)."""
    if not value:
        return None
    m = _TRACEPARENT_RE.match(value.strip().lower())
    if not m:
        return None
    trace_id, span_id, _flags = m.groups()
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return trace_id, span_id


def extract(headers) -> TraceContext:
    """Build this hop's context from inbound headers: continue the caller's trace or start one."""
    parsed = parse_traceparent(headers.get(TRACEPARENT_HEADER))
    trace_id, parent = parsed if parsed else (new_trace_id(), None)
    rid = headers.get(REQUEST_ID_HEADER)
    if not rid or not _REQUEST_ID_RE.match(rid):
        # Untrusted input goes into logs: only accept a safe, bounded charset.
        rid = trace_id[:16]
    return TraceContext(trace_id=trace_id, span_id=new_span_id(), parent_span_id=parent, request_id=rid)


def outbound_headers() -> dict[str, str]:
    """Headers for a downstream call made inside the current request.

    Same trace id; the parent-id is this hop's span id, so the callee logs ``parent_span_id`` equal to
    the caller's ``span_id`` and the two log lines can be stitched together.
    """
    trace_id = trace_id_var.get()
    span_id = span_id_var.get()
    if trace_id is None or span_id is None:
        return {}
    headers = {TRACEPARENT_HEADER: f"00-{trace_id}-{span_id}-01"}
    rid = request_id_var.get()
    if rid:
        headers[REQUEST_ID_HEADER] = rid
    return headers
