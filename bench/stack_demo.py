"""Real-stack demo: load -> inject a payments fault -> time until Prometheus reports the alert firing.

Needs `docker compose up -d --build` first. NOT run for the committed results (Docker Desktop was not
available while the numbers were taken); bench/alert_sim.py is the in-process equivalent.

    python bench/stack_demo.py --warmup 300 --fault-error-rate 0.5
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

import httpx

from obsdemo.loadgen import LoadStats, run_load

sys.stdout.reconfigure(encoding="utf-8")
OUT = Path(__file__).with_name("results.txt")
PROM, LOKI, ORDERS, PAYMENTS = "http://localhost:19090", "http://localhost:13100", "http://localhost:18081", "http://localhost:18082"


async def firing(c: httpx.AsyncClient, alertname: str) -> list[dict]:
    r = await c.get(f"{PROM}/api/v1/query", params={"query": f'ALERTS{{alertname="{alertname}",alertstate="firing"}}'})
    return r.json()["data"]["result"]


async def wait_for_alert(c, alertname: str, timeout_s: float, t0: float) -> float | None:
    while time.monotonic() - t0 < timeout_s:
        if await firing(c, alertname):
            return time.monotonic() - t0
        await asyncio.sleep(2)
    return None


async def main(a) -> None:
    lines = ["== real stack (docker compose): fault -> ALERTS firing =="]
    stop = asyncio.Event()
    stats = LoadStats()
    load = asyncio.create_task(run_load(ORDERS, a.rps, 10**9, stats=stats, stop=stop))
    async with httpx.AsyncClient(timeout=10) as c:
        await c.put(f"{PAYMENTS}/admin/fault", json={"error_rate": 0, "latency_ms": 0})
        print(f"warming up {a.warmup}s ...", flush=True)
        await asyncio.sleep(a.warmup)
        t0 = time.monotonic()
        await c.put(f"{PAYMENTS}/admin/fault", json={"error_rate": a.fault_error_rate, "latency_ms": 0})
        results = await asyncio.gather(*(wait_for_alert(c, n, a.timeout, t0) for n in
                                         ("NaiveHighErrorRate", "SLOAvailabilityFastBurn", "DependencyErrorsHigh")))
        for n, t in zip(("NaiveHighErrorRate", "SLOAvailabilityFastBurn", "DependencyErrorsHigh"), results, strict=True):
            lines.append(f"   {n:<26} firing after {'never' if t is None else f'{t:.0f}s'}")
        # localize: which dependency, then the logs of one failed request
        r = await c.get(f"{PROM}/api/v1/query", params={"query": "job_dependency:dependency_requests:error_ratio_1m"})
        for s in r.json()["data"]["result"]:
            lines.append(f"   dependency error ratio {s['metric']}: {float(s['value'][1]):.3f}")
        if stats.failed_traces:
            trace = stats.failed_traces[-1][1]
            await asyncio.sleep(10)  # Alloy -> Loki shipping delay
            q = f'{{service=~"orders|payments"}} | trace_id="{trace}"'
            r = await c.get(f"{LOKI}/loki/api/v1/query_range", params={"query": q, "limit": 50,
                                                                       "start": str(int((time.time() - 900) * 1e9))})
            streams = r.json()["data"]["result"]
            lines.append(f"   LogQL {q}: {sum(len(s['values']) for s in streams)} lines from "
                         f"{sorted({s['stream'].get('service') for s in streams})}")
        await c.put(f"{PAYMENTS}/admin/fault", json={"error_rate": 0, "latency_ms": 0})
    stop.set()
    await load
    lines.append(f"   load: {stats.summary()}")
    text = "\n".join(lines) + "\n\n"
    print(text)
    with OUT.open("a", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--rps", type=float, default=20)
    p.add_argument("--warmup", type=float, default=300)
    p.add_argument("--fault-error-rate", type=float, default=0.5)
    p.add_argument("--timeout", type=float, default=900)
    asyncio.run(main(p.parse_args()))
