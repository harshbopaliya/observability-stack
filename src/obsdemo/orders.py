"""orders service: creates an order and charges it through the payments service."""

from __future__ import annotations

import logging
import os
import secrets
import time
from collections import OrderedDict

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from obsdemo import __version__
from obsdemo import context as ctx
from obsdemo.metrics import Metrics, ObservabilityMiddleware, build_metrics, metrics_response

log = logging.getLogger("obsdemo.orders")

MAX_STORED = 50_000


class OrderRequest(BaseModel):
    item: str = Field(min_length=1, max_length=64)
    amount_cents: int = Field(gt=0, le=10_000_000)


async def call_dependency(
    client: httpx.AsyncClient, metrics: Metrics, dependency: str, operation: str, method: str, url: str, **kw
) -> httpx.Response:
    """One instrumented outbound call: propagates trace headers, records outcome + latency."""
    start = time.perf_counter()
    outcome = "success"
    try:
        resp = await client.request(method, url, headers=ctx.outbound_headers(), **kw)
        if resp.status_code >= 500:
            outcome = "server_error"
        elif resp.status_code >= 400:
            outcome = "client_error"
        return resp
    except httpx.TimeoutException:
        outcome = "timeout"
        raise
    except httpx.TransportError:
        outcome = "connect_error"
        raise
    finally:
        elapsed = time.perf_counter() - start
        metrics.dep_requests.labels(dependency=dependency, operation=operation, outcome=outcome).inc()
        metrics.dep_duration.labels(dependency=dependency, operation=operation).observe(elapsed)
        if outcome != "success":
            log.warning(
                "dependency call failed",
                extra={"dependency": dependency, "operation": operation, "outcome": outcome,
                       "duration_ms": round(elapsed * 1000, 2)},
            )


def create_orders_app(
    *, payments_url: str | None = None, payments_client: httpx.AsyncClient | None = None,
    naive_metrics: bool = False, timeout_s: float | None = None,
) -> FastAPI:
    app = FastAPI(title="orders", version=__version__)
    metrics = build_metrics("orders", __version__)
    app.state.metrics = metrics
    base = payments_url or os.environ.get("PAYMENTS_URL", "http://payments:8000")
    timeout = timeout_s if timeout_s is not None else float(os.environ.get("PAYMENTS_TIMEOUT_S", "2.0"))
    client = payments_client or httpx.AsyncClient(base_url=base, timeout=timeout)
    app.state.payments_client = client
    store: OrderedDict[str, dict] = OrderedDict()

    @app.post("/orders", status_code=201)
    async def create_order(req: OrderRequest):
        order_id = "ord_" + secrets.token_hex(8)
        try:
            resp = await call_dependency(
                client, metrics, "payments", "charge", "POST", "/payments",
                json={"order_id": order_id, "amount_cents": req.amount_cents},
            )
        except httpx.TimeoutException:
            log.error("payment timed out", extra={"order_id": order_id})
            raise HTTPException(status_code=504, detail="payments timed out") from None
        except httpx.TransportError:
            log.error("payments unreachable", extra={"order_id": order_id})
            raise HTTPException(status_code=502, detail="payments unreachable") from None
        if resp.status_code != 201:
            log.error("payment failed", extra={"order_id": order_id, "payments_status": resp.status_code})
            raise HTTPException(status_code=502, detail="payment failed")
        order = {"order_id": order_id, "item": req.item, "amount_cents": req.amount_cents,
                 "payment_id": resp.json()["payment_id"], "status": "paid"}
        store[order_id] = order
        if len(store) > MAX_STORED:
            store.popitem(last=False)
        log.info("order created", extra={"order_id": order_id, "payment_id": order["payment_id"]})
        return order

    @app.get("/orders/{order_id}")
    async def get_order(order_id: str):
        o = store.get(order_id)
        if o is None:
            raise HTTPException(status_code=404, detail="no such order")
        return o

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    async def prom_metrics():
        return metrics_response(metrics)

    app.add_middleware(ObservabilityMiddleware, metrics=metrics, naive=naive_metrics)
    return app
