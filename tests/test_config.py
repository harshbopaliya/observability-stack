"""Offline validity checks for the stack config: YAML parses, rules are well-formed, and the dashboard
only queries metrics that actually exist."""

from __future__ import annotations

import json
import re

import yaml
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from obsdemo import dashboard
from obsdemo.orders import create_orders_app
from obsdemo.payments import create_payments_app

from .conftest import DEPLOY, ROOT

RULES = DEPLOY / "prometheus" / "rules"
PROMQL_WORDS = {
    "sum", "by", "without", "rate", "irate", "increase", "histogram_quantile", "count_over_time", "and", "or",
    "unless", "on", "ignoring", "group_left", "group_right", "le", "avg", "max", "min", "count", "topk",
    "abs", "absent", "bool", "offset", "job", "route", "status", "dependency", "outcome", "alertstate",
}


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def exported_metric_names() -> set[str]:
    """Every sample name the two services expose after serving some traffic."""
    payments = create_payments_app(seed=0)
    names: set[str] = set()
    import httpx

    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=payments), base_url="http://p")
    orders = create_orders_app(payments_client=client)
    with TestClient(orders) as oc, TestClient(payments) as pc:
        oc.post("/orders", json={"item": "a", "amount_cents": 1})
        for text in (oc.get("/metrics").text, pc.get("/metrics").text):
            for fam in text_string_to_metric_families(text):
                names.update(s.name for s in fam.samples)
    return names


RULE_FILES = ("red.yml", "slo.yml", "alerts.yml", "naive_alerts.yml")


def all_rules() -> list[dict]:
    return [r for f in RULE_FILES for g in load(RULES / f)["groups"] for r in g["rules"]]


def recording_rule_names() -> set[str]:
    return {r["record"] for r in all_rules() if "record" in r}


def metric_identifiers(expr: str) -> set[str]:
    # strip label matchers, strings, durations; what remains that looks like a name is a metric
    expr = re.sub(r"\{[^}]*\}", " ", expr)
    expr = re.sub(r'"[^"]*"', " ", expr)
    expr = re.sub(r"\[[^\]]*\]", " ", expr)
    expr = re.sub(r"\b(by|without|on|ignoring)\s*\([^)]*\)", " ", expr)
    return {t for t in re.findall(r"[a-zA-Z_:][a-zA-Z0-9_:]*", expr) if t not in PROMQL_WORDS}


def test_all_yaml_parses():
    files = [*DEPLOY.rglob("*.yml"), ROOT / "docker-compose.yml", ROOT / "tests" / "promtool" / "alerts_test.yml"]
    assert len(files) >= 9
    for f in files:
        assert load(f) is not None, f


def test_prometheus_config_points_at_rules_and_services():
    cfg = load(DEPLOY / "prometheus" / "prometheus.yml")
    jobs = {s["job_name"] for s in cfg["scrape_configs"]}
    assert {"orders", "payments"} <= jobs
    names = [rf.rsplit("/", 1)[-1] for rf in cfg["rule_files"]]
    assert sorted(names) == sorted(RULE_FILES)
    promtool = load(ROOT / "tests" / "promtool" / "alerts_test.yml")
    assert sorted(x.rsplit("/", 1)[-1] for x in promtool["rule_files"]) == sorted(RULE_FILES)


def test_alerts_have_severity_summary_runbook_and_use_defined_records():
    records = recording_rule_names()
    exported = exported_metric_names()
    alerts = [r for r in all_rules() if "alert" in r]
    names = {a["alert"] for a in alerts}
    assert {"SLOAvailabilityFastBurn", "SLOAvailabilitySlowBurn", "SLOLatencyFastBurn", "TargetDown",
            "NaiveHighErrorRate", "DependencyErrorsHigh"} <= names
    for a in alerts:
        assert a["labels"]["severity"] in {"page", "ticket", "warning"}, a["alert"]
        assert a["annotations"]["summary"] and a["annotations"]["runbook_url"], a["alert"]
        for ident in metric_identifiers(a["expr"]):
            assert ident in records or ident in exported or ident == "up", (a["alert"], ident)


def test_burn_rate_alerts_pair_long_and_short_windows():
    for g in load(RULES / "slo.yml")["groups"]:
        for a in g["rules"]:
            if "alert" not in a:
                continue
            windows = re.findall(r"ratio_rate(\d+[mhd])", a["expr"])
            assert len(windows) == 2, a["alert"]
            secs = {"m": 60, "h": 3600, "d": 86400}
            long_s, short_s = sorted((int(w[:-1]) * secs[w[-1]] for w in windows), reverse=True)
            assert long_s == 12 * short_s, a["alert"]  # SRE workbook: short window = 1/12 of long
            assert "for" not in a, a["alert"]


def test_recording_rules_only_use_exported_metrics():
    exported = exported_metric_names()
    for r in all_rules():
        if "record" in r:
            for ident in metric_identifiers(r["expr"]):
                assert ident in exported, (r["record"], ident)


def test_alerts_read_records_from_their_own_group():
    """Cross-group reads see the previous evaluation (found via promtool, see slo.yml)."""
    for f in RULE_FILES:
        for g in load(RULES / f)["groups"]:
            local = {r["record"] for r in g["rules"] if "record" in r}
            for r in g["rules"]:
                if "alert" in r:
                    used = {i for i in metric_identifiers(r["expr"]) if ":" in i}
                    assert used <= local, (r["alert"], used - local)


def test_dashboard_json_is_generated_and_queries_real_metrics():
    committed = (DEPLOY / "grafana" / "dashboards" / "obsdemo.json").read_text(encoding="utf-8")
    assert committed == dashboard.render(), "run: python -m obsdemo.dashboard"
    dash = json.loads(committed)
    known = exported_metric_names() | recording_rule_names() | {"ALERTS", "up"}
    ds_uids = {d["uid"] for d in load(DEPLOY / "grafana" / "provisioning" / "datasources" / "datasources.yml")["datasources"]}
    prom_exprs = 0
    for p in dash["panels"]:
        for t in p.get("targets", []):
            assert t["datasource"]["uid"] in ds_uids
            if t["datasource"]["type"] == "prometheus":
                prom_exprs += 1
                for ident in metric_identifiers(t["expr"]):
                    assert ident in known, (p["title"], ident)
            else:
                # LogQL: streams selected by the labels Alloy sets
                assert "service=" in t["expr"] or "service=~" in t["expr"], p["title"]
    assert prom_exprs >= 15
    ids = [p["id"] for p in dash["panels"]]
    assert len(ids) == len(set(ids))


def test_alloy_keeps_ids_out_of_loki_labels():
    cfg = (DEPLOY / "alloy" / "config.alloy").read_text(encoding="utf-8")
    labels_block = re.search(r"stage\.labels\s*\{(.*?)\n  \}", cfg, re.S).group(1)
    assert "level" in labels_block
    for high_card in ("trace_id", "request_id", "span_id"):
        assert high_card not in labels_block
    assert "stage.structured_metadata" in cfg and "http://loki:3100/loki/api/v1/push" in cfg


def test_compose_host_ports_are_unique_and_match_docs():
    compose = load(ROOT / "docker-compose.yml")
    assert compose["name"] == "obsdemo"
    host_ports = [p.split(":")[0] for s in compose["services"].values() for p in s.get("ports", [])]
    assert len(host_ports) == len(set(host_ports))
    assert {"13000", "19090", "13100", "18081", "18082", "19093"} <= set(host_ports)
