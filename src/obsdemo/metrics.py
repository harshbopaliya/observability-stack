"""RED metrics + dependency metrics, and the ASGI middleware that records them.

The middleware labels requests by **route template** (``/orders/{order_id}``), never by raw path.
``naive=True`` reproduces the common mistake of labelling by ``request.url.path``: every distinct
order id then becomes its own set of time series (see ``bench/cardinality.py``).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, disable_created_metrics, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

from obsdemo import context as ctx

# The *_created series double the series count of every counter/histogram and nothing here uses them.
disable_created_metrics()

# Buckets chosen around the SLO threshold (0.3 s is an exact bucket edge, so "fraction of requests
# under 300 ms" is read straight from le="0.3" with no interpolation error) and the 2 s client timeout.
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 2.0, 5.0)
SLO_LATENCY_THRESHOLD_S = 0.3

UNMATCHED_ROUTE = "unmatched"


@dataclass
class Metrics:
    service: str
    registry: CollectorRegistry
    requests: Counter
    duration: Histogram
    in_flight: Gauge
    exceptions: Counter
    dep_requests: Counter
    dep_duration: Histogram
    info: Gauge

    def exposition(self) -> bytes:
        return generate_latest(self.registry)


def build_metrics(service: str, version: str = "0.1.0", registry: CollectorRegistry | None = None) -> Metrics:
    reg = registry or CollectorRegistry()
    m = Metrics(
        service=service,
        registry=reg,
        requests=Counter(
            "http_requests_total", "HTTP requests handled, by route template and status code.",
            ["method", "route", "status"], registry=reg,
        ),
        duration=Histogram(
            "http_request_duration_seconds", "HTTP request latency, by route template.",
            ["method", "route"], buckets=LATENCY_BUCKETS, registry=reg,
        ),
        in_flight=Gauge("http_requests_in_flight", "Requests currently being served.", registry=reg),
        exceptions=Counter(
            "http_request_exceptions_total", "Unhandled exceptions, by route template and exception type.",
            ["route", "exception"], registry=reg,
        ),
        dep_requests=Counter(
            "dependency_requests_total", "Outbound calls to other services, by outcome.",
            ["dependency", "operation", "outcome"], registry=reg,
        ),
        dep_duration=Histogram(
            "dependency_request_duration_seconds", "Outbound call latency as seen by the caller.",
            ["dependency", "operation"], buckets=LATENCY_BUCKETS, registry=reg,
        ),
        info=Gauge("app_info", "Static build info.", ["service", "version"], registry=reg),
    )
    m.info.labels(service=service, version=version).set(1)
    return m


def route_label(scope, naive: bool) -> str:
    if naive:
        return scope.get("path", "")  # the bug: raw path, unbounded
    route = scope.get("route")
    path_format = getattr(route, "path_format", None) or getattr(route, "path", None)
    return path_format or UNMATCHED_ROUTE


class ObservabilityMiddleware:
    """Pure ASGI middleware: correlation ids in, RED metrics + one JSON access-log line out.

    Pure ASGI (not BaseHTTPMiddleware) so that ``scope["route"]``, which FastAPI's router writes into
    the shared scope dict, is visible after the downstream app returns.
    """

    def __init__(self, app, metrics: Metrics, naive: bool = False, skip_paths=("/metrics",)) -> None:
        self.app = app
        self.metrics = metrics
        self.naive = naive
        self.skip_paths = set(skip_paths)
        self.access_log = logging.getLogger(f"obsdemo.{metrics.service}.access")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") in self.skip_paths:
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])}
        tc = ctx.extract(headers)
        tokens = [
            ctx.request_id_var.set(tc.request_id),
            ctx.trace_id_var.set(tc.trace_id),
            ctx.span_id_var.set(tc.span_id),
            ctx.parent_span_id_var.set(tc.parent_span_id),
        ]
        status = 500
        method = scope.get("method", "GET")

        async def send_wrapper(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                extra = [
                    (b"x-request-id", tc.request_id.encode()),
                    (b"x-trace-id", tc.trace_id.encode()),
                ]
                message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        start = time.perf_counter()
        self.metrics.in_flight.inc()
        exc_name = None
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            exc_name = type(exc).__name__
            status = 500
            raise
        finally:
            elapsed = time.perf_counter() - start
            self.metrics.in_flight.dec()
            route = route_label(scope, self.naive)
            self.metrics.requests.labels(method=method, route=route, status=str(status)).inc()
            self.metrics.duration.labels(method=method, route=route).observe(elapsed)
            if exc_name:
                self.metrics.exceptions.labels(route=route, exception=exc_name).inc()
            level = logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO
            self.access_log.log(
                level, "request",
                extra={
                    "method": method, "route": route, "path": scope.get("path"), "status": status,
                    "duration_ms": round(elapsed * 1000, 2), **({"exception": exc_name} if exc_name else {}),
                },
            )
            for var, tok in zip(
                (ctx.request_id_var, ctx.trace_id_var, ctx.span_id_var, ctx.parent_span_id_var), tokens, strict=True
            ):
                var.reset(tok)


def metrics_response(metrics: Metrics):
    from fastapi import Response

    return Response(metrics.exposition(), media_type=CONTENT_TYPE_LATEST)


def series_count(registry: CollectorRegistry, metric_prefix: str | None = None) -> int:
    """Number of exposed time series (samples), optionally restricted to a metric-name prefix."""
    n = 0
    for family in registry.collect():
        for sample in family.samples:
            if metric_prefix is None or sample.name.startswith(metric_prefix):
                n += 1
    return n
