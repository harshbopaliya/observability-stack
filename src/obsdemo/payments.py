"""payments service: charges an order. Has a fault switch for latency and error injection."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import secrets
from collections import OrderedDict

from fastapi import FastAPI, HTTPException
from prometheus_client import Counter, Gauge
from pydantic import BaseModel, Field

from obsdemo import __version__
from obsdemo.metrics import ObservabilityMiddleware, build_metrics, metrics_response

log = logging.getLogger("obsdemo.payments")

MAX_STORED = 50_000


class ChargeRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    amount_cents: int = Field(gt=0, le=10_000_000)


class Fault(BaseModel):
    error_rate: float = Field(0.0, ge=0.0, le=1.0)
    latency_ms: int = Field(0, ge=0, le=30_000)


def create_payments_app(*, naive_metrics: bool = False, seed: int | None = None) -> FastAPI:
    app = FastAPI(title="payments", version=__version__)
    metrics = build_metrics("payments", __version__)
    app.state.metrics = metrics
    app.state.fault = Fault(
        error_rate=float(os.environ.get("PAYMENTS_FAULT_ERROR_RATE", "0")),
        latency_ms=int(os.environ.get("PAYMENTS_FAULT_LATENCY_MS", "0")),
    )
    rng = random.Random(seed)
    store: OrderedDict[str, dict] = OrderedDict()

    # Exported so the dashboard can show *that* a fault is active. In a real incident you would not
    # have this; the point of the demo is that the alerts and queries find it without looking here.
    fault_error = Gauge("payments_fault_error_rate", "Injected error rate (demo fault switch).", registry=metrics.registry)
    fault_latency = Gauge("payments_fault_latency_seconds", "Injected latency (demo fault switch).", registry=metrics.registry)
    charges = Counter("payments_charges_total", "Charge attempts by result.", ["result"], registry=metrics.registry)

    def publish_fault() -> None:
        fault_error.set(app.state.fault.error_rate)
        fault_latency.set(app.state.fault.latency_ms / 1000)

    publish_fault()

    @app.post("/payments", status_code=201)
    async def charge(req: ChargeRequest):
        fault: Fault = app.state.fault
        if fault.latency_ms:
            await asyncio.sleep(fault.latency_ms / 1000)
        if fault.error_rate and rng.random() < fault.error_rate:
            charges.labels(result="error").inc()
            log.error("charge failed: processor unavailable", extra={"order_id": req.order_id, "fault": "injected"})
            raise HTTPException(status_code=503, detail="payment processor unavailable")
        payment_id = "pay_" + secrets.token_hex(8)
        store[payment_id] = {"payment_id": payment_id, "order_id": req.order_id, "amount_cents": req.amount_cents,
                             "status": "succeeded"}
        if len(store) > MAX_STORED:
            store.popitem(last=False)
        charges.labels(result="succeeded").inc()
        log.info("charge succeeded", extra={"order_id": req.order_id, "payment_id": payment_id})
        return store[payment_id]

    @app.get("/payments/{payment_id}")
    async def get_payment(payment_id: str):
        p = store.get(payment_id)
        if p is None:
            raise HTTPException(status_code=404, detail="no such payment")
        return p

    @app.get("/admin/fault")
    async def get_fault():
        return app.state.fault

    @app.put("/admin/fault")
    async def set_fault(f: Fault):
        app.state.fault = f
        publish_fault()
        log.warning("fault switch changed", extra={"error_rate": f.error_rate, "latency_ms": f.latency_ms})
        return f

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    async def prom_metrics():
        return metrics_response(metrics)

    app.add_middleware(ObservabilityMiddleware, metrics=metrics, naive=naive_metrics)
    return app
