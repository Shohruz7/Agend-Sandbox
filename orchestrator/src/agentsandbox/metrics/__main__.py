"""`python -m agentsandbox.metrics [--runs DIR] [--port N]`: the exporter (ADR 0013)."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from agentsandbox.metrics.exporter import Exporter, server

DEFAULT_RUNS = Path(__file__).resolve().parents[4] / ".runs"


def main() -> None:
    p = argparse.ArgumentParser(prog="agentsandbox.metrics", description=__doc__)
    p.add_argument("--runs", type=Path, default=DEFAULT_RUNS, help="holds */store.db")
    p.add_argument("--port", type=int, default=9465, help="on 127.0.0.1")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    with server(Exporter(args.runs), args.port) as srv:
        logging.info("serving %s on http://127.0.0.1:%d/metrics", args.runs, srv.server_port)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
