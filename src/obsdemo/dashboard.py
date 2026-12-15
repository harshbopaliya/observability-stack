"""The Grafana dashboard, as code. ``python -m obsdemo.dashboard`` rewrites deploy/grafana/dashboards/obsdemo.json.

A test checks that the committed JSON equals what this module generates, and that every metric a
panel queries is actually exported by the services or defined by a recording rule.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}

_next_id = 0


def _id() -> int:
    global _next_id
    _next_id += 1
    return _next_id


def row(title: str, y: int) -> dict:
    return {"type": "row", "title": title, "id": _id(), "collapsed": False, "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
            "panels": []}


def ts(title: str, targets: list[tuple[str, str]], x: int, y: int, w: int = 12, h: int = 8, unit: str = "short",
       thresholds: list[tuple[float, str]] | None = None, description: str = "") -> dict:
    steps = [{"color": "green", "value": None}] + [{"color": c, "value": v} for v, c in (thresholds or [])]
    return {
        "type": "timeseries", "title": title, "id": _id(), "datasource": PROM, "description": description,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "custom": {"thresholdsStyle": {"mode": "line" if thresholds else "off"}, "fillOpacity": 5},
                "thresholds": {"mode": "absolute", "steps": steps},
            },
            "overrides": [],
        },
        "options": {"legend": {"displayMode": "table", "placement": "bottom", "calcs": ["lastNotNull", "max"]},
                    "tooltip": {"mode": "multi"}},
        "targets": [{"datasource": PROM, "refId": chr(65 + i), "expr": e, "legendFormat": lf}
                    for i, (e, lf) in enumerate(targets)],
    }


def stat(title: str, expr: str, x: int, y: int, w: int = 6, h: int = 4, unit: str = "percentunit",
         thresholds: list[tuple[float, str]] | None = None, legend: str = "{{job}}") -> dict:
    steps = [{"color": "red", "value": None}] + [{"color": c, "value": v} for v, c in (thresholds or [])]
    return {
        "type": "stat", "title": title, "id": _id(), "datasource": PROM, "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {"defaults": {"unit": unit, "decimals": 3, "thresholds": {"mode": "absolute", "steps": steps}},
                        "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background", "textMode": "value_and_name"},
        "targets": [{"datasource": PROM, "refId": "A", "expr": expr, "legendFormat": legend}],
    }


def logs(title: str, expr: str, x: int, y: int, w: int = 24, h: int = 10) -> dict:
    return {
        "type": "logs", "title": title, "id": _id(), "datasource": LOKI, "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "options": {"showTime": True, "wrapLogMessage": True, "prettifyLogMessage": False, "sortOrder": "Descending",
                    "enableLogDetails": True},
        "targets": [{"datasource": LOKI, "refId": "A", "expr": expr, "queryType": "range"}],
    }


def build() -> dict:
    global _next_id
    _next_id = 0
    J = 'job=~"$job"'
    panels = [
        row("RED: rate, errors, duration", 0),
        ts("Request rate by route and status", [(f"sum by (job, route, status) (job_route_status:http_requests:rate1m{{{J}}})",
                                                 "{{job}} {{route}} {{status}}")], 0, 1, unit="reqps"),
        ts("5xx ratio (5m)", [(f"slo:sli_error:ratio_rate5m{{{J}}}", "{{job}}")], 12, 1, unit="percentunit",
           thresholds=[(0.005, "orange"), (0.072, "red")],
           description="Orange: the 0.5% SLO budget. Red: the 14.4x fast-burn threshold."),
        ts("Latency p50 / p95 / p99 by route", [
            (f"job_route:http_request_duration_seconds:p50_1m{{{J}}}", "p50 {{job}} {{route}}"),
            (f"job_route:http_request_duration_seconds:p95_1m{{{J}}}", "p95 {{job}} {{route}}"),
            (f"job_route:http_request_duration_seconds:p99_1m{{{J}}}", "p99 {{job}} {{route}}"),
        ], 0, 9, unit="s", thresholds=[(0.3, "red")], description="Red line: the 300 ms latency SLO threshold."),
        ts("In-flight requests", [(f"http_requests_in_flight{{{J}}}", "{{job}}")], 12, 9),
        row("SLOs: burn rate and budget", 17),
        ts("Availability burn rate (x budget)", [
            (f"slo:sli_error:ratio_rate5m{{{J}}} / 0.005", "5m {{job}}"),
            (f"slo:sli_error:ratio_rate1h{{{J}}} / 0.005", "1h {{job}}"),
            (f"slo:sli_error:ratio_rate6h{{{J}}} / 0.005", "6h {{job}}"),
        ], 0, 18, w=9, thresholds=[(6, "orange"), (14.4, "red")],
            description="Fast burn pages when BOTH 1h and 5m are above 14.4; slow burn when 6h and 30m are above 6."),
        ts("Latency burn rate (x budget)", [
            (f"slo:sli_latency_error:ratio_rate5m{{{J}}} / 0.01", "5m {{job}}"),
            (f"slo:sli_latency_error:ratio_rate1h{{{J}}} / 0.01", "1h {{job}}"),
        ], 9, 18, w=9, thresholds=[(6, "orange"), (14.4, "red")]),
        stat("Availability, last 1d", f"1 - slo:sli_error:ratio_rate1d{{{J}}}", 18, 18,
             thresholds=[(0.99, "orange"), (0.995, "green")]),
        stat("Requests under 300 ms, last 1d", f"1 - slo:sli_latency_error:ratio_rate1d{{{J}}}", 18, 22,
             thresholds=[(0.98, "orange"), (0.99, "green")]),
        {
            "type": "table", "title": "Firing and pending alerts", "id": _id(), "datasource": PROM,
            "gridPos": {"h": 6, "w": 24, "x": 0, "y": 26},
            "targets": [{"datasource": PROM, "refId": "A", "expr": 'ALERTS{alertstate=~"firing|pending"}',
                         "format": "table", "instant": True}],
            "transformations": [{"id": "organize", "options": {"excludeByName": {"Time": True, "Value": True,
                                                                                  "__name__": True}}}],
        },
        row("Dependencies (orders -> payments)", 32),
        ts("Dependency calls by outcome", [
            (f"sum by (job, dependency, outcome) (rate(dependency_requests_total{{{J}}}[1m]))",
             "{{job}} -> {{dependency}} {{outcome}}")], 0, 33, w=8, unit="reqps"),
        ts("Dependency error ratio and p99", [
            (f"job_dependency:dependency_requests:error_ratio_1m{{{J}}}", "error ratio {{job}} -> {{dependency}}"),
            (f"job_dependency:dependency_request_duration_seconds:p99_1m{{{J}}}", "p99 s {{job}} -> {{dependency}}"),
        ], 8, 33, w=8),
        ts("Fault switch (demo only)", [
            ("payments_fault_error_rate", "injected error rate"),
            ("payments_fault_latency_seconds", "injected latency (s)"),
        ], 16, 33, w=8, description="Exported by payments so the demo is legible. Real incidents have no such panel."),
        row("Logs (Loki)", 41),
        ts("Log lines per minute by level", [], 0, 42, h=6) | {
            "datasource": LOKI,
            "targets": [{"datasource": LOKI, "refId": "A", "expr": 'sum by (service, level) (count_over_time({service=~"$job"}[1m]))',
                         "legendFormat": "{{service}} {{level}}", "queryType": "range"}],
        },
        logs("Errors and warnings", '{service=~"$job", level=~"error|warning"}', 0, 48),
        logs("One request across both services (set trace_id above)",
             '{service=~"orders|payments"} | trace_id="$trace_id"', 0, 58),
    ]
    return {
        "uid": "obsdemo-overview",
        "title": "obsdemo: orders -> payments",
        "tags": ["obsdemo", "slo"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": False,
        "refresh": "10s",
        "time": {"from": "now-30m", "to": "now"},
        "templating": {"list": [
            {"name": "job", "label": "service", "type": "custom", "query": "orders,payments", "multi": True,
             "includeAll": True, "allValue": "orders|payments",
             "current": {"selected": True, "text": ["All"], "value": ["$__all"]},
             "options": []},
            {"name": "trace_id", "label": "trace_id", "type": "textbox", "query": "", "current": {"text": "", "value": ""}},
        ]},
        "annotations": {"list": [
            {"name": "Fault switch changes", "datasource": LOKI, "enable": True, "iconColor": "orange",
             "expr": '{service="payments"} |= "fault switch changed"'},
        ]},
        "panels": panels,
    }


DASHBOARD_PATH = Path(__file__).resolve().parents[2] / "deploy" / "grafana" / "dashboards" / "obsdemo.json"


def render() -> str:
    return json.dumps(build(), indent=2) + "\n"


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else DASHBOARD_PATH
    out.write_text(render(), encoding="utf-8", newline="\n")
    print(f"wrote {out}")
