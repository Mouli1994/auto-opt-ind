from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sr_strategy.live_5strat.auth_auto import _load_env  # noqa: E402
from sr_strategy.live_5strat.engine import Live5StrategyRunner  # noqa: E402
from sr_strategy.live_5strat.store import Live5StratStore  # noqa: E402

HTML_PATH = Path(__file__).resolve().parent / "dashboard.html"


def make_handler(runner: Live5StrategyRunner):
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, payload: object, status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html", "/dashboard.html"):
                body = HTML_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/state":
                self._send_json(runner.snapshot())
                return

            if parsed.path == "/api/trades":
                qs = parse_qs(parsed.query)
                sid = qs.get("strategy", ["ALL"])[0]
                self._send_json({"trades": runner.store.get_trades(strategy_id=sid, limit=500)})
                return

            self.send_error(404, "Not found")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return Handler


def main() -> None:
    _load_env()
    ap = argparse.ArgumentParser(description="Live 5-strategy NIFTY paper runner + dashboard UI")
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--poll-seconds", type=float, default=10.0)
    ap.add_argument("--fut-key", default=os.getenv("UPSTOX_FUT_KEY", "NSE_FO|58875"))
    ap.add_argument("--db", default="sr_strategy/runs/live_5strat/live_5strat.db")
    ap.add_argument("--dry-run", action="store_true", help="Start UI server without hitting Upstox API.")
    args = ap.parse_args()

    store = Live5StratStore(REPO_ROOT / args.db)
    runner = Live5StrategyRunner(
        store=store,
        fut_key=args.fut_key,
        poll_seconds=args.poll_seconds,
        dry_run=args.dry_run,
    )
    t = threading.Thread(target=runner.run_forever, daemon=True)
    t.start()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(runner))
    print(f"[LIVE-5STRAT] Dashboard running at http://127.0.0.1:{args.port}/ (db={args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        runner.stop()
        server.server_close()


if __name__ == "__main__":
    main()
