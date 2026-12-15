"""Label cardinality: raw-path labels (naive) vs route-template labels (fixed).

Drives the real orders app in-process with N distinct order ids plus scanner noise, then counts the
series each /metrics exposes and how big the scrape payload is. Appends to bench/results.txt.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from obsdemo.metrics import series_count
from obsdemo.orders import create_orders_app

sys.stdout.reconfigure(encoding="utf-8")
OUT = Path(__file__).with_name("results.txt")


def run(naive: bool, n_ids: int, n_scanner: int) -> dict:
    app = create_orders_app(payments_url="http://unused", naive_metrics=naive)
    with TestClient(app) as c:
        for i in range(n_ids):
            c.get(f"/orders/ord_{i:08d}")
        for i in range(n_scanner):
            c.get(f"/scan/{i}/wp-login.php")
        t0 = time.perf_counter()
        body = c.get("/metrics").content
        scrape_ms = (time.perf_counter() - t0) * 1000
    reg = app.state.metrics.registry
    return {"series_http": series_count(reg, "http_request"), "series_all": series_count(reg),
            "bytes": len(body), "scrape_ms": scrape_ms}


def main() -> None:
    lines = ["== label cardinality: naive (raw path) vs fixed (route template) ==",
             "requests: GET /orders/<id> for N distinct ids (404) + N/10 scanner paths",
             f"{'N ids':>7} | {'naive http_* series':>19} | {'fixed http_* series':>19} | {'naive /metrics':>14} | {'fixed /metrics':>14} | {'naive scrape':>12} | {'fixed scrape':>12}"]
    for n in (100, 1_000, 5_000):
        nv, fx = run(True, n, n // 10), run(False, n, n // 10)
        lines.append(f"{n:>7} | {nv['series_http']:>19,} | {fx['series_http']:>19,} | {nv['bytes'] / 1024:>11,.0f} KiB | "
                     f"{fx['bytes'] / 1024:>11,.1f} KiB | {nv['scrape_ms']:>9.1f} ms | {fx['scrape_ms']:>9.1f} ms")
        print(lines[-1], flush=True)
    lines.append("(scrape times are single samples on a shared, busy machine: noisy; the series counts are exact)")
    text = "\n".join(lines) + "\n\n"
    print(text)
    with OUT.open("a", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    main()
