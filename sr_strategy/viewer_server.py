from __future__ import annotations

import argparse
import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
RUNS_DIR = BASE_DIR / "runs"
VIEWER_HTML = BASE_DIR / "nifty_sr_viewer.html"


class ViewerHandler(SimpleHTTPRequestHandler):
    def _send_json(self, data: object, status: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = unquote(parsed.path)

        if route in {"/", "/index.html", "/nifty_sr_viewer.html"}:
            if not VIEWER_HTML.exists():
                self._send_json({"error": f"Place nifty_sr_viewer.html at {VIEWER_HTML}"}, status=404)
                return
            html = VIEWER_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if route == "/api/runs":
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            files = sorted(
                [p for p in RUNS_DIR.iterdir() if p.suffix.lower() in {".json", ".jsonl"}],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            self._send_json({"runs": [p.stem for p in files]})
            return

        if route.startswith("/api/runs/"):
            run_id = route[len("/api/runs/") :].strip("/")
            target = (RUNS_DIR / f"{run_id}.json").resolve()
            if not str(target).startswith(str(RUNS_DIR.resolve())) or not target.exists():
                self._send_json({"error": f"Run not found: {run_id}"}, status=404)
                return
            self._send_json(json.loads(target.read_text(encoding="utf-8")))
            return

        self.send_error(404, "Not found")

    def log_message(self, format: str, *args) -> None:
        return  # Keep terminal output clean


def main() -> None:
    parser = argparse.ArgumentParser(description="Local auto-reading server for NIFTY S/R viewer")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), ViewerHandler)
    print(f"Viewer running at http://127.0.0.1:{args.port}/ (reading from {RUNS_DIR})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped viewer server.")


if __name__ == "__main__":
    main()