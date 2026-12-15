"""Metrics, propagation and log format of the two services, wired together in-process."""

from __future__ import annotations

import re

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from obsdemo.context import parse_traceparent
from obsdemo.logs import REQUIRED_FIELDS
from obsdemo.metrics import LATENCY_BUCKETS, SLO_LATENCY_THRESHOLD_S, series_count
from obsdemo.orders import create_orders_app
from obsdemo.payments import create_payments_app


def samples(text: str) -> list[tuple[str, dict, float]]:
    return [(s.name, s.labels, s.value) for fam in text_string_to_metric_families(text) for s in fam.samples]


def value(text: str, name: str, **labels) -> float:
    return sum(v for n, lab, v in samples(text) if n == name and all(lab.get(k) == x for k, x in labels.items()))


# --------------------------------------------------------------------------- metrics


def test_red_metrics_use_route_templates(stack):
    orders, _, _ = stack
    with TestClient(orders) as c:
        oid = c.post("/orders", json={"item": "a", "amount_cents": 100}).json()["order_id"]
        assert c.get(f"/orders/{oid}").status_code == 200
        assert c.get("/orders/ord_nope").status_code == 404
        text = c.get("/metrics").text
    assert value(text, "http_requests_total", method="POST", route="/orders", status="201") == 1
    assert value(text, "http_requests_total", method="GET", route="/orders/{order_id}", status="200") == 1
    assert value(text, "http_requests_total", method="GET", route="/orders/{order_id}", status="404") == 1
    # no raw ids anywhere in label values
    assert oid not in text and "ord_nope" not in text
    # the scrape itself is not counted (it would dominate request rate at a 5 s scrape interval)
    assert 'route="/metrics"' not in text


def test_histogram_has_slo_threshold_bucket(stack):
    orders, _, _ = stack
    assert SLO_LATENCY_THRESHOLD_S in LATENCY_BUCKETS
    with TestClient(orders) as c:
        c.get("/healthz")
        text = c.get("/metrics").text
    les = {lab["le"] for n, lab, _ in samples(text) if n == "http_request_duration_seconds_bucket"}
    assert "0.3" in les and "+Inf" in les


def test_label_cardinality_bounded_but_naive_explodes():
    """500 distinct order ids + 100 scanner paths: fixed stays constant, naive grows per path."""

    def drive(naive: bool) -> int:
        app = create_orders_app(payments_url="http://unused", naive_metrics=naive)
        with TestClient(app) as c:
            for i in range(500):
                c.get(f"/orders/ord_{i:06d}")
            for i in range(100):
                c.get(f"/wp-admin/{i}.php")
        return series_count(app.state.metrics.registry, "http_request")

    fixed, naive = drive(False), drive(True)
    # fixed: one route template + "unmatched", each with one status (404) -> a handful of series
    assert fixed < 40
    # naive: every distinct path gets its own counter + 15 histogram series (12 buckets + Inf + sum + count)
    assert naive > 600 * 15
    assert naive / fixed > 100


def test_unmatched_routes_collapse_to_one_label(stack):
    orders, _, _ = stack
    with TestClient(orders) as c:
        for p in ("/a", "/b/c", "/.env", "/orders/x/y"):
            assert c.get(p).status_code == 404
        text = c.get("/metrics").text
    assert value(text, "http_requests_total", route="unmatched", status="404") == 4
    assert ".env" not in text


def test_dependency_metrics_and_fault_switch(stack):
    orders, payments, _ = stack
    with TestClient(orders) as oc, TestClient(payments) as pc:
        for _ in range(10):
            assert oc.post("/orders", json={"item": "a", "amount_cents": 1}).status_code == 201
        assert pc.put("/admin/fault", json={"error_rate": 1.0, "latency_ms": 0}).status_code == 200
        for _ in range(5):
            assert oc.post("/orders", json={"item": "a", "amount_cents": 1}).status_code == 502
        otext, ptext = oc.get("/metrics").text, pc.get("/metrics").text
    assert value(otext, "dependency_requests_total", dependency="payments", outcome="success") == 10
    assert value(otext, "dependency_requests_total", dependency="payments", outcome="server_error") == 5
    assert value(otext, "dependency_request_duration_seconds_count", dependency="payments") == 15
    assert value(otext, "http_requests_total", route="/orders", status="502") == 5
    assert value(ptext, "http_requests_total", route="/payments", status="503") == 5
    assert value(ptext, "payments_fault_error_rate") == 1.0


def test_latency_fault_shows_up_in_histogram():
    payments = create_payments_app(seed=1)
    with TestClient(payments) as pc:
        pc.put("/admin/fault", json={"error_rate": 0, "latency_ms": 350})
        for _ in range(3):
            pc.post("/payments", json={"order_id": "o", "amount_cents": 1})
        text = pc.get("/metrics").text
    under = value(text, "http_request_duration_seconds_bucket", route="/payments", le="0.3")
    total = value(text, "http_request_duration_seconds_count", route="/payments")
    assert total == 3 and under == 0


@pytest.mark.parametrize(
    ("exc", "status", "outcome"),
    [(httpx.ReadTimeout, 504, "timeout"), (httpx.ConnectError, 502, "connect_error")],
)
def test_dependency_transport_failures_are_mapped_and_counted(exc, status, outcome):
    # ASGITransport ignores timeouts, so simulate the transport failure directly.
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc("simulated", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://p")
    orders = create_orders_app(payments_client=client)
    with TestClient(orders) as c:
        assert c.post("/orders", json={"item": "a", "amount_cents": 1}).status_code == status
        text = c.get("/metrics").text
    assert value(text, "dependency_requests_total", outcome=outcome) == 1
    assert value(text, "http_requests_total", route="/orders", status=str(status)) == 1


def test_unhandled_exception_counted_as_500():
    app = create_payments_app()

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom")

    with TestClient(app, raise_server_exceptions=False) as c:
        assert c.get("/boom").status_code == 500
        text = c.get("/metrics").text
    assert value(text, "http_requests_total", route="/boom", status="500") == 1
    assert value(text, "http_request_exceptions_total", route="/boom", exception="RuntimeError") == 1


# --------------------------------------------------------------------------- propagation + logs


def test_trace_and_request_id_propagate_across_the_hop(stack):
    orders, _, cap = stack
    with TestClient(orders) as c:
        r = c.post("/orders", json={"item": "a", "amount_cents": 5}, headers={"x-request-id": "req-abc"})
    assert r.status_code == 201
    trace = r.headers["x-trace-id"]
    assert r.headers["x-request-id"] == "req-abc"
    recs = [x for x in cap.records() if x["trace_id"] == trace]
    by_service = {x["service"] for x in recs}
    assert by_service == {"orders", "payments"}
    assert all(x["request_id"] == "req-abc" for x in recs)
    # payments' parent span is orders' span: the hop can be stitched together from logs alone
    orders_span = next(x["span_id"] for x in recs if x["service"] == "orders")
    payments_access = next(x for x in recs if x["service"] == "payments" and x["msg"] == "request")
    assert payments_access["parent_span_id"] == orders_span
    assert payments_access["route"] == "/payments"


def test_incoming_traceparent_is_continued_and_bad_one_replaced(stack):
    orders, _, _ = stack
    tid = "4bf92f3577b34da6a3ce929d0e0e4736"
    with TestClient(orders) as c:
        r1 = c.get("/healthz", headers={"traceparent": f"00-{tid}-00f067aa0ba902b7-01"})
        r2 = c.get("/healthz", headers={"traceparent": "00-zzzz-bad-01"})
        r3 = c.get("/healthz", headers={"x-request-id": "bad id with spaces\n{json}"})
    assert r1.headers["x-trace-id"] == tid
    assert re.fullmatch(r"[0-9a-f]{32}", r2.headers["x-trace-id"]) and r2.headers["x-trace-id"] != tid
    # unsafe request ids are not echoed into logs/headers
    assert r3.headers["x-request-id"] == r3.headers["x-trace-id"][:16]


def test_parse_traceparent_rejects_all_zero_ids():
    assert parse_traceparent("00-" + "0" * 32 + "-00f067aa0ba902b7-01") is None
    assert parse_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-" + "0" * 16 + "-01") is None
    assert parse_traceparent(None) is None


def test_log_lines_are_json_with_required_fields(stack):
    orders, payments, cap = stack
    with TestClient(orders) as oc, TestClient(payments) as pc:
        oc.post("/orders", json={"item": "a", "amount_cents": 5})
        pc.put("/admin/fault", json={"error_rate": 1.0, "latency_ms": 0})
        oc.post("/orders", json={"item": "a", "amount_cents": 5})
    recs = cap.records()
    assert len(recs) >= 6
    for rec in recs:
        for f in REQUIRED_FIELDS:
            assert f in rec, (f, rec)
    access = [r for r in recs if r["msg"] == "request"]
    assert {"method", "route", "status", "duration_ms"} <= set(access[0])
    failed = [r for r in access if r["service"] == "orders" and r["status"] == 502]
    assert failed and failed[0]["level"] == "error"
    # the failing payments call and the orders 502 share a trace id
    pay_err = [r for r in recs if r["service"] == "payments" and r["level"] == "error"]
    assert {r["trace_id"] for r in pay_err} & {r["trace_id"] for r in failed}


@pytest.mark.parametrize("bad", [{"item": "", "amount_cents": 1}, {"item": "a", "amount_cents": 0}])
def test_validation_errors_are_4xx_not_5xx(stack, bad):
    orders, _, _ = stack
    with TestClient(orders) as c:
        assert c.post("/orders", json=bad).status_code == 422
        text = c.get("/metrics").text
    assert value(text, "http_requests_total", route="/orders", status="422") == 1
