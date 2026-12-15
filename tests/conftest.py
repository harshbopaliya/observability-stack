from __future__ import annotations

import io
import json
import logging
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from obsdemo.logs import JsonFormatter
from obsdemo.orders import create_orders_app
from obsdemo.payments import create_payments_app

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class LogCapture:
    """Attach a JsonFormatter handler per service logger and collect parsed JSON lines."""

    def __init__(self) -> None:
        self.buf = io.StringIO()

    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.buf.getvalue().splitlines() if line.strip()]


@pytest.fixture
def stack():
    """orders -> payments wired in-process: orders' httpx client talks to payments via ASGITransport.

    Both services log into one buffer, each through a formatter stamped with its own service name
    (loggers are ``obsdemo.<service>[.access]``), as Loki would see two containers.
    """
    payments = create_payments_app(seed=1)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=payments), base_url="http://payments")
    orders = create_orders_app(payments_client=client)

    cap = LogCapture()
    handlers = []
    for svc in ("orders", "payments"):
        lg = logging.getLogger(f"obsdemo.{svc}")
        h = logging.StreamHandler(cap.buf)
        h.setFormatter(JsonFormatter(svc))
        lg.addHandler(h)
        lg.setLevel(logging.INFO)
        handlers.append((lg, h))
    try:
        yield orders, payments, cap
    finally:
        for lg, h in handlers:
            lg.removeHandler(h)
