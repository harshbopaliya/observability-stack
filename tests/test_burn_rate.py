"""The burn-rate logic used by bench/alert_sim.py, on synthetic counters (no Docker needed).

Mirrors scenarios 1 and 2 of tests/promtool/alerts_test.yml, so the naive-vs-SLO behaviour is checked
locally even when promtool cannot run.
"""

from __future__ import annotations

import importlib.util
import sys
from types import SimpleNamespace

from .conftest import ROOT

spec = importlib.util.spec_from_file_location("alert_sim", ROOT / "bench" / "alert_sim.py")
sim_mod = importlib.util.module_from_spec(spec)
sys.modules["alert_sim"] = sim_mod  # dataclasses look the module up by name
spec.loader.exec_module(sim_mod)

STEP = sim_mod.STEP


def make(history_steps: int, fault_steps: int, err_frac: float, after_steps: int = 0):
    """10 requests per 5 s step on orders; `err_frac` of them 502 during the fault."""
    sim = SimpleNamespace(samples=[], up=[], t=0)
    ok = err = 0.0
    timeline = [0.0] * history_steps + [err_frac] * fault_steps + [0.0] * after_steps
    ev = sim_mod.Evaluator()
    for i, frac in enumerate(timeline):
        err += 10 * frac
        ok += 10 * (1 - frac)
        sim.samples.append({
            ("orders", "http_requests_total", frozenset({"route": "/orders", "status": "201"}.items())): ok,
            ("orders", "http_requests_total", frozenset({"route": "/orders", "status": "502"}.items())): err,
        })
        sim.up.append({"orders": 1, "payments": 1})
        sim.t += STEP
        if i >= history_steps:
            ev.eval(sim)
    t0 = history_steps * STEP + STEP
    return {k[0]: t - t0 for k, t in ev.first_fire.items() if k[1] == "orders"}


def test_sustained_50pct_fast_burn_fires_near_theory():
    fired = make(history_steps=720, fault_steps=12 * 12, err_frac=0.5)
    assert fired["NaiveHighErrorRate"] <= 10
    # theory: 1h ratio = t/120 crosses 0.072 at 8m38s
    assert 8 * 60 <= fired["SLOAvailabilityFastBurn"] <= 9 * 60


def test_one_minute_blip_pages_naive_but_not_slo():
    fired = make(history_steps=720, fault_steps=12, err_frac=1.0, after_steps=60)
    assert "NaiveHighErrorRate" in fired
    assert "SLOAvailabilityFastBurn" not in fired
    assert "SLOAvailabilitySlowBurn" not in fired


def test_low_error_rate_below_fast_burn_threshold_never_fast_pages():
    # 5% errors = 10x burn: below 14.4x, so the fast-burn page must stay silent
    fired = make(history_steps=720, fault_steps=30 * 12, err_frac=0.05)
    assert "SLOAvailabilityFastBurn" not in fired
    assert "NaiveHighErrorRate" in fired
