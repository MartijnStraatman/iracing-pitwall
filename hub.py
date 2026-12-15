"""Team hub: collects what every teammate's agent sends and serves the team dashboard.

    uv run hub.py --key OURSECRET                # listens on port 8765

One teammate runs this (any PC that stays on during the race; the hub uses almost no CPU).
Everyone's agent sends to it, and everyone opens the dashboard:
    http://<hub address>:8765/?key=OURSECRET

Laps and stops are also written to hub_data/ so a restarted hub picks up where it was.
Only the standard library is used.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from teamcore import TeamCar, car_key

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 1_000_000
RECENT_S = 12 * 3600      # sessions shown on the dashboard: active in the last 12 hours
MAX_CARS = 8


class Hub:
    def __init__(self, key, data_dir="hub_data", settings=None):
        self.key = key
        self.data_dir = data_dir
        self.settings = settings or {}
        self.cars: dict[str, TeamCar] = {}
        self.lock = threading.Lock()
        self.files = {}
        os.makedirs(data_dir, exist_ok=True)
        self._load()

    # ---- persistence -------------------------------------------------------
    def _path(self, key):
        return os.path.join(self.data_dir, f"{key}.jsonl")

    def _persister(self, key):
        def persist(kind, rec):
            f = self.files.get(key)
            if f is None:
                f = self.files[key] = open(self._path(key), "a", encoding="utf-8")
            f.write(json.dumps({"kind": kind, "rec": rec}) + "\n")
            f.flush()
        return persist

    def _load(self):
        for name in sorted(os.listdir(self.data_dir)):
            if not name.endswith(".jsonl"):
                continue
            key = name[:-6]
            car = self._car(key)
            with open(os.path.join(self.data_dir, name), encoding="utf-8") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                        car.load(e["kind"], e["rec"])
                    except (ValueError, KeyError):
                        continue
            car.updated = os.path.getmtime(os.path.join(self.data_dir, name))
            if car.laps or car.stops:
                print(f"loaded {key}: {len(car.laps)} laps, {len(car.stops)} stops")

    def _car(self, key):
        car = self.cars.get(key)
        if car is None:
            car = self.cars[key] = TeamCar(key, self.settings, self._persister(key))
        return car

    # ---- api ---------------------------------------------------------------
    def push(self, messages):
        now = time.time()
        with self.lock:
            for m in messages:
                if not isinstance(m, dict) or m.get("type") not in ("snap", "lap", "pit"):
                    continue
                if m.get("sub") is None or m.get("car") is None:
                    continue
                self._car(car_key(m)).ingest(m, now)

    def close(self):
        """Close the saved-data files (the hub can be loaded again from them)."""
        with self.lock:
            for f in self.files.values():
                f.close()
            self.files.clear()

    def state(self):
        now = time.time()
        with self.lock:
            cars = sorted(self.cars.values(), key=lambda c: -c.updated)
            show = [c for c in cars if now - c.updated < RECENT_S][:MAX_CARS] or cars[:1]
            views = [c.view(now) for c in show]
        return {"server_time": now, "cars": views}


def make_handler(hub: Hub):
    dashboard = os.path.join(HERE, "dashboard.html")

    class Handler(BaseHTTPRequestHandler):
        server_version = "teamdash"

        def log_message(self, fmt, *args):     # quiet
            pass

        def _authorized(self):
            q = parse_qs(urlparse(self.path).query)
            got = self.headers.get("X-Team-Key") or (q.get("key") or [None])[0]
            return got is not None and secrets.compare_digest(str(got), hub.key)

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                with open(dashboard, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/health":
                return self._send(200, '{"ok": true}')
            if path == "/api/state":
                if not self._authorized():
                    return self._send(401, '{"error": "wrong or missing team key"}')
                return self._send(200, json.dumps(hub.state()))
            return self._send(404, '{"error": "not found"}')

        def do_POST(self):
            if urlparse(self.path).path != "/api/push":
                return self._send(404, '{"error": "not found"}')
            if not self._authorized():
                return self._send(401, '{"error": "wrong or missing team key"}')
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self._send(400, '{"error": "bad size"}')
            try:
                body = json.loads(self.rfile.read(n))
            except ValueError:
                return self._send(400, '{"error": "bad json"}')
            hub.push(body.get("messages", []) if isinstance(body, dict) else [])
            return self._send(200, '{"ok": true}')

    return Handler


def serve(hub, host="0.0.0.0", port=8765):
    srv = ThreadingHTTPServer((host, port), make_handler(hub))
    srv.daemon_threads = True
    return srv


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key", default=os.environ.get("TEAMDASH_KEY"),
                    help="team key (shared secret); default: $TEAMDASH_KEY, else a random one is made")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--data", default="hub_data", help="folder for saved laps/stops")
    ap.add_argument("--reserve", type=float, default=0.3, help="fuel margin (laps) when boxing")
    ap.add_argument("--margin", type=float, default=1.0, help="extra laps of fuel on the final fill")
    ap.add_argument("--pit-loss", type=float, default=55.0,
                    help="seconds a stop costs, used until the first stop of the race is measured")
    args = ap.parse_args()
    key = args.key or secrets.token_urlsafe(8)
    shown = "<team key>" if key == os.environ.get("TEAMDASH_KEY") else key     # keep secrets out of logs
    hub = Hub(key, args.data, {"reserve_laps": args.reserve, "finish_margin_laps": args.margin,
                               "pit_loss_s": args.pit_loss})
    srv = serve(hub, port=args.port)
    print(f"team hub running on port {args.port}")
    print(f"  dashboard (this PC): http://localhost:{args.port}/?key={shown}")
    print(f"  teammates:           http://<this PC's Tailscale/LAN address>:{args.port}/?key={shown}")
    print(f"  agents:              uv run agent.py --hub http://<address>:{args.port} --key {shown}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        hub.close()


if __name__ == "__main__":
    sys.exit(main())
