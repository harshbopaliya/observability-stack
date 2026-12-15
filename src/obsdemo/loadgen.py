"""Open-loop load generator for the orders service.

Open loop (fixed arrival rate, not "send the next request when the last one returns"): when payments
slows down, a closed-loop generator would quietly send *fewer* requests and hide the latency problem.

Mix: 75% POST /orders, 20% GET /orders/{id} for an id created earlier, 5% GET of an unknown id (404).
"""

from __future__ import annotations

import argparse
import asyncio
import random
import time
from collections import Counter
from dataclasses import dataclass, field

import httpx


@dataclass
class LoadStats:
    sent: int = 0
    statuses: Counter = field(default_factory=Counter)
    latencies_s: list[float] = field(default_factory=list)
    failed_traces: list[tuple[int, str]] = field(default_factory=list)  # (status, trace_id)
    slow_traces: list[tuple[float, str]] = field(default_factory=list)  # (seconds, trace_id)

    def summary(self) -> str:
        lat = sorted(self.latencies_s)

        def pct(p: float) -> float:
            return lat[min(len(lat) - 1, int(p * len(lat)))] * 1000 if lat else float("nan")

        codes = ", ".join(f"{k}:{v}" for k, v in sorted(self.statuses.items(), key=lambda kv: str(kv[0])))
        return f"sent={self.sent} [{codes}] p50={pct(0.5):.1f}ms p99={pct(0.99):.1f}ms"


async def run_load(
    base_url: str, rps: float, duration_s: float, *, seed: int = 0, stats: LoadStats | None = None,
    client: httpx.AsyncClient | None = None, slow_threshold_s: float = 0.3, stop: asyncio.Event | None = None,
) -> LoadStats:
    stats = stats or LoadStats()
    rng = random.Random(seed)
    own = client is None
    client = client or httpx.AsyncClient(base_url=base_url, timeout=5.0)
    created: list[str] = []
    tasks: set[asyncio.Task] = set()

    async def one(i: int) -> None:
        r = rng.random()
        t0 = time.perf_counter()
        try:
            if r < 0.75 or not created:
                resp = await client.post("/orders", json={"item": f"sku-{rng.randrange(50)}", "amount_cents": 1999},
                                         headers={"x-request-id": f"lg-{seed}-{i}"})
                if resp.status_code == 201:
                    created.append(resp.json()["order_id"])
                    if len(created) > 5000:
                        del created[:1000]
            elif r < 0.95:
                resp = await client.get(f"/orders/{rng.choice(created)}")
            else:
                resp = await client.get(f"/orders/ord_missing{rng.randrange(10**6)}")
            status: int | str = resp.status_code
            trace = resp.headers.get("x-trace-id", "")
        except httpx.HTTPError as exc:
            status, trace = type(exc).__name__, ""
        elapsed = time.perf_counter() - t0
        stats.statuses[status] += 1
        stats.latencies_s.append(elapsed)
        if isinstance(status, int) and status >= 500 and len(stats.failed_traces) < 200:
            stats.failed_traces.append((status, trace))
        if elapsed > slow_threshold_s and len(stats.slow_traces) < 200:
            stats.slow_traces.append((elapsed, trace))

    try:
        start = time.perf_counter()
        i = 0
        while time.perf_counter() - start < duration_s and not (stop and stop.is_set()):
            target = start + i / rps
            delay = target - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            t = asyncio.create_task(one(i))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
            stats.sent += 1
            i += 1
        if tasks:
            await asyncio.gather(*tasks)
    finally:
        if own:
            await client.aclose()
    return stats


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default="http://localhost:18081")
    p.add_argument("--rps", type=float, default=20)
    p.add_argument("--duration", type=float, default=60)
    a = p.parse_args()
    s = asyncio.run(run_load(a.url, a.rps, a.duration))
    print(s.summary())


if __name__ == "__main__":
    main()
