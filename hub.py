"""Team hub: collects what every teammate's agent sends and serves the team dashboard.

    uv run hub.py --key OURSECRET                # listens on port 8765

One teammate runs this (any PC that stays on during the race; the hub uses almost no CPU).
Everyone's agent sends to it, and everyone opens the dashboard:
    http://<hub address>:8765/?key=OURSECRET

Laps and stops are also written to hub_data/ so a restarted hub picks up where it was, and so
are the opponents' pit-stop predictions the agents send (hub_data/field/) and the fuel data
edited on the dashboard (hub_data/fuel_config.json), and the laps uploaded from iRacing's
telemetry files to compare drivers (hub_data/laps/). Only the standard library is used.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from board import TrackMaps, art_folders
from fieldreport import report_data
from fieldstore import Catalog, FieldStore, FuelConfig
from laps import LapStore, compare as compare_laps
from teamcore import TeamCar, car_key, driver_stats

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 1_000_000
MAX_LAP_BODY = 4_000_000  # one lap from an .ibt (Compare laps): ~150 KB, a 25 km track's under 2 MB
RECENT_S = 12 * 3600      # sessions shown on the dashboard: active in the last 12 hours
AGENT_FILES = ("agent.py", "fieldwatch.py", "pitcore.py")    # = agent.AGENT_FILES (in the ConfigMap)


def agent_version(folder=HERE):
    """The agent code this hub was deployed with, hashed as agent.code_version does; agents send
    theirs, so a PC that missed a `git pull` shows. None if the agent's files aren't here."""
    h = hashlib.sha256()
    try:
        for name in AGENT_FILES:
            with open(os.path.join(folder, name), "rb") as f:
                h.update(f.read().replace(b"\r\n", b"\n"))
    except OSError:
        return None
    return h.hexdigest()[:10]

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
        self.field = FieldStore(data_dir)
        self.catalog = Catalog(os.path.join(HERE, "iracing_catalog.json"))
        self.catalog.learn(self.field.known()["models"])     # before the fuel data's names become keys
        self.fuel = FuelConfig(data_dir, self.catalog)
        self.maps = TrackMaps(data_dir)
        self.laps = LapStore(data_dir)
        self.agent_version = agent_version()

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
                if not isinstance(m, dict):
                    continue
                if m.get("type") in ("fev", "field"):      # opponents' pit stops (fieldwatch.py)
                    self.field.ingest(m, now)
                    continue
                if m.get("type") == "cars":                # a session the agents don't predict
                    self.field.ingest_cars(m, now)
                    continue
                if m.get("type") == "trackmap":            # an outline an agent drew (Race tab)
                    self.maps.offer(m)
                    continue
                if m.get("type") not in ("snap", "lap", "pit", "olap"):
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
            self.field.close()

    def state(self, now=None, session=None):
        """The dashboard's sessions, newest first: active in the last RECENT_S, at most MAX_CARS,
        without the ones that ended without a lap (a test drive, also one that only drove into
        the pits: a stop alone is nothing to review). Older sessions are not shown: an empty
        list means the dashboard waits for the agents. `session`: one more, last, picked from
        the Sessions tab (any session on the hub)."""
        now = time.time() if now is None else now
        with self.lock:
            shown = self._shown(now)
            extra = self.cars.get(session) if session else None
            if extra is not None and extra not in shown:
                shown.append(extra)
            views = [c.view(now) for c in shown]
            for v in views:
                sub, num, _ = v["key"].split("_")
                fs = self.field.get(f"{sub}_{num}")
                v["rivals"] = fs.rivals(now) if fs else None
        return {"server_time": now, "agent_version": self.agent_version, "cars": views}

    def _shown(self, now):
        show = []
        for c in sorted(self.cars.values(), key=lambda c: -c.updated):
            if now - c.updated >= RECENT_S or len(show) == MAX_CARS:
                break
            if c.laps or c.freshness(now)["state"] != "ended":
                show.append(c)
        return show

    def sessions(self, now=None):
        """The Sessions tab: every session on the hub, newest first, but the ones that ended without
        a lap: what, where and when, laps, stops, drivers, best lap, and the key of its opponents'
        session (Field and Report) if the agents predicted one."""
        now = time.time() if now is None else now
        with self.lock:
            out, recent = [], self._shown(now)
            for c in sorted(self.cars.values(), key=lambda c: -c.updated):
                f = c.freshness(now)
                if not c.laps and f["state"] == "ended":
                    continue
                laps, m = c.lap_list(), c.meta
                drivers = []
                for lap in laps:
                    if lap.get("driver") and lap["driver"] not in drivers:
                        drivers.append(lap["driver"])
                sub, num, _ = c.key.split("_")
                fs = self.field.get(f"{sub}_{num}")
                out.append({"key": c.key, "session_type": m.get("session_type"), "track": m.get("track"),
                            "car": m.get("car_name"), "team": m.get("team"), "num": m.get("car_number"),
                            "when": c.race_wall or c.updated, "state": f["state"], "recent": c in recent,
                            "laps": len(laps), "stops": len(c.stops), "drivers": drivers, "best": TeamCar._best(laps),
                            "field": fs.key if fs else None})
        return {"server_time": now, "sessions": out}

    # ---- the Race tab and the Drivers tab ------------------------------------
    def race(self, session=None, now=None):
        """The leaderboard of a session (default: the one the Team car tab shows first) and its
        track outline's version; None if there's no session."""
        now = time.time() if now is None else now
        with self.lock:
            shown = self._shown(now)
            car = self.cars.get(session) if session else None
            # as the Team car tab: the newest session that hasn't ended, else the newest
            car = car or next((c for c in shown if c.freshness(now)["state"] != "ended"), shown[0] if shown else None)
            if car is None:
                return None
            us = int(car.key.split("_")[2])
            stype = car.meta.get("session_type")
            tm = self.maps.get(car.meta.get("track_path"), car.meta.get("track"))
            b = car.board
            folders = art_folders(car.meta.get("track_id"), car.meta.get("track_path"))
            sessions = [{"key": c.key, "session_type": c.meta.get("session_type"), "track": c.meta.get("track"),
                         "state": c.freshness(now)["state"]} for c in shown]
            return {"server_time": now, "session": car.key, "sessions": sessions, "meta": car.meta, "race": car.race,
                    "fresh": car.freshness(now), "us": us, "rows": b.rows(stype, us),
                    "board_age": round(now - b.pos_wall, 1) if b.pos_wall else None, "has_board": b.pos is not None,
                    "map": {"version": tm["version"], "track_path": tm.get("track_path") or car.meta.get("track_path"),
                            "len_m": tm["len_m"], "north": bool(tm.get("north"))} if tm else None,
                    # iRacing's own map: where it can be (the page loads it from iRacing's CDN)
                    "art": {"id": int(car.meta["track_id"]), "folders": folders} if folders else None}

    def track_map(self, path, name=None):
        with self.lock:
            return self.maps.get(path, name)

    def drivers(self, kind="race"):
        with self.lock:
            return driver_stats(list(self.cars.values()), "all" if kind == "all" else "race")

    # ---- opponents' pit stops ----------------------------------------------
    def field_state(self, session=None, now=None):
        now = time.time() if now is None else now
        with self.lock:
            sessions = self.field.recent(RECENT_S, now)
            sel = self.field.get(session) if session else (sessions[0] if sessions else None)
            listed = []
            for fs in sessions:
                meta = fs.meta(now)
                listed.append({"key": fs.key, "track": meta.get("track"), "session_type": meta.get("session_type"),
                               "updated": fs.updated})
            return {"server_time": now, "sessions": listed, "view": sel.view(now) if sel else None}

    def team_fuel(self, fs, now=None):
        """{lap: the team car's real fuel at the line} for a field session, from the team laps."""
        car = fs.team_car(now)
        tc = self.cars.get(f"{fs.sub}_{fs.session_num}_{car}") if car is not None else None
        if tc is None:
            return {}
        return {int(n): rec["fuel_end"] for n, rec in tc.laps.items()
                if rec.get("fuel_end") is not None and not rec.get("partial")}

    def field_report(self, session=None, now=None):
        """(etag, report data) of a session, or (None, None)."""
        now = time.time() if now is None else now
        with self.lock:
            fs = self.field.get(session, RECENT_S, now)
            if fs is None:
                return None, None
            src = fs.primary(now)
            events = list(src.events) if src else []
            team = self.team_fuel(fs, now)
        etag = f'"{fs.key}-{src.agent_id if src else "-"}-{len(events)}-{len(team)}"'
        return etag, lambda: {"session": fs.key, "source": src.name if src else None, **report_data(events, team)}

    def field_events(self, session=None, now=None):
        with self.lock:
            fs = self.field.get(session, RECENT_S, now)
            return (fs.key, list(fs.events(now))) if fs else (None, None)

    def fuel_doc(self, now=None):
        """The whole fuel data for the dashboard's editor, with the current session's car models."""
        now = time.time() if now is None else now
        with self.lock:
            fs = self.field.get(None, RECENT_S, now)
            if fs is not None and now - fs.updated >= RECENT_S:
                fs = None                                  # an old race is no current session
            lu = self.field.lineup(now, RECENT_S)
            session = None
            if lu and (fs is None or lu["at"] > fs.updated):      # e.g. practice before the race
                session = {"key": lu["key"], "track": lu["track"], "track_path": lu.get("track_path"),
                           "session_type": lu["session_type"], "models": lu["cars"], "agents": lu["agents"]}
            elif fs:
                meta = fs.meta(now)
                session = {"key": fs.key, "track": meta.get("track"), "track_path": meta.get("track_path"),
                           "session_type": meta.get("session_type"), "models": meta.get("cars", []),
                           "agents": [{"name": s.name, "cfg_version": s.cfg_version, "age": s.age(now)}
                                      for s in fs.sources.values() if s.field_wall]}
            resolved = None
            if session:
                session["models"] = car_models(session["models"], self.catalog)
                session["track_key"] = self._track_key(session["track"], session["track_path"])
                resolved = self.fuel.resolve(session["track"], session["track_path"])[0] if session["track"] else None
            known = self._learn()
            for m in known["models"]:
                m["key"] = self.catalog.car_key(m.get("path") or m["name"])
            for t in known["tracks"]:
                t["key"] = self._track_key(t["name"], t.get("path"))
            return {"version": self.fuel.version, "doc": self.fuel.doc, "resolved_version": resolved,
                    "session": session, "known": known}

    def _track_key(self, name, path=None):
        """The key a session's track has (or gets) in the fuel data."""
        return self.fuel.track_entry(name, path) or path or (self.catalog.track_key(name) if name else None)

    def _learn(self):
        """Teach the catalog the sim's car names the agents reported (with the lock held); fuel data
        saved under such a name before an agent reported it moves to the car's path."""
        known = self.field.known()
        if self.catalog.learn(known["models"]) and self.fuel.canonical(self.fuel.doc) != self.fuel.doc:
            self.fuel.set(self.fuel.doc)
        return known

    def lap_compare(self, a, b):
        """Lap a against lap b (Compare laps), with where iRacing's map of the track can be;
        None if either is gone. ValueError for laps on different tracks."""
        la, lb = self.laps.get(a), self.laps.get(b)
        if la is None or lb is None:
            return None
        out = compare_laps(la, lb)
        folders = art_folders(lb.get("track_id"), lb.get("track_path"))
        out["art"] = {"id": int(lb["track_id"]), "folders": folders} if folders else None
        return out

    def set_fuel(self, doc, base=None):
        with self.lock:
            self._learn()
            return self.fuel.set(doc, base)

    def fuel_for(self, track, path=None):
        """(version, pitcore's config, how many car models have fuel data) for an agent's track."""
        with self.lock:
            version, cfg = self.fuel.resolve(track, path)
            entry = self.fuel.track_entry(track, path)
            return version, cfg, len(self.fuel.doc["tracks"].get(entry) or {})


def car_models(cars, catalog):
    """A session's cars ([{car_name, car_path, class, class_color, player}]) per car model, for the
    fuel data editor; key: the car's key in the fuel data."""
    models = {}
    for c in cars:
        name = c.get("car_name") or "?"
        m = models.setdefault(name, {"name": name, "key": catalog.car_key(c.get("car_path") or name),
                                     "class": c.get("class"), "color": c.get("class_color"), "cars": 0, "player": False})
        m["cars"] += 1
        m["player"] = m["player"] or bool(c.get("player"))
    return sorted(models.values(), key=lambda m: (str(m["class"]), m["name"]))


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

        def _send(self, code, body, ctype="application/json", headers=None, gz=False):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            gz = gz and len(data) > 20000 and "gzip" in (self.headers.get("Accept-Encoding") or "")
            if gz:                              # laps: a few hundred KB of numbers
                data = gzip.compress(data, 5)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code, obj, etag=None, gz=False):
            return self._send(code, json.dumps(obj, separators=(",", ":")) if gz else json.dumps(obj),
                              headers={"ETag": etag} if etag else None, gz=gz)

        def _cached(self, etag, make, gz=False):
            """304 when the client already has this version, else the JSON that make() returns."""
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return None
            return self._json(200, make(), etag, gz)

        def _body(self, limit=MAX_BODY):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > limit:
                raise ValueError("bad size")
            return json.loads(self.rfile.read(n))

        def do_GET(self):
            url = urlparse(self.path)
            path, q = url.path, {k: v[0] for k, v in parse_qs(url.query).items()}
            if path in ("/", "/index.html"):
                with open(dashboard, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/health":
                return self._send(200, '{"ok": true}')
            if not path.startswith("/api/"):
                return self._send(404, '{"error": "not found"}')
            if not self._authorized():
                return self._send(401, '{"error": "wrong or missing team key"}')
            if path == "/api/state":
                return self._json(200, hub.state(session=q.get("session")))
            if path == "/api/sessions":
                return self._json(200, hub.sessions())
            if path == "/api/field":
                return self._json(200, hub.field_state(q.get("session")))
            if path == "/api/field/report":
                etag, make = hub.field_report(q.get("session"))
                if etag is None:
                    return self._send(404, '{"error": "no field data for this session"}')
                return self._cached(etag, make)
            if path == "/api/field/events":
                key, events = hub.field_events(q.get("session"))
                if key is None:
                    return self._send(404, '{"error": "no field data for this session"}')
                body = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events)
                return self._send(200, body, "application/x-ndjson; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="events_{key}.jsonl"'})
            if path == "/api/fuel-config":
                if "track" in q:                    # an agent: pitcore's config for its track
                    version, cfg, n = hub.fuel_for(q["track"], q.get("path"))
                    return self._cached(f'"{version}"', lambda: {"version": version, "config": cfg, "models": n})
                return self._json(200, hub.fuel_doc())
            if path == "/api/race":
                data = hub.race(q.get("session"))
                return self._json(200, data or {"session": None, "rows": []})
            if path == "/api/trackmap":
                tm = hub.track_map(q.get("path"), q.get("track"))
                if tm is None:
                    return self._send(404, '{"error": "no outline for this track yet"}')
                return self._cached(f'"{tm["version"]}"', lambda: tm)
            if path == "/api/drivers":
                return self._json(200, hub.drivers(q.get("kind", "race")))
            if path == "/api/catalog":              # iRacing's cars and tracks, for the picklists
                return self._cached(hub.catalog.etag, lambda: hub.catalog.data)
            if path == "/api/laps":                 # Compare laps: every uploaded lap
                return self._cached(f'"laps-{hub.laps.version}"', lambda: {"laps": hub.laps.list()})
            if path == "/api/laps/compare":
                a, b = q.get("a"), q.get("b")
                try:
                    out = hub.lap_compare(a, b)
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                if out is None:
                    return self._send(404, '{"error": "no such lap"}')
                return self._cached(f'"cmp-{out["version"]}-{a}-{b}"', lambda: out, gz=True)
            if path.startswith("/api/laps/"):
                lap = hub.laps.get(path[len("/api/laps/"):])
                if lap is None:
                    return self._send(404, '{"error": "no such lap"}')
                return self._cached(f'"lap-{lap["id"]}"', lambda: lap, gz=True)
            return self._send(404, '{"error": "not found"}')

        def do_POST(self):
            path = urlparse(self.path).path
            if path not in ("/api/push", "/api/laps"):
                return self._send(404, '{"error": "not found"}')
            if not self._authorized():
                return self._send(401, '{"error": "wrong or missing team key"}')
            if path == "/api/laps":                 # one lap the dashboard read from an .ibt
                try:
                    body = self._body(MAX_LAP_BODY)
                except ValueError as e:
                    return self._json(400 if str(e) != "bad size" else 413, {"error": str(e) if str(e) == "bad size" else "bad json"})
                try:
                    lid, new = hub.laps.add(body.get("lap") if isinstance(body, dict) else None)
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except OverflowError as e:
                    return self._json(507, {"error": str(e)})
                return self._json(200, {"id": lid, "new": new})
            try:
                body = self._body()
            except ValueError as e:
                return self._json(400, {"error": str(e) if str(e) == "bad size" else "bad json"})
            hub.push(body.get("messages", []) if isinstance(body, dict) else [])
            return self._json(200, {"ok": True, "agent_version": hub.agent_version})   # agents warn if theirs differs

        def do_DELETE(self):
            path = urlparse(self.path).path
            if not path.startswith("/api/laps/"):
                return self._send(404, '{"error": "not found"}')
            if not self._authorized():
                return self._send(401, '{"error": "wrong or missing team key"}')
            if not hub.laps.delete(path[len("/api/laps/"):]):
                return self._send(404, '{"error": "no such lap"}')
            return self._json(200, {"ok": True})

        def do_PUT(self):
            if urlparse(self.path).path != "/api/fuel-config":
                return self._send(404, '{"error": "not found"}')
            if not self._authorized():
                return self._send(401, '{"error": "wrong or missing team key"}')
            try:
                body = self._body()
            except ValueError as e:
                return self._json(400, {"error": str(e) if str(e) == "bad size" else "bad json"})
            if not isinstance(body, dict) or "doc" not in body:
                return self._json(400, {"error": "send {\"doc\": {...}, \"base\": <version>}"})
            try:
                version = hub.set_fuel(body["doc"], body.get("base"))
            except LookupError as e:
                return self._json(409, {"error": str(e)})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"version": version})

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
