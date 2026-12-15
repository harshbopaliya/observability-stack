"""Entry point used by the container: ``python -m obsdemo.serve orders|payments``."""

from __future__ import annotations

import os
import sys

import uvicorn

from obsdemo.logs import configure_logging


def main(argv: list[str] | None = None) -> None:
    args = argv if argv is not None else sys.argv[1:]
    service = args[0] if args else os.environ.get("SERVICE", "orders")
    port = int(os.environ.get("PORT", "8000"))
    configure_logging(service)
    if service == "orders":
        from obsdemo.orders import create_orders_app

        app = create_orders_app()
    elif service == "payments":
        from obsdemo.payments import create_payments_app

        app = create_payments_app()
    else:
        raise SystemExit(f"unknown service {service!r}")
    uvicorn.run(app, host="0.0.0.0", port=port, log_config=None, access_log=False)


if __name__ == "__main__":
    main()
