"""Against the running docker-compose stack. Opt-in: OBSDEMO_STACK=1 (CI's `stack` job sets it)."""

from __future__ import annotations

import os
import time

import httpx
import pytest

pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(os.environ.get("OBSDEMO_STACK") != "1", reason="set OBSDEMO_STACK=1 with the compose stack up"),
]

PROM, LOKI, GRAFANA, ORDERS = "http://localhost:19090", "http://localhost:13100", "http://localhost:13000", "http://localhost:18081"


def eventually(fn, timeout=90, every=3):
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = fn()
            if result:
                return result
        except (httpx.HTTPError, KeyError, ValueError):
            pass
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {fn.__name__}")
        time.sleep(every)


def test_targets_up_and_rules_loaded():
    def targets_up():
        r = httpx.get(f"{PROM}/api/v1/targets").json()["data"]["activeTargets"]
        return {t["labels"]["job"] for t in r if t["health"] == "up"} >= {"orders", "payments"}

    eventually(targets_up)
    groups = {g["name"] for g in httpx.get(f"{PROM}/api/v1/rules").json()["data"]["groups"]}
    assert {"red", "slo-availability", "slo-latency", "targets", "naive"} <= groups


def test_request_logs_reach_loki_with_trace_id_in_both_services():
    r = httpx.post(f"{ORDERS}/orders", json={"item": "a", "amount_cents": 1})
    assert r.status_code == 201
    trace = r.headers["x-trace-id"]

    def services_with_trace():
        q = f'{{service=~"orders|payments"}} | trace_id="{trace}"'
        res = httpx.get(f"{LOKI}/loki/api/v1/query_range",
                        params={"query": q, "start": str(int((time.time() - 600) * 1e9))}).json()["data"]["result"]
        svcs = {s["stream"]["service"] for s in res}
        return svcs if svcs == {"orders", "payments"} else None

    eventually(services_with_trace)


def test_grafana_has_dashboard_and_datasources():
    def dash():
        return httpx.get(f"{GRAFANA}/api/dashboards/uid/obsdemo-overview").status_code == 200

    eventually(dash)
    uids = {d["uid"] for d in httpx.get(f"{GRAFANA}/api/datasources").json()}
    assert {"prometheus", "loki"} <= uids
