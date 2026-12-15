"""Fault injection -> alert detection time, in-process, on a virtual clock.

Docker was unavailable for the measured run, so this is the faithful substitute for the real stack:

* the REAL orders and payments apps (same code as the containers) serve every request, wired by an
  in-process ASGI transport; the real fault switch injects errors/latency;
* every 5 s of *virtual* time: send 10 requests (2 req/s), scrape both /metrics, store the samples;
* the rules in deploy/prometheus/rules are re-implemented here for exactly the expressions we use
  (ratio of counter increases over a window, `and` of two windows, `for:`), evaluated every 5 s.

What is NOT real: Prometheus itself (no extrapolation, no staleness handling), the network, and wall
time (an hour of clean history takes ~a minute to simulate). Latency faults are real sleeps, so the
histograms see real durations. Results are appended to bench/results.txt.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from prometheus_client.parser import text_string_to_metric_families

from obsdemo.logs import JsonFormatter
from obsdemo.orders import create_orders_app
from obsdemo.payments import Fault, create_payments_app

sys.stdout.reconfigure(encoding="utf-8")
OUT = Path(__file__).with_name("results.txt")

STEP = 5  # seconds between scrapes and between rule evaluations (as in prometheus.yml)
REQ_PER_STEP = 10  # 2 req/s
AVAIL_BUDGET, LAT_BUDGET = 0.005, 0.01
EXCLUDED_ROUTES = ("/healthz", "/admin/fault")

Key = tuple[str, str, frozenset]


@dataclass
class Sim:
    orders: object
    payments: object
    client: httpx.AsyncClient
    payments_down: bool = False
    t: int = 0
    samples: list[dict[Key, float]] = field(default_factory=list)  # one dict per scrape, per job
    up: list[dict[str, int]] = field(default_factory=list)
    responses: list[tuple[int, int, str, float]] = field(default_factory=list)  # (t, status, trace, secs)
    logbuf: io.StringIO = field(default_factory=io.StringIO)


def build() -> Sim:
    payments = create_payments_app(seed=7)
    inner = httpx.ASGITransport(app=payments)
    sim_ref: dict[str, Sim] = {}

    class SwitchableTransport(httpx.AsyncBaseTransport):
        """Forward to payments in-process, or fail like a dead container."""

        async def handle_async_request(self, request):
            if sim_ref["sim"].payments_down:
                raise httpx.ConnectError("connection refused", request=request)
            return await inner.handle_async_request(request)

    pclient = httpx.AsyncClient(transport=SwitchableTransport(), base_url="http://payments")
    orders = create_orders_app(payments_client=pclient)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=orders), base_url="http://orders")
    sim = Sim(orders, payments, client)
    sim_ref["sim"] = sim
    return sim


def capture_logs(sim: Sim) -> list[tuple[logging.Logger, logging.Handler]]:
    out = []
    for svc in ("orders", "payments"):
        lg = logging.getLogger(f"obsdemo.{svc}")
        h = logging.StreamHandler(sim.logbuf)
        h.setFormatter(JsonFormatter(svc))
        lg.addHandler(h)
        lg.setLevel(logging.INFO)
        lg.propagate = False
        out.append((lg, h))
    return out


async def scrape(app) -> dict[Key, float]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
        text = (await c.get("/metrics")).text
    return {(s.name, frozenset(s.labels.items())): s.value
            for fam in text_string_to_metric_families(text) for s in fam.samples}


async def step(sim: Sim) -> None:
    async def one():
        t0 = time.perf_counter()
        r = await sim.client.post("/orders", json={"item": "sku", "amount_cents": 1999})
        sim.responses.append((sim.t, r.status_code, r.headers.get("x-trace-id", ""), time.perf_counter() - t0))

    await asyncio.gather(*(one() for _ in range(REQ_PER_STEP)))
    snap = {("orders", *k): v for k, v in (await scrape(sim.orders)).items()}
    if sim.payments_down:
        up = {"orders": 1, "payments": 0}
    else:
        snap.update({("payments", *k): v for k, v in (await scrape(sim.payments)).items()})
        up = {"orders": 1, "payments": 1}
    sim.samples.append(snap)
    sim.up.append(up)
    sim.t += STEP


# ---------------------------------------------------------------- the rules, re-implemented

def _sum(snap, job, name, pred) -> float:
    total = 0.0
    for (j, n, labels), v in snap.items():
        if j == job and n == name:
            lab = dict(labels)
            if lab.get("route") not in EXCLUDED_ROUTES and pred(lab):
                total += v
    return total


def increase(sim: Sim, job: str, name: str, window_s: int, pred=lambda lab: True) -> float:
    i = len(sim.samples) - 1
    j = max(0, i - window_s // STEP)  # sample at T-window, or the oldest one if history is shorter
    return _sum(sim.samples[i], job, name, pred) - _sum(sim.samples[j], job, name, pred)


def err_ratio(sim, job, w) -> float:
    tot = increase(sim, job, "http_requests_total", w)
    return increase(sim, job, "http_requests_total", w, lambda lab: lab["status"].startswith("5")) / tot if tot else 0.0


def lat_ratio(sim, job, w) -> float:
    cnt = increase(sim, job, "http_request_duration_seconds_count", w)
    ok = increase(sim, job, "http_request_duration_seconds_bucket", w, lambda lab: lab.get("le") == "0.3")
    return 1 - ok / cnt if cnt else 0.0


def dep_err_ratio(sim, w=60) -> float:
    tot = increase(sim, "orders", "dependency_requests_total", w)
    bad = increase(sim, "orders", "dependency_requests_total", w, lambda lab: lab["outcome"] != "success")
    return bad / tot if tot else 0.0


def conditions(sim: Sim, job: str) -> dict[str, bool]:
    return {
        "NaiveHighErrorRate": err_ratio(sim, job, 60) > 0.01,
        "SLOAvailabilityFastBurn": err_ratio(sim, job, 3600) > 14.4 * AVAIL_BUDGET and err_ratio(sim, job, 300) > 14.4 * AVAIL_BUDGET,
        "SLOAvailabilitySlowBurn": err_ratio(sim, job, 6 * 3600) > 6 * AVAIL_BUDGET and err_ratio(sim, job, 1800) > 6 * AVAIL_BUDGET,
        "SLOLatencyFastBurn": lat_ratio(sim, job, 3600) > 14.4 * LAT_BUDGET and lat_ratio(sim, job, 300) > 14.4 * LAT_BUDGET,
        "TargetDown": sim.up[-1][job] == 0,
        "DependencyErrorsHigh": job == "orders" and dep_err_ratio(sim) > 0.05,
    }


FOR_S = {"TargetDown": 60, "DependencyErrorsHigh": 120}


class Evaluator:
    def __init__(self) -> None:
        self.active_since: dict[tuple[str, str], int] = {}
        self.first_fire: dict[tuple[str, str], int] = {}
        self.last_fire: dict[tuple[str, str], int] = {}

    def eval(self, sim: Sim) -> None:
        now = sim.t
        for job in ("orders", "payments"):
            for name, cond in conditions(sim, job).items():
                k = (name, job)
                if cond:
                    self.active_since.setdefault(k, now)
                    if now - self.active_since[k] >= FOR_S.get(name, 0):
                        self.first_fire.setdefault(k, now)
                        self.last_fire[k] = now
                else:
                    self.active_since.pop(k, None)

    def firing_now(self, sim) -> set[tuple[str, str]]:
        return {k for k, t in self.last_fire.items() if t == sim.t}


async def run_for(sim: Sim, ev: Evaluator | None, seconds: int) -> None:
    for _ in range(seconds // STEP):
        await step(sim)
        if ev:
            ev.eval(sim)


# ---------------------------------------------------------------- scenarios

def fmt(t: int | None) -> str:
    return "never" if t is None else f"{t // 60}m{t % 60:02d}s"


async def scenario(name: str, history_s: int, fault: Fault | None, fault_s: int, *, down: bool = False,
                   after_s: int = 0, watch=()) -> tuple[list[str], Sim, int]:
    sim = build()
    handlers = capture_logs(sim)
    try:
        await run_for(sim, None, history_s)
        ev = Evaluator()
        t0 = sim.t
        if fault:
            sim.payments.state.fault = fault
        sim.payments_down = down
        await run_for(sim, ev, fault_s)
        fired_during = {k: t - t0 for k, t in ev.first_fire.items()}
        resolved = {}
        if after_s:
            sim.payments.state.fault = Fault()
            sim.payments_down = False
            t1 = sim.t
            for _ in range(after_s // STEP):
                await step(sim)
                ev.eval(sim)
                for k in fired_during:
                    if k not in resolved and k not in ev.firing_now(sim):
                        resolved[k] = sim.t - t1
        lines = [f"-- {name}", f"   history before fault: {fmt(history_s)}, fault for {fmt(fault_s)}"]
        for k in watch:
            r = f", resolved {fmt(resolved.get(k))} after the fix" if after_s and k in fired_during else ""
            lines.append(f"   {k[0]:<26} {k[1]:<9} fired after {fmt(fired_during.get(k))}{r}")
        return lines, sim, t0
    finally:
        for lg, h in handlers:
            lg.removeHandler(h)
            lg.propagate = True


def trace_lookup(sim: Sim, t0: int, want) -> list[str]:
    """The LogQL `{service=~"orders|payments"} | trace_id="<id>"`, done on the captured JSON lines."""
    recs = [json.loads(x) for x in sim.logbuf.getvalue().splitlines() if x.strip()]
    for t, status, trace, _ in sim.responses:
        if t >= t0 and want(status) and trace:
            hits = [r for r in recs if r.get("trace_id") == trace]
            out = [f"   trace_id={trace} (HTTP {status} from orders): {len(hits)} log lines across "
                   f"{sorted({r['service'] for r in hits})}"]
            for r in hits:
                extra = {k: r[k] for k in ("route", "status", "duration_ms", "outcome", "payments_status") if k in r}
                out.append(f"     {r['service']:<8} {r['level']:<7} {r['msg']:<26} {json.dumps(extra)}")
            return out
    return ["   (no matching request)"]


async def main() -> None:
    hour = 3600
    lines = ["== fault injection -> alert detection (in-process services, virtual clock, 5 s scrape/eval, 2 req/s) =="]
    W = [("NaiveHighErrorRate", "orders"), ("SLOAvailabilityFastBurn", "orders"), ("SLOAvailabilityFastBurn", "payments"),
         ("DependencyErrorsHigh", "orders"), ("SLOAvailabilitySlowBurn", "orders")]

    out, sim, t0 = await scenario("A. payments returns 503 for 50% of charges (sustained)", hour,
                                  Fault(error_rate=0.5), 15 * 60, after_s=10 * 60, watch=W)
    lines += out
    lines.append("   theory for the fast burn with a full 1h window: 1h ratio = t/120 > 0.072  ->  t = 8m38s")
    lines += trace_lookup(sim, t0, lambda s: s >= 500)

    out, *_ = await scenario("B. one-minute 100% outage of payments, then healthy", hour, Fault(error_rate=1.0), 60,
                             after_s=5 * 60, watch=W)
    lines += out
    lines.append("   (B: 'fired after' covers the 1-minute fault only; nothing else fires in the 5 minutes after it)")

    out, sim, t0 = await scenario("C. payments latency +350 ms on every charge (sustained)", hour,
                                  Fault(latency_ms=350), 12 * 60,
                                  watch=[("SLOLatencyFastBurn", "orders"), ("SLOLatencyFastBurn", "payments"),
                                         ("NaiveHighErrorRate", "orders"), ("SLOAvailabilityFastBurn", "orders")])
    lines += out
    lines.append("   theory with a full 1h window: 1h slow ratio = t/60 > 0.144  ->  t = 8m38s")
    lines += trace_lookup(sim, t0, lambda s: s == 201)

    out, *_ = await scenario("D. payments container down (connection refused, scrape fails)", 10 * 60, None, 4 * 60,
                             down=True, watch=[("TargetDown", "payments"), ("SLOAvailabilityFastBurn", "orders"),
                                               ("DependencyErrorsHigh", "orders"), ("NaiveHighErrorRate", "orders")])
    lines += out

    out, *_ = await scenario("E. same fault as A on a freshly started stack (only 5 min of history)", 5 * 60,
                             Fault(error_rate=0.5), 10 * 60, watch=W)
    lines += out
    lines.append("   (E: the '1h' window only holds 5 min of clean data, so it crosses 7.2% far sooner. A real")
    lines.append("    stack started for a demo detects in about a minute; a long-running one takes the ~8.6 min of A)")

    text = "\n".join(lines) + "\n\n"
    print(text)
    with OUT.open("a", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    asyncio.run(main())
