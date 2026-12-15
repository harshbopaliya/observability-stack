"""Structured JSON logging: one JSON object per line, with the correlation ids injected automatically."""

from __future__ import annotations

import json
import logging
import sys
import time
from typing import Any

from obsdemo.context import parent_span_id_var, request_id_var, span_id_var, trace_id_var

# Attributes every LogRecord has; anything else passed via ``extra=`` is emitted as a field.
_STD_ATTRS = set(vars(logging.LogRecord("x", logging.INFO, "x", 0, "x", None, None))) | {"message", "asctime"}

REQUIRED_FIELDS = ("ts", "level", "service", "logger", "msg", "request_id", "trace_id", "span_id")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "service": self.service,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
            "trace_id": trace_id_var.get(),
            "span_id": span_id_var.get(),
        }
        parent = parent_span_id_var.get()
        if parent:
            out["parent_span_id"] = parent
        for key, value in record.__dict__.items():
            if key not in _STD_ATTRS and not key.startswith("_") and key not in out:
                out[key] = value
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str, separators=(",", ":"))


def configure_logging(service: str, level: int = logging.INFO, stream=None) -> logging.Handler:
    """Route the root logger (and uvicorn's) through one JSON handler. Returns the handler."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    # Our middleware writes the access log (with route template + ids); uvicorn's would be a duplicate.
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return handler
