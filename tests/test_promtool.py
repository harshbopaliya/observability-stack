"""promtool (from the official prom/prometheus image) validates the config and runs the alert unit tests.

Skipped when Docker is not available; CI runs it on ubuntu-latest where Docker is present.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from .conftest import ROOT, docker_available

IMAGE = "prom/prometheus:v3.1.0"

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not docker_available(), reason="Docker daemon not available"),
]


def promtool(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    cmd = ["docker", "run", "--rm", "-v", f"{ROOT}:/work", "-w", "/work", "--entrypoint", "promtool", IMAGE, *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=env)


def test_promtool_check_rules():
    rules = [f"deploy/prometheus/rules/{f}" for f in ("red.yml", "slo.yml", "alerts.yml", "naive_alerts.yml")]
    r = promtool("check", "rules", *rules)
    assert r.returncode == 0, r.stdout + r.stderr


def test_promtool_check_config():
    # rule_files paths are container paths (/etc/prometheus/rules), so mount them there for the check
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    cmd = ["docker", "run", "--rm", "-v", f"{ROOT / 'deploy' / 'prometheus'}:/etc/prometheus", "--entrypoint",
           "promtool", IMAGE, "check", "config", "/etc/prometheus/prometheus.yml"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0, r.stdout + r.stderr


def test_promtool_alert_unit_tests():
    r = promtool("test", "rules", "tests/promtool/alerts_test.yml")
    assert r.returncode == 0, r.stdout + r.stderr
