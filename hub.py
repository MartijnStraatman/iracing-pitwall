"""Team hub: collects what every teammate's agent sends and serves the team dashboard.

    uv run hub.py --key OURSECRET                # listens on port 8765

One teammate runs this (any PC that stays on during the race; the hub uses almost no CPU), or
a server (k8s/). Everyone's agent sends to it with an agent key, and everyone opens the dashboard
and logs in with their name and password (accounts.py; the first one sets the hub up with --key):
    http://<hub address>:8765/
Teammates who ask for it get notifications by email and web push (notify.py).

Laps and stops are also written to hub_data/ so a restarted hub picks up where it was, and so
are the opponents' pit-stop predictions the agents send (hub_data/field/) and the fuel data
edited on the dashboard (hub_data/fuel_config.json), and the laps uploaded from iRacing's
telemetry files to compare drivers (hub_data/laps/). Only the standard library is used.
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import json
import os
import re
import secrets
import statistics
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import coach
import planner
import season
import setups
from accounts import Accounts, Throttled
from advisor import MONTHLY, Claude, Reports, basis, facts
from board import TrackMaps, art_folders
from fieldreport import report_data
from fieldstore import Catalog, FieldStore, FuelConfig, fold
from laps import IbtFiles, LapStore, compare as compare_laps
from notify import CHANNELS, EVENTS, Mailer, Notifier, Pusher, check_subscription
from olap import MAX_FILE as MAX_GHOST, GhostStore
from s3 import Bucket
from teamcore import GONE_REJOIN_S, TeamCar, car_key, driver_stats

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 1_000_000
MAX_LAP_BODY = 4_000_000  # one lap from an .ibt (Compare laps): ~150 KB, a 25 km track's under 2 MB
IBT_PUT_S = 1800          # an agent's upload link to the bucket: it starts the upload within this
IBT_GET_S = 300           # a browser's download link
RECENT_S = 12 * 3600      # sessions shown on the dashboard: active in the last 12 hours
OVERLAY_S = 25            # the practice overlay asks every 10 s in the pits and the garage: heard of within this time, it's there now
AGENT_FILES = ("agent.py", "fieldwatch.py", "pitcore.py", "ibt.py", "ibtcar.py", "ibtsync.py")    # = agent.AGENT_FILES (in the image)
SESSION_COOKIE = "teamdash_session"
SESSION_MAX_AGE = 400 * 86400   # a browser stays logged in this long (browsers keep cookies 400 days at most)
STATIC = {   # served without a login: the service worker (web push), the app's manifest and icons (iPhone: Home Screen)
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/inter.woff2": ("inter.woff2", "font/woff2"),   # the dashboard's font (OFL)
}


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
        self.key = key                     # an agent key, when serve() makes this hub team 1 of its own
        self.data_dir = data_dir
        self.settings = settings or {}
        self.cars: dict[str, TeamCar] = {}
        self.lock = threading.Lock()
        self.files = {}
        os.makedirs(data_dir, exist_ok=True)
        self._load()
        self.field = FieldStore(data_dir)
        self.catalog = Catalog(os.path.join(HERE, "iracing_catalog.json"))
        known = self.field.known()
        self.catalog.learn(known["models"], self._tracks_seen(known))     # before the fuel data's names become keys
        self.fuel = FuelConfig(data_dir, self.catalog)
        self.maps = TrackMaps(data_dir)
        self.laps = LapStore(data_dir)
        self.shared = setups.SetupFiles(data_dir)      # the setup files (.sto) the team shares
        self.ibt = IbtFiles(data_dir)      # the .ibt files the agents put in the team's bucket
        self.plans = planner.PlanStore(data_dir)   # stint plans made before a race (planner.py)
        self.season = season.SeasonStore(data_dir)      # iRacing's schedule of our series, to plan from (season.py)
        self.reports = Reports(data_dir)   # what Claude wrote for the Coach page (advisor.py)
        self.coached = {}                  # the Coach page's latest analyses (coach_view)
        self.overlays = {}                 # user -> what their practice overlay has now (overlay_has)
        self.agent_version = agent_version()
        self.plan_nums = {}         # what the stint plans calculate with, until a lap or the plan changes
        self.followed = {}          # car key -> the stint plan followed in its race (follow)
        self.wet_sent = {}          # track entry -> the wet factor last sent (wet_factor)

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
            car.loaded()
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
            for c, v in zip(shown, views):
                v["stint_plan"] = self.follow(c, {**v["stats"], "laps": v["laps"]}, v["plan"], now)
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
        a lap: what, where and when, laps, stops, drivers, best lap, a race's result, and the key of
        its opponents' session (Field and Report) if the agents predicted one."""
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
                            "result": c.result(now), "field": fs.key if fs else None})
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
                    "rejoin": car.rejoin(None, now),          # where we'd come out of a stop (live races only)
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
            return driver_stats(list(self.cars.values()), kind if kind in ("all", "practice") else "race")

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
                # the version the agents get: with the wet factor our car measures, in the wet
                resolved = self._resolve(session["track"], session["track_path"])[0] if session["track"] else None
            known = self._learn()
            for m in known["models"]:
                m["key"] = self.catalog.car_key(m.get("path") or m["name"])
            names = {fold(t["name"]) for t in known["tracks"]}       # the season's tracks can be newer than iRacing's list
            known["tracks"] += [{"name": w["track"], "path": season.PATHS.get(w["track"])} for w in (self.season.doc or {}).get("weeks", ())
                                if fold(w["track"]) not in names]
            for t in known["tracks"]:
                t["key"] = self._track_key(t["name"], t.get("path"))
            return {"version": self.fuel.version, "doc": self.fuel.doc, "resolved_version": resolved,
                    "session": session, "known": known}

    def _track_key(self, name, path=None):
        """The key a session's track has (or gets) in the fuel data."""
        return self.fuel.track_entry(name, path) or path or (self.catalog.track_key(name) if name else None)

    def _tracks_seen(self, known):
        """The tracks the agents reported, by the sim's names: the predictor's sessions and our car's."""
        return known["tracks"] + [{"name": c.meta.get("track"), "path": c.meta.get("track_path")} for c in self.cars.values()]

    def _learn(self):
        """Teach the catalog the sim's car and track names the agents reported (with the lock held); fuel
        data saved under such a name before an agent reported it moves to the path."""
        known = self.field.known()
        if self.catalog.learn(known["models"], self._tracks_seen(known)) and self.fuel.canonical(self.fuel.doc) != self.fuel.doc:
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

    def lap_fuel(self, laps):
        """{lap id: litres at its start} for laps the team's car has on the hub too (the .ibt laps
        carry none): the same session, driver and lap number."""
        out = {}
        with self.lock:
            for s in laps:
                if not s.get("sub"):                       # offline: no session ID to find it by
                    continue
                head = f'{s["sub"]}_{s.get("session_num") or 0}_'
                for key, car in self.cars.items():
                    rec = car.laps.get(s["lap"]) if key.startswith(head) else None
                    if rec and (rec.get("driver") or "").lower() == s["driver"].lower() and rec.get("fuel_start"):
                        out[s["id"]] = rec["fuel_start"]
        return out

    def coach_view(self, me=None, ghosts=None, uid=None, **want):
        """The Coach page (coach.py): what can be picked, what is, the analysis and the driver's
        sessions. me: the user's iRacing name; ghosts, uid: their own lap files; want: track, car,
        driver, ref."""
        index = self.laps.list()
        opts = coach.options(index)
        files = ghosts.list(uid) if ghosts and uid is not None else []
        sel = coach.choose(opts, me, ghosts=files, **want)
        out = {"options": opts, "sel": sel, "ghosts": files, "analysis": None, "progress": [], "error": None}
        if sel is None:
            return out
        g = {"track_path": sel["track"], "car_path": sel["car"]}
        out["ghosts"] = [{**x, "fits": coach.fits(x, g)} for x in files]
        kind, _, val = sel["ref"].partition(":")
        mine = coach.pick(index, sel["track"], sel["car"], sel["driver"])
        other = coach.pick(index, sel["track"], sel["car"], val) if kind == "driver" else []
        out["mine"], out["known"] = coach.same(sel["driver"], me), any(coach.same(d["name"], me) for o in opts for d in o["drivers"])
        out["progress"] = coach.sessions(index, sel["track"], sel["car"], sel["driver"])
        fuel = self.lap_fuel(mine[:coach.TYPICAL] + other[:coach.TYPICAL])
        key = (coach.COACH_V, sel["ref"] if kind != "ghost" else f"{uid}|{sel['ref']}", tuple(s["id"] for s in mine),
               tuple(s["id"] for s in other), tuple(sorted(fuel.items())))
        with self.lock:
            a = self.coached.get(key)
        if a is None:
            try:
                load = lambda ss: [m for m in (self.laps.get(s["id"]) for s in ss) if m]
                ref = None if kind == "self" else load(other) if kind == "driver" else [x for x in (ghosts.get(uid, val),) if x]
                a = coach.analyze(load(mine), ref, kind, fuel)
            except ValueError as e:
                out["error"] = str(e)
                return out
            with self.lock:
                while len(self.coached) >= 16:
                    self.coached.pop(next(iter(self.coached)))
                self.coached[key] = a
        out["analysis"] = a
        return out

    def for_overlay(self, driver, track, car, chosen=None, ghosts=None, uid=None):
        """What the practice overlay (overlay.py) gets for a driver on a track in a car: (the Coach page's view, its ref). Against `chosen`
        as far as it's there; else by itself: their fastest teammate, or their own best corners when no corner stands out against that one;
        where nobody has laps yet their newest lap file of it. ref None: nothing to compare with."""
        ask = lambda ref: self.coach_view(None, ghosts, uid, track=track, car=car, driver=driver, ref=ref)
        view, there = ask(chosen), {"track_path": track, "car_path": car}
        g = coach.option(view["options"], track, car)
        if g is None:
            return view, next(("ghost:" + x["id"] for x in view["ghosts"] if coach.fits(x, there)), None)
        ref, a = coach.against(g, driver, chosen, view["ghosts"]), view["analysis"]
        if not coach.same(ref, chosen) and a and a["kind"] == "driver" and not a["worst"] and coach.same(view["sel"]["driver"], driver):
            return ask("self"), "self"
        return view, ref

    def overlay_has(self, uid, track, car, ref, own):
        """A user's practice overlay just got this comparison (own: with a key of their own)."""
        now, what = time.time(), (coach.key(track), coach.key(car), ref, own)
        with self.lock:
            old = self.overlays.get(uid)
            self.overlays[uid] = {"what": what, "since": old["since"] if old and old["what"] == what else now, "at": now}

    def overlay_state(self, uid, track, car, ref, now=None):
        """For the Coach page, about the user's practice overlay: has (when it got this comparison; None: it has another one or none),
        soon (it's here in the pits or the garage and asks for it any moment: it doesn't while they drive), own (it runs with their own
        key). None: not heard of since the hub started."""
        with self.lock:
            o = self.overlays.get(uid)
        if o is None:
            return None
        here = (coach.key(track), coach.key(car))
        has = round(o["since"]) if o["what"][:3] == (*here, ref) else None
        return {"has": has, "soon": has is None and o["what"][:2] == here and (now or time.time()) - o["at"] < OVERLAY_S, "own": o["what"][3]}

    # ---- setups -------------------------------------------------------------
    def setup_view(self, me=None, track=None, car=None, driver=None, a=None, b=None):
        """The Setups page (setups.py): what can be picked, the setups driven there by `driver` (None:
        everyone) and the sheet of one of them, a, with what's other on b beside it ("none": only a; else the last two). me: the
        user's iRacing name, for the track it starts with."""
        index = self.laps.list()
        opts = coach.options(index)
        sel = coach.choose(opts, me, track=track, car=car)
        if sel is None:
            return {"options": opts, "sel": None, "setups": [], "unknown": 0, "sheet": None}
        here = next(g for g in opts if g["track_path"] == sel["track"] and g["car_path"] == sel["car"])
        who = next((d["name"] for d in here["drivers"] if driver and coach.same(d["name"], driver)), None)
        found, unknown = setups.groups([s for s in index if coach.clean(s) and coach.same(s.get("track_path"), sel["track"])
                                        and coach.same(s.get("car_path"), sel["car"]) and (who is None or coach.same(s.get("driver"), who))], coach.NEAR)
        by = {g["id"]: g for g in found}
        a = a if a in by else next((i for i in by if i != b), None)
        b = None if b == "none" else b if b in by and b != a else next((i for i in by if i != a), None)
        garage = {i: ((self.laps.get(by[i]["lap"]) or {}).get("rig") or {}).get("setup") for i in (a, b) if i}
        if not garage.get(b):
            b = None                           # its lap was deleted just now
        out = {"options": opts, "sel": {"track": sel["track"], "car": sel["car"], "driver": who, "a": a, "b": b},
               "setups": found, "unknown": unknown, "sheet": None}
        if garage.get(a):
            last = setups.wheel(by[a], garage[a], by.get(b), garage.get(b))
            out["sheet"] = setups.sheet(garage[a], garage.get(b)) + ([last] if last else [])
        files = self.shared.list()
        for g in found:
            g["file"] = setups.file_of(g, files, sel["track"], sel["car"])
            del g["lap"], g["saved"]
        return out

    def setup_files(self, uid=None, owner=False):
        """The Setup files page: what the team shares, the newest first, each with what was driven on it (setups.driven) and `mine`: this
        user may delete it. `drove`: in which car and on which track each setup's name was driven last, to fill in when its file is shared;
        `names`: the cars and tracks of the laps, as some aren't on iRacing's list yet."""
        files, laps, drove, names = self.shared.list(), [s for s in self.laps.list() if coach.clean(s)], {}, {"cars": {}, "tracks": {}}
        on = setups.driven(files, laps)
        for s in sorted(laps, key=lambda s: s.get("start") or 0):
            car, track = self.catalog.car_key(s.get("car_path") or ""), self.catalog.track_key(s.get("track_path") or "")
            names["cars"][car], names["tracks"][track] = s.get("car"), s.get("track")
            if s.get("setup_name"):
                drove[s["setup_name"].casefold()] = [car, track]
        return {"files": [{**{k: v for k, v in f.items() if k != "uid"}, "mine": owner or (uid is not None and f["uid"] == uid), "driven": on.get(f["id"])}
                          for f in files], "drove": drove, "names": names}

    # ---- stint plans --------------------------------------------------------
    def season_view(self, now=None):
        """The season's races for the Stint plan page: each track's key, when the flag should be green
        (`green`), is that over, and the plan made for it. `error`: why there's no schedule."""
        now, s = time.time() if now is None else now, self.season
        out = {"url": season.URL, "read_at": s.read_at or None, "error": s.error, "series": None, "weeks": []}
        doc = s.doc                        # one and the same, also when a new one comes in meanwhile
        if doc is None:
            return out
        with self.lock:
            self._learn()
            after, races = self._green_after(doc["when"])
            plans = [(self._track_key(p["track"]), p["start"], p["id"]) for p in self.plans.list()]
            for w in doc["weeks"]:
                key = self._track_key(w["track"], season.PATHS.get(w["track"]))
                out["weeks"].append({"week": w["week"], "track": key, "track_name": w["track"], "minutes": w["minutes"], "starts": [
                    {"at": at, "green": at + after, "over": at + after <= now,
                     "plan": next((pid for track, start, pid in plans if track == key and 0 <= start - at <= 2 * season.GREEN_MAX_S), None)}
                    for at in w["starts"]]})
        return {**out, "series": doc["series"], "season": doc["season"], "green_after": after, "green_races": races}

    def next_race(self, now=None):
        """Our coming race, for Home: the first one we made a plan for, from the season or our own. Without any the
        season's next one, to pick a start from; a week whose race we planned and started is done, also with
        starts left. None: nothing ahead."""
        now = time.time() if now is None else now
        v, plans, found, used = self.season_view(now), self.plans.list(), [], set()
        green = {p["id"]: p["start"] for p in plans}      # as the plan has it: it can be moved
        for w in v["weeks"]:
            ours = [{**s, "green": green[s["plan"]]} for s in w["starts"] if s["plan"] in green]
            used |= {s["plan"] for s in ours}
            left = [s for s in ours or w["starts"] if s["green"] > now]
            if left:
                found.append({"track": w["track"], "track_name": w["track_name"], "minutes": w["minutes"], "at": left[0]["at"], "green": left[0]["green"],
                              "week": w["week"], "weeks": len(v["weeks"]), "series": v["series"], "starts": left, "plan": left[0]["plan"]})
        found += [{"track": p["track"], "track_name": p["track_name"], "minutes": p["minutes"], "at": None, "green": p["start"],
                   "week": None, "weeks": None, "series": None, "starts": [], "plan": p["id"]}
                  for p in plans if p["id"] not in used and p["start"] > now]
        if not found:
            return None
        race = min(found, key=lambda r: (r["plan"] is None, r["green"]))
        p = self.plan_view(race["plan"]) if race["plan"] else None
        if p is None:                            # deleted meanwhile
            return {**race, "plan": None}
        dry = p["dry"]
        return {**race, "minutes": p["doc"]["minutes"],
                "plan": {"id": p["id"], "car_name": p["doc"]["car_name"], "drivers": [d["name"] for d in p["doc"]["drivers"]],
                         "missing": dry.get("missing"), "laps": dry.get("laps"), "stops": dry.get("stops"), "finish": dry.get("finish"),
                         "stints": [{k: s[k] for k in ("driver", "from", "to")} for s in dry.get("stints", ())]}}

    def _green_after(self, when):
        """(seconds from a start on iRacing's schedule, when the session opens, to the green flag; how many of
        our races it's measured in): whole minutes, the middle one."""
        seen = []
        for c in self.cars.values():
            r = c.race or {}
            if (r.get("green_t") is None or not c.laps or min(c.laps) > 2          # an agent that joined later saw no start
                    or not str(c.meta.get("session_type") or "").lower().startswith("race")):
                continue
            green = c.race_wall - (c.race_t - r["green_t"])
            day = datetime.datetime.fromtimestamp(green, datetime.timezone.utc).date()
            seen += [green - at for at in season.starts(when, day) if 0 < green - at < season.GREEN_MAX_S]
        return (round(statistics.median(seen) / 60) * 60.0, len(seen)) if seen else (season.GREEN_S, 0)

    def plan_names(self):
        """Every driver the hub has seen in the team's car, most laps first: to pick from in a plan."""
        n = {}
        with self.lock:
            for c in self.cars.values():
                for l in c.laps.values():
                    if l.get("driver"):
                        n[l["driver"]] = n.get(l["driver"], 0) + 1
        return sorted(n, key=lambda d: (-n[d], d.lower()))

    def plan_view(self, pid):
        """A plan with its stints worked out for the dry and the wet, from what the hub knows now."""
        p = self.plans.get(pid)
        if p is None:
            return None
        doc, now = p["doc"], time.time()
        with self.lock:
            # while its race runs, the page keeps the plan as it was made; the Car page has what's left of it
            race = next((c for c in self._shown(now) if self._plan_for(c, now) == pid and c.freshness(now)["state"] != "ended"), None)
            nums = self._plan_numbers(pid, p["version"], doc, race)
            last = self.followed.get(race.key) if race is not None and doc["live"] else None
        live = {"car": race.key, "at": {c: last["at"] for c in planner.CONDITIONS} if last else None} if race is not None else None
        return {**p, "numbers": nums, "race": live, **{c: planner.schedule(doc, nums, c) for c in planner.CONDITIONS}}

    def _plan_same(self, doc, m):
        """Is a session (its meta) at the plan's track, in its car. A track iRacing's list lacks is only a
        name in a plan made before anyone drove there."""
        return ((self._track_key(m.get("track"), m.get("track_path")) == self._track_key(doc["track"])
                 or fold(m.get("track") or "") == fold(doc["track"]))
                and self.fuel.catalog.car_key(m.get("car_path") or m.get("car_name") or "") == doc["car"])

    def _plan_numbers(self, pid, version, doc, without=None):
        """The numbers a plan is worked out with (the lock held); without: leave this car's laps out,
        unless there'd be no lap time or fuel per lap for someone then (nobody practised here)."""
        cars = [c for c in self.cars.values() if c is not without]
        sig = (version, self.fuel.version, tuple((c.key, len(c.laps), len(c.stops), c.meta.get("track_path")) for c in cars))
        kept = self.plan_nums.get((pid, without is None))
        if kept and kept[0] == sig:
            return kept[1]
        nums = planner.numbers(cars, lambda m: self._plan_same(doc, m))
        model = self.fuel.doc["models"].get(doc["car"]) or {}
        nums = planner.fill_in(doc, nums, parse_fpl((self.fuel.doc["tracks"].get(self._track_key(doc["track"])) or {}).get(doc["car"])),
                               parse_fpl(model.get("usable_l") or model.get("tank_l")),
                               self.fuel.doc["defaults"].get("formation_fuel_laps"), self.settings.get("pit_loss_s", 55.0))
        if without is not None and any(x["dry"][k]["v"] is None for x in nums["drivers"].values() for k in ("lap", "fpl")):
            nums = self._plan_numbers(pid, version, doc)
            sig = None                                   # not kept: it changes with every lap of the race
        if len(self.plan_nums) > 2 * planner.MAX_PLANS:
            self.plan_nums.clear()
        self.plan_nums[pid, without is None] = (sig, nums)
        return nums

    def _plan_for(self, c, now):
        """The id of the plan made for this car's race: at its track, in its car, about now. None: none."""
        if not str(c.meta.get("session_type") or "").lower().startswith("race") or now - c.updated > planner.LIVE_AROUND:
            return None
        return next((pid for pid, p in self.plans.around(now) if self._plan_same(p["doc"], c.meta)), None)

    def follow(self, c, st, fuel_plan, now):
        """The stint plan in this car's race (the lock held): None without one or once it's over; {"live":
        False} when nobody switched it on; else what's left of it (planner.follow). While the car is in
        the pits it stays as it came in."""
        pid = self._plan_for(c, now)
        p = self.plans.get(pid) if pid and c.freshness(now)["state"] != "ended" else None
        if p is None:
            self.followed.pop(c.key, None)
            return None
        doc = p["doc"]
        head = {"id": pid, "name": doc["name"], "live": doc["live"]}
        if not doc["live"]:
            self.followed.pop(c.key, None)
            return head
        last = self.followed.get(c.key)
        if last and last["key"] != (pid, p["version"]):
            last = {**last, "prefer": {}}
        r, sstops = c.race or {}, c.stint_stops()
        racing = (r.get("state") or 0) >= 4
        # a swap ends the visit on the outgoing driver's PC while the car is still in its stall: the stop is
        # over once the car is off pit road, seen leaving it (else GONE_REJOIN_S after it left the world)
        in_pits = any(x.get("t_out") is None for x in c.stops) or racing and bool(r.get("on_pit_road")) or bool(
            sstops and sstops[-1].get("progress_out") is None and c.race_t - (sstops[-1].get("t_out") or 0) < GONE_REJOIN_S)
        if not in_pits and racing and r.get("our_prog") is None:
            return {**head, **(last["view"] if last else {})}
        if in_pits:
            return {**head, **last["view"], "in_pits": True} if last else {**head, "in_pits": True}
        cond = "wet" if planner.on_wets(c) else "dry"
        before = planner.schedule(doc, self._plan_numbers(pid, p["version"], doc, c), cond)
        order = [s["driver"] for s in before.get("stints") or []]
        view = planner.follow(doc, self._plan_numbers(pid, p["version"], doc), order, c, st, fuel_plan, last and last["prefer"])
        if view is None or "missing" in view:
            return {**head, **(view or {})}
        planned = (before.get("stints") or [])[view["at"]:view["at"] + 1]
        view["planned_last"] = planned[0]["last"] if planned else None
        self.followed[c.key] = {"key": (pid, p["version"]), "view": view, "at": view["at"],
                                "prefer": {s["n"] - 1: s["driver"] for s in view["stints"][1:]}}
        return {**head, **view}

    def set_fuel(self, doc, base=None):
        with self.lock:
            self._learn()
            return self.fuel.set(doc, base)

    def fuel_for(self, track, path=None):
        """(version, pitcore's config, how many car models have fuel data) for an agent's track.
        In the wet, with the wet factor our car measures (wet_factor)."""
        with self.lock:
            version, cfg, entry = self._resolve(track, path)
            return version, cfg, len(self.fuel.doc["tracks"].get(entry) or {})

    def _resolve(self, track, path):
        """(version, config, track entry) as the agents get it (self.lock held)."""
        entry = self.fuel.track_entry(track, path)
        version, cfg = self.fuel.resolve(track, path, self.wet_factor(track, path, entry))
        return version, cfg, entry

    def wet_factor(self, track, path, entry):
        """Our car's fuel per lap on wets in a session declared wet, relative to its own in the dry
        this session (else to its fuel data, as in a race that starts wet), as pitcore's
        wet_fuel_factor: in the wet, everyone's fuel data x that (Monza 2026-12-19: our car 0.93 of
        its fuel data, the field ~0.88 while it rained). Against our own dry laps, so what sets our
        car apart from its fuel data (a driver, damage) stays out of it. From the newest team car
        on the track with data < 10 min old; None (the fuel data's setting) while it has no such
        laps. A new value only when it moved by WET_STEP, so the agents don't get a new config
        every lap."""
        now = time.time()
        cars = [c for c in self.cars.values() if now - c.updated < 600 and _same_track(c.meta, track, path)]
        if not cars:
            return None
        c = max(cars, key=lambda x: x.updated)
        fpl = c.wet_fpl()
        if fpl is None:
            return None
        dry = c.dry_fpl()
        if dry is None:
            key = self.fuel.catalog.car_key(c.meta.get("car_path") or c.meta.get("car_name") or "")
            _, cfg = self.fuel.resolve(track, path)
            dry = parse_fpl((cfg["cars"].get(key) or cfg["cars"].get(c.meta.get("car_name")) or {}).get("fuel_per_lap"))
        if not dry:
            return None
        f = round(min(WET_MAX, max(WET_MIN, fpl / dry)), 2)
        last = self.wet_sent.get(entry)
        if last is not None and abs(f - last) < WET_STEP:
            f = last
        self.wet_sent[entry] = f
        return {"wet_fuel_factor": f, "wet_fuel_factor_from": "our car"}


WET_MIN, WET_MAX, WET_STEP = 0.7, 1.1, 0.02


def parse_fpl(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _same_track(meta, track, path):
    if path and meta.get("track_path"):
        return meta["track_path"] == path
    return bool(track) and meta.get("track") == track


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


class Teams:
    """Every team on this hub: the accounts (accounts.py) and one Hub per team, loaded when first
    used. Team 1 keeps its data in the data folder itself (where the hub kept it before teams, so
    an older hub still finds it); every other team in teams/<id>/."""

    def __init__(self, data_dir="hub_data", key=None, settings=None, first=None):
        os.makedirs(data_dir, exist_ok=True)
        self.data_dir, self.settings = data_dir, settings
        self.accounts = Accounts(os.path.join(data_dir, "accounts.db"))
        new = self.accounts.team(1) is None
        self.accounts.ensure_first_team(key)
        self.hubs = {1: first} if first is not None else {}
        self.season = first.season if first is not None else season.SeasonStore(data_dir)      # every team's (main starts it)
        self.lock = threading.Lock()
        self.notifier = None                # notify.Notifier, once started (main)
        self.bucket = None                  # s3.Bucket for the agents' .ibt files (main: from the environment)
        self.ghosts = GhostStore(data_dir)  # each user's own lap files (Coach page)
        self.claude = None                  # advisor.Claude for the Coach page's written advice (main: from the environment)
        self.ai_monthly = MONTHLY           # reports per team per month
        if new:                             # named after the iRacing team in its data, if any
            cars = sorted(self.hub(1).cars.values(), key=lambda c: -c.updated)
            name = next((c.meta.get("team") for c in cars if c.meta.get("team")), None)
            if name:
                try:
                    self.accounts.rename_team(1, name)
                except ValueError:
                    pass

    def hub(self, tid) -> Hub | None:
        with self.lock:
            h = self.hubs.get(tid)
            if h is None:
                t = self.accounts.team(tid)
                if t is None:
                    return None
                folder = os.path.join(self.data_dir, t["dir"]) if t["dir"] else self.data_dir
                h = self.hubs[tid] = Hub(None, folder, self.settings)
                h.season = self.season
            return h

    def close(self):
        if self.notifier:
            self.notifier.stop()
        self.season.stop()
        with self.lock:
            for h in self.hubs.values():
                h.close()
            self.hubs.clear()
        self.accounts.close()


@dataclass
class Who:
    """Whose request it is: the team's Hub, the team ({id, name, role}; role None for an agent key)
    and the user (None: an agent key; key_user is then the id of the member who made that key, None for a team's)."""
    hub: Hub
    team: dict
    user: dict | None
    key_user: int | None = None


def make_handler(teams: Teams):
    dashboard = os.path.join(HERE, "dashboard.html")
    acc = teams.accounts

    class Handler(BaseHTTPRequestHandler):
        server_version = "teamdash"

        def log_message(self, fmt, *args):     # quiet
            pass

        def _q(self):
            return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

        def _agent_key(self):
            return self.headers.get("X-Team-Key") or self._q().get("key")

        def _cookie(self, name):
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == name:
                    return v.strip()
            return None

        def _session_cookie(self, value, max_age):
            secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
            return f"{SESSION_COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

        def _me(self):
            """(user, login token) from the login cookie, or (None, None)."""
            tok = self._cookie(SESSION_COOKIE)
            user = acc.session(tok) if tok else None
            return (user, tok) if user else (None, None)

        def _who(self, login=False, write=False):
            """Whose request this is, or None once refused. An agent key (X-Team-Key header or ?key=:
            agents, scripts) is its team's. Else the login cookie: a user, in the team the X-Team
            header or ?team= names (one of theirs), else their first. login: a user only. write: a
            change, which on the cookie also needs the page's header (_not_a_page)."""
            tok = self._agent_key()
            if tok:
                if login:
                    self._json(403, {"error": "Log in for this: an agent key can't."})
                    return None
                k = acc.key(tok)
                if k is None:
                    self._json(401, {"error": "wrong or missing team key"})
                    return None
                return Who(teams.hub(k["team"]), {"id": k["team"], "role": None}, None, k["user"])
            user, _ = self._me()
            if user is None:
                self._json(401, {"error": "not logged in", "setup": acc.needs_setup()})
                return None
            if write and self._not_a_page():
                return None
            want, mine = self.headers.get("X-Team") or self._q().get("team"), acc.user_teams(user["id"])
            team = next((t for t in mine if str(t["id"]) == str(want)), None) if want else (mine[0] if mine else None)
            if team is None:
                self._json(403, {"error": "You're not in this team." if want else "You're not in a team yet.", "team": True})
                return None
            return Who(teams.hub(team["id"]), team, user)

        def _user_only(self, write=False):
            """(user, login token) for what needs a login but no team, or None once refused."""
            if self._agent_key():
                self._json(403, {"error": "Log in for this: an agent key can't."})
                return None
            user, tok = self._me()
            if user is None:
                self._json(401, {"error": "not logged in", "setup": acc.needs_setup()})
                return None
            if write and self._not_a_page():
                return None
            return user, tok

        def _owner(self, who):
            if who.team["role"] != "owner":
                self._json(403, {"error": "Only the team's owners can do that."})
                return False
            return True

        def _logged_in(self, uid, body=None):
            """Log this browser in as uid: a new login and its cookie."""
            return self._send(200, json.dumps(body or {"ok": True}),
                              headers={"Set-Cookie": self._session_cookie(acc.new_session(uid), SESSION_MAX_AGE)})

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

        def _view(self, name, view):
            """A page's view, or 304 when the browser has the same one."""
            return self._cached(f'"{name}-{hashlib.sha1(json.dumps(view, sort_keys=True).encode()).hexdigest()[:16]}"', lambda: view, gz=True)

        def _body(self, limit=MAX_BODY):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > limit:
                raise ValueError("bad size")
            return json.loads(self.rfile.read(n))

        def _args(self):
            """The JSON object sent (empty when nothing was), or None once answered 400."""
            if not int(self.headers.get("Content-Length") or 0):
                return {}
            try:
                body = self._body()
            except ValueError as e:
                self._json(400, {"error": str(e) if str(e) == "bad size" else "bad json"})
                return None
            if not isinstance(body, dict):
                self._json(400, {"error": "send a JSON object"})
                return None
            return body

        def _not_a_page(self):
            """Changes on the login cookie need the header the dashboard adds: a page on another site
            can't add it (the hub allows no CORS), though its requests would carry the cookie."""
            if self._agent_key() or self.headers.get("X-Teamdash") == "1":
                return False
            self._send(403, '{"error": "missing X-Teamdash header"}')
            return True

        def _accounts(self, fn):
            """Run an accounts change; its refusal becomes the answer."""
            try:
                return fn()
            except Throttled as e:
                return self._json(429, {"error": str(e)})
            except PermissionError as e:
                return self._json(403, {"error": str(e)})
            except LookupError as e:
                return self._json(404, {"error": str(e).strip("'\"")})
            except ValueError as e:
                return self._json(400, {"error": str(e)})

        def _team_view(self, who):
            """Account page: the team's members, its invites and agent keys (an owner sees every key,
            a member their own)."""
            tid, me, owner = who.team["id"], who.user["id"], who.team["role"] == "owner"
            keys = [{**k, "mine": k["user"] == me} for k in acc.keys(tid) if owner or k["user"] == me]
            return {"team": who.team, "members": acc.members(tid), "keys": keys,
                    "invites": acc.invites(tid) if owner else []}

        def _notify_view(self, who):
            """Account page, Notifications: what there is, what this user gets in this team and where."""
            n, uid = teams.notifier, who.user["id"]
            return {"events": [{"kind": k, "label": v[0], "about": v[1]} for k, v in EVENTS.items()],
                    "channels": list(CHANNELS), "mail": bool(n and n.mailer), "push_key": n.pusher.public_key if n and n.pusher else None,
                    "profile": acc.profile(uid), "subs": acc.subs(uid, who.team["id"]),
                    "devices": [{k: d[k] for k in ("id", "label", "created", "used")} for d in acc.push_subs(uid)],
                    "recent": n.recent(who.team["id"]) if n else []}

        def _ibt_post(self, path):
            """An agent's .ibt file: POST /api/ibt describes it and gets a link to upload it to the
            bucket (or have: true when it's there already), POST /api/ibt/<id>/done once it is."""
            who = self._who(write=True)
            if who is None:
                return None
            args = self._args()
            if args is None:
                return None
            if path != "/api/ibt":
                e = who.hub.ibt.done(path.split("/")[3])
                if e is None:
                    return self._send(404, '{"error": "no such file"}')
                return self._json(200, {"ok": True})
            if teams.bucket is None:
                return self._json(503, {"error": "this hub has no bucket set up for telemetry files"})
            try:
                e, todo = who.hub.ibt.announce(args, who.team["id"], teams.bucket.prefix)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except OverflowError as e:
                return self._json(507, {"error": str(e)})
            if not todo:
                return self._json(200, {"id": e["id"], "have": True})
            return self._json(200, {"id": e["id"], "key": e["key"], "url": teams.bucket.presign("PUT", e["key"], IBT_PUT_S)})

        def do_GET(self):
            url = urlparse(self.path)
            path, q = url.path, {k: v[0] for k, v in parse_qs(url.query).items()}
            if path in ("/", "/index.html"):
                with open(dashboard, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path in STATIC:
                name, ctype = STATIC[path]
                with open(os.path.join(HERE, "static", name), "rb") as f:
                    return self._send(200, f.read(), ctype)
            if path == "/api/health":
                return self._send(200, '{"ok": true}')
            if not path.startswith("/api/"):
                return self._send(404, '{"error": "not found"}')
            if path == "/api/me":                   # the dashboard: who's logged in, in which teams
                user, _ = self._me()
                if user is None:
                    return self._json(401, {"error": "not logged in", "setup": acc.needs_setup()})
                return self._json(200, {"user": user, "teams": acc.user_teams(user["id"])})
            if path == "/api/link":                 # an invite or reset link, before it's used
                link = acc.link(q.get("token"))
                if link is None:
                    return self._json(404, {"error": "This link has expired or was used already: ask for a new one."})
                return self._json(200, {k: link[k] for k in ("kind", "team_name", "user_name", "role", "expires")})
            if path == "/api/admin/teams":          # the hub's admin: every team
                me = self._user_only()
                if me is None:
                    return
                if not me[0]["admin"]:
                    return self._json(403, {"error": "Only the hub's admin can do that."})
                return self._json(200, {"teams": acc.teams()})
            who = self._who(login=path in ("/api/team", "/api/notify"))
            if who is None:
                return
            hub = who.hub
            if path == "/api/team":
                return self._json(200, self._team_view(who))
            if path == "/api/notify":
                return self._json(200, self._notify_view(who))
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
                return self._cached(f'"lap-{lap["id"]}-{(lap.get("rig") or {}).get("v", 0)}"', lambda: lap, gz=True)
            if path == "/api/coach":                # Coach page: this user's laps against another's; the practice overlay
                view, _ = self._coach(who, q)
                return self._view("coach", view)
            if path.startswith("/api/coach/ghosts/"):       # the overlay: its driver's own lap file, whole
                uid = who.user["id"] if who.user else who.key_user
                if uid is None:
                    return self._json(403, {"error": "A lap file needs its owner's own agent key, not the team's."})
                g = teams.ghosts.get(uid, path[len("/api/coach/ghosts/"):])
                if g is None:
                    return self._send(404, '{"error": "no such lap file"}')
                return self._cached(f'"ghost-{g["id"]}"', lambda: g, gz=True)
            if path == "/api/setup":                # Setups page: what each lap was driven on, and two side by side
                me = acc.profile(who.user["id"])["iracing"] or who.user["name"] if who.user else None
                view = hub.setup_view(me, **{k: q.get(k) or None for k in ("track", "car", "driver", "a", "b")})
                return self._view("setup", view)
            if path == "/api/setup/files":          # Setup files page: the team's own, to download
                return self._view("files", hub.setup_files(who.user["id"] if who.user else None, who.team["role"] == "owner"))
            if path.startswith("/api/setup/files/"):
                f = hub.shared.get(path[len("/api/setup/files/"):])
                if f is None:
                    return self._send(404, '{"error": "This setup file isn\'t on the hub any more."}')
                return self._send(200, f["data"], "application/octet-stream",
                                  {"Content-Disposition": setups.download_header(f["name"]), "X-Content-Type-Options": "nosniff"})
            if path == "/api/plans":                # Stint plan: every plan, the drivers to pick from, the season's races
                return self._json(200, {"plans": hub.plans.list(), "names": hub.plan_names(), "season": hub.season_view()})
            if path == "/api/next-race":            # Home: our coming race and its plan
                return self._json(200, {"race": hub.next_race()})
            if path.startswith("/api/plans/"):
                view = self._plan_json(who, path[len("/api/plans/"):])
                return self._json(200, view) if view else self._send(404, '{"error": "no such plan"}')
            if path == "/api/ibt":                  # Compare laps: the telemetry files in the bucket
                bucket = teams.bucket is not None
                return self._cached(f'"ibt-{hub.ibt.version}-{int(bucket)}"', lambda: {"files": hub.ibt.list(), "bucket": bucket})
            parts = path.split("/")
            if len(parts) == 5 and parts[2] == "ibt" and parts[4] == "download":
                e = hub.ibt.get(parts[3])
                if e is None or not e.get("uploaded"):
                    return self._send(404, '{"error": "no such file in the bucket"}')
                if teams.bucket is None:
                    return self._send(503, '{"error": "this hub has no bucket set up"}')
                name = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", e["name"]) + ".gz"
                url = teams.bucket.presign("GET", e["key"], IBT_GET_S,
                                           query={"response-content-disposition": f'attachment; filename="{name}"'})
                self.send_response(302)
                self.send_header("Location", url)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return None
            return self._send(404, '{"error": "not found"}')

        def do_POST(self):
            path = urlparse(self.path).path
            if not path.startswith("/api/"):
                return self._send(404, '{"error": "not found"}')
            if path in ("/api/login", "/api/logout", "/api/setup", "/api/link"):
                return None if self._not_a_page() else self._login(path)
            if path == "/api/ibt" or (path.startswith("/api/ibt/") and path.endswith("/done")):
                return self._ibt_post(path)
            if path in ("/api/coach/ghosts", "/api/coach/advice", "/api/coach/overlay"):
                return self._coach_post(path)
            if path == "/api/setup/files":
                return self._setup_file()
            if path == "/api/plans":
                return self._plan_save(None)
            if path.startswith("/api/plans/") and path.endswith("/live"):       # follow it in the race: {on}
                who = self._who(write=True)
                args = self._args() if who else None
                if args is None:
                    return
                pid = path[len("/api/plans/"):-len("/live")]
                if not isinstance(args.get("on"), bool):
                    return self._json(400, {"error": "on: true or false"})
                try:
                    who.hub.plans.set_live(pid, args["on"], who.user["name"] if who.user else None)
                except KeyError as e:
                    return self._json(404, {"error": e.args[0]})
                return self._json(200, self._plan_json(who, pid))
            if path == "/api/laps/rig":             # the setup of a lap that came without it (an agent, ibtsync.py)
                who = self._who(write=True)
                args = self._args() if who is not None else None
                if args is None:
                    return
                try:
                    done = who.hub.laps.complete(args.get("lap"), args.get("rig"))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                if done is None:
                    return self._json(404, {"error": "no such lap", "no_lap": True})
                return self._json(200, {"id": done[0], "new": done[1], "rig_v": who.hub.laps.rig_v(done[0])})
            if path in ("/api/push", "/api/laps"):
                who = self._who(write=True)
                if who is None:
                    return
                if path == "/api/push":
                    try:
                        body = self._body()
                    except ValueError as e:
                        return self._json(400, {"error": str(e) if str(e) == "bad size" else "bad json"})
                    who.hub.push(body.get("messages", []) if isinstance(body, dict) else [])
                    return self._json(200, {"ok": True, "agent_version": who.hub.agent_version})   # agents warn if theirs differs
                try:                                # one lap the dashboard read from an .ibt
                    body = self._body(MAX_LAP_BODY)
                except ValueError as e:
                    return self._json(400 if str(e) != "bad size" else 413, {"error": str(e) if str(e) == "bad size" else "bad json"})
                try:
                    lid, new = who.hub.laps.add(body.get("lap") if isinstance(body, dict) else None)
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except OverflowError as e:
                    return self._json(507, {"error": str(e)})
                v = who.hub.laps.rig_v(lid)
                return self._json(200, {"id": lid, "new": new, **({"rig": True, "rig_v": v} if v else {})})
            if path in ("/api/notify", "/api/notify/test"):
                who = self._who(login=True, write=True)
                if who is None:
                    return
                args = self._args()
                if args is None:
                    return
                return self._accounts(lambda: self._notify_post(path, who, args))
            if path in ("/api/password", "/api/admin/teams", "/api/notify/push"):
                me = self._user_only(write=True)
                if me is None:
                    return
                args = self._args()
                if args is None:
                    return
                return self._accounts(lambda: self._user_post(path, me, args))
            if path != "/api/team" and not path.startswith("/api/team/"):
                return self._send(404, '{"error": "not found"}')
            who = self._who(login=True, write=True)
            if who is None:
                return
            args = self._args()
            if args is None:
                return
            return self._accounts(lambda: self._account_post(path, who, args))

        def _plan_save(self, pid):
            """A new stint plan ({doc}) or a change to one ({doc, base}: the version it was made on);
            answers with the plan as it's worked out now."""
            who = self._who(write=True)
            if who is None:
                return None
            args = self._args()
            if args is None:
                return None
            try:
                pid, _ = who.hub.plans.put(args.get("doc"), pid, args.get("base"), who.user["name"] if who.user else None)
            except KeyError as e:
                return self._json(404, {"error": e.args[0]})
            except LookupError as e:
                return self._json(409, {"error": str(e)})
            except OverflowError as e:
                return self._json(507, {"error": str(e)})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, self._plan_json(who, pid))

        def _plan_json(self, who, pid):
            """The plan's view, with who gets the message before their stint (`told`: the plan's drivers who
            asked for it and can be reached)."""
            view = who.hub.plan_view(pid)
            if view and who.team:
                note = teams.notifier
                asked = [s["iracing"] or s["name"] for s in acc.subscribers(who.team["id"], "next_driver")
                         if note and (("email" in s["channels"] and s["email"] and note.mailer)
                                      or ("push" in s["channels"] and note.pusher and acc.push_subs(s["user"])))]
                view["told"] = [d["name"] for d in view["doc"]["drivers"] if any(planner.same_name(d["name"], a) for a in asked)]
            return view

        def _coach(self, who, q):
            """(what the Coach page shows, what Claude would write from or None). overlay: the practice overlay, unless a teammate's laps
            are shown while this user has laps there too: what it compares this user with here (ref; chosen on this page or by itself),
            whether it can have what's shown now, and what's known of it (Hub.overlay_state)."""
            want = {k: (q.get(k) or None) for k in ("track", "car", "driver", "ref")}
            if who.user is None:
                return self._for_overlay(who, want), None
            uid, tid = who.user["id"], who.team["id"]
            iracing = acc.profile(uid)["iracing"]
            me = iracing or who.user["name"]
            view = who.hub.coach_view(me, teams.ghosts, uid, **want)
            f = facts(view["analysis"]) if view["analysis"] else None
            view["advice"], view["overlay"] = self._reports(who).status(uid, view["sel"], basis(f)) if f else None, None
            if view["sel"]:
                s = view["sel"]
                g, chosen = coach.option(view["options"], s["track"], s["car"]), acc.in_car(uid, tid, s["track"], s["car"])
                if view["mine"] or not any(coach.same(d["name"], me) for d in g["drivers"]):
                    ref = who.hub.for_overlay(me, s["track"], s["car"], chosen, teams.ghosts, uid)[1]
                    view["overlay"] = {"ref": ref, "chosen": coach.same(ref, chosen), "can": coach.against(g, me, s["ref"], view["ghosts"]) == s["ref"],
                                       "named": bool(iracing) or view["known"], "key": any(k["user"] == uid for k in acc.keys(tid)),
                                       "seen": who.hub.overlay_state(uid, s["track"], s["car"], ref)}
            return view, f

        def _for_overlay(self, who, want):
            """The practice overlay asks, with the agent's key: against what its driver chose on the Coach page for this track and car
            (Hub.for_overlay), or against ?ref=. The member whose key it is, or with a team's key the one who drives under that name; their
            lap files only with their own key, as the whole team has the other. Never the written advice."""
            own, tid = who.key_user is not None, who.team["id"]
            files = (teams.ghosts, who.key_user) if own else (None, None)
            if want["ref"]:
                return {**who.hub.coach_view(None, *files, **want), "advice": None, "overlay": None}
            driver, track, car = (want[k] or "" for k in ("driver", "track", "car"))
            uid, note = who.key_user if own else acc.member_named(tid, driver), None
            chosen = acc.in_car(uid, tid, track, car) if uid is not None else None
            if chosen and chosen.startswith("ghost:") and not own:
                chosen, note = None, "Your lap file needs your own agent key, not the team's: see the Coach page."
            view, ref = who.hub.for_overlay(driver, track, car, chosen, *files)
            if ref and uid is not None:
                who.hub.overlay_has(uid, track, car, ref, own)
            return {**view, "advice": None, "overlay": {"ref": ref, "chosen": bool(ref) and coach.same(ref, chosen), "note": note}}

        def _reports(self, who):
            rep = who.hub.reports
            rep.writer, rep.monthly = teams.claude, teams.ai_monthly
            return rep

        def _coach_post(self, path):
            """The user's own lap file (its bytes, ?name=), what the practice overlay compares them with in the car ({track, car, ref}; ref
            null: it chooses itself), or have Claude write its advice."""
            who = self._who(login=True, write=True)
            if who is None:
                return None
            uid = who.user["id"]
            if path == "/api/coach/overlay":
                args = self._args()
                if args is None:
                    return None
                track, car, ref = (args.get(k) for k in ("track", "car", "ref"))
                if not isinstance(track, str) or not isinstance(car, str) or not isinstance(ref, (str, type(None))):
                    return self._json(400, {"error": "send {track, car, ref}"})
                me, g = acc.profile(uid)["iracing"] or who.user["name"], coach.option(coach.options(who.hub.laps.list()), track, car)
                if g is None or ref and not coach.same(coach.against(g, me, ref, teams.ghosts.list(uid)), ref):
                    return self._json(400, {"error": "That isn't on the hub any more: choose another one."})
                acc.set_in_car(uid, who.team["id"], track, car, ref)
                return self._json(200, {"ok": True})
            if path == "/api/coach/ghosts":
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n <= MAX_GHOST:
                    return self._json(413, {"error": "That's too big for a lap file (.olap or .blap)." if n else "send the file"})
                try:
                    gid, new = teams.ghosts.add(uid, self.rfile.read(n), self._q().get("name"))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except OverflowError as e:
                    return self._json(507, {"error": str(e)})
                g = {k: v for k, v in teams.ghosts.get(uid, gid).items() if k != "ch"}
                return self._json(200, {"ghost": g, "new": new})
            args = self._args()
            if args is None:
                return None
            view, f = self._coach(who, {k: v for k, v in args.items() if isinstance(v, str)})
            if f is None:
                return self._json(400, {"error": view["error"] or "There are no clean laps to write about."})
            try:
                self._reports(who).start(uid, view["sel"], f)
            except ValueError as e:
                return self._json(409 if teams.claude else 503, {"error": str(e)})
            except OverflowError as e:
                return self._json(429, {"error": str(e)})
            return self._json(202, {"ok": True})

        def _setup_file(self):
            """A setup file to share with the team: its bytes, with ?name=, car= and maybe track= and note=."""
            who = self._who(login=True, write=True)
            if who is None:
                return None
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= setups.MAX_FILE:
                return self._json(413 if n else 400, {"error": "That's too big for a setup file (.sto)." if n else "send the file"})
            q, cat = self._q(), who.hub.catalog
            try:
                f, new = who.hub.shared.add(self.rfile.read(n), q.get("name"), cat.car_key(q.get("car") or ""), cat.track_key(q.get("track") or ""),
                                            q.get("note"), who.user["name"], who.user["id"])
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except OverflowError as e:
                return self._json(507, {"error": str(e)})
            return self._json(200, {"id": f["id"], "name": f["name"], "new": new})

        def _login(self, path):
            """Logging in and out, setting up the first team, using an invite or reset link."""
            if path == "/api/logout":
                acc.logout(self._cookie(SESSION_COOKIE))
                return self._send(200, '{"ok": true}', headers={"Set-Cookie": self._session_cookie("", 0)})
            args = self._args()
            if args is None:
                return
            name, password = args.get("name"), args.get("password")

            def run():
                if path == "/api/login":
                    uid = acc.login(name, password)
                    if uid is None:
                        return self._json(401, {"error": "Wrong name or password."})
                    return self._logged_in(uid)
                if path == "/api/setup":
                    return self._logged_in(acc.claim(args.get("key"), name, password))
                return self._logged_in(acc.redeem(args.get("token"), name, password))
            return self._accounts(run)

        def _notify_post(self, path, who, args):
            uid, tid = who.user["id"], who.team["id"]
            if path == "/api/notify/test":
                n = teams.notifier
                if n is None:
                    return self._json(503, {"error": "Notifications are off on this hub."})
                err = n.test(tid, who.user, args.get("channel"))
                return self._json(400 if err else 200, {"error": err} if err else {"ok": True})
            prof = {k: args[k] for k in ("email", "iracing", "url") if k in args}
            if prof:
                acc.set_profile(uid, **prof)
            if "subs" in args:
                acc.set_subs(uid, tid, args["subs"], EVENTS, CHANNELS)
            return self._json(200, {"ok": True})

        def _user_post(self, path, me, args):
            user, tok = me
            if path == "/api/notify/push":          # this browser gets the user's web push
                endpoint, p256dh, auth = check_subscription(args.get("subscription"))
                return self._json(200, {"id": acc.push_add(user["id"], endpoint, p256dh, auth, args.get("label"))})
            if path == "/api/password":
                acc.change_password(user["id"], args.get("old"), args.get("new"), keep=tok)
                return self._json(200, {"ok": True})
            if not user["admin"]:                   # /api/admin/teams: a new team, and the link that makes its first owner
                return self._json(403, {"error": "Only the hub's admin can do that."})
            new = acc.create_team(args.get("name"))
            return self._json(200, {"id": new, "token": acc.new_link("invite", new, role="owner", by=user["id"])})

        def _account_post(self, path, who, args):
            tid, me = who.team["id"], who.user
            if path == "/api/team/keys":            # a new agent key: the member's own, or (owners) the team's
                team_wide = bool(args.get("team_wide"))
                if team_wide and not self._owner(who):
                    return None
                token = acc.new_key(tid, None if team_wide else me["id"], args.get("label") or f"{me['name']}'s PC")
                return self._json(200, {"token": token})
            if not self._owner(who):
                return None
            if path == "/api/team":
                acc.rename_team(tid, args.get("name"))
                return self._json(200, {"ok": True})
            if path == "/api/team/invites":
                role = args.get("role") or "member"
                return self._json(200, {"token": acc.new_link("invite", tid, role=role, by=me["id"])})
            parts = path.split("/")                 # /api/team/members/<id>[/reset]
            if len(parts) in (5, 6) and parts[3] == "members" and parts[4].isdigit():
                uid = int(parts[4])
                if acc.role(tid, uid) is None:
                    raise LookupError("not in this team")
                if len(parts) == 6 and parts[5] == "reset":
                    if not acc.may_reset(me["id"], uid):
                        raise PermissionError("They're also in a team you don't own: ask the hub's admin.")
                    return self._json(200, {"token": acc.new_link("reset", tid, uid, by=me["id"])})
                if len(parts) == 5:
                    acc.set_role(tid, uid, args.get("role"))
                    return self._json(200, {"ok": True})
            return self._send(404, '{"error": "not found"}')

        def do_DELETE(self):
            path = urlparse(self.path).path
            if path.startswith("/api/notify/push/") and path.rsplit("/", 1)[1].isdigit():
                me = self._user_only(write=True)
                if me is None:
                    return
                pid = int(path.rsplit("/", 1)[1])

                def forget():
                    acc.push_delete(me[0]["id"], pid)
                    return self._json(200, {"ok": True})
                return self._accounts(forget)
            if path.startswith("/api/coach/ghosts/"):
                who = self._who(login=True, write=True)
                if who is None:
                    return
                gid = path[len("/api/coach/ghosts/"):]
                if not teams.ghosts.delete(who.user["id"], gid):
                    return self._send(404, '{"error": "no such lap file"}')
                acc.forget_in_car(who.user["id"], "ghost:" + gid)
                return self._json(200, {"ok": True})
            if path.startswith("/api/setup/files/"):        # by who shared it, or an owner
                who = self._who(login=True, write=True)
                if who is None:
                    return
                fid = path[len("/api/setup/files/"):]
                f = next((x for x in who.hub.shared.list() if x["id"] == fid), None)
                if f is None:
                    return self._send(404, '{"error": "no such setup file"}')
                if f["uid"] != who.user["id"] and who.team["role"] != "owner":
                    return self._json(403, {"error": "Only who shared a setup file, or an owner of the team, can delete it."})
                who.hub.shared.delete(fid)
                return self._json(200, {"ok": True})
            if path.startswith("/api/plans/"):
                who = self._who(write=True)
                if who is None:
                    return
                if not who.hub.plans.delete(path[len("/api/plans/"):]):
                    return self._send(404, '{"error": "no such plan"}')
                return self._json(200, {"ok": True})
            if path.startswith("/api/laps/"):
                who = self._who(write=True)
                if who is None:
                    return
                if not who.hub.laps.delete(path[len("/api/laps/"):]):
                    return self._send(404, '{"error": "no such lap"}')
                return self._json(200, {"ok": True})
            parts = path.split("/")                 # /api/team/<what>/<id>
            if len(parts) != 5 or parts[2] != "team" or not parts[4].isdigit():
                return self._send(404, '{"error": "not found"}')
            who = self._who(login=True, write=True)
            if who is None:
                return
            what, n, tid, me = parts[3], int(parts[4]), who.team["id"], who.user["id"]

            def run():
                if what == "members":           # an owner takes someone out, or a member leaves
                    if n != me and not self._owner(who):
                        return None
                    acc.remove_member(tid, n)
                elif what == "keys":            # an owner any of the team's keys, a member their own
                    k = acc.key_info(tid, n)
                    if k is None:
                        raise LookupError("no such key")
                    if k["user"] != me and not self._owner(who):
                        return None
                    if k["hub"]:
                        raise PermissionError("That's the hub's --key: it changes with the hub's settings.")
                    acc.delete_key(tid, n)
                elif what == "invites":
                    if not self._owner(who):
                        return None
                    acc.delete_invite(tid, n)
                else:
                    return self._send(404, '{"error": "not found"}')
                return self._json(200, {"ok": True})
            return self._accounts(run)

        def do_PUT(self):
            if urlparse(self.path).path.startswith("/api/plans/"):
                return self._plan_save(urlparse(self.path).path[len("/api/plans/"):])
            if urlparse(self.path).path != "/api/fuel-config":
                return self._send(404, '{"error": "not found"}')
            who = self._who(write=True)
            if who is None:
                return
            try:
                body = self._body()
            except ValueError as e:
                return self._json(400, {"error": str(e) if str(e) == "bad size" else "bad json"})
            if not isinstance(body, dict) or "doc" not in body:
                return self._json(400, {"error": "send {\"doc\": {...}, \"base\": <version>}"})
            try:
                version = who.hub.set_fuel(body["doc"], body.get("base"))
            except LookupError as e:
                return self._json(409, {"error": str(e)})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"version": version})

    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    teams: Teams = None
    owns_teams = False           # made by serve() around one Hub: closes the accounts with the server

    def server_close(self):
        super().server_close()
        if self.owns_teams:
            self.teams.accounts.close()


def serve(target, host="0.0.0.0", port=8765):
    """target: the hub's Teams, or one Hub (as the tests and simulators make it), then team 1 of a
    hub in its folder, with its key as the hub's key."""
    own = not isinstance(target, Teams)
    teams = Teams(target.data_dir, target.key, target.settings, first=target) if own else target
    srv = _Server((host, port), make_handler(teams))
    srv.teams, srv.owns_teams = teams, own
    return srv


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key", default=os.environ.get("TEAMDASH_KEY"),
                    help="team 1's agent key, also what sets team 1 up in the dashboard; default: $TEAMDASH_KEY, "
                         "else the one from the last start, else a random one is made")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--data", default="hub_data", help="folder for the accounts and saved laps/stops")
    ap.add_argument("--reserve", type=float, default=0.3, help="fuel margin (laps) when boxing")
    ap.add_argument("--margin", type=float, default=1.0, help="extra laps of fuel on the final fill")
    ap.add_argument("--pit-loss", type=float, default=55.0,
                    help="seconds a stop costs, used until the first stop of the race is measured")
    ap.add_argument("--reset-link", metavar="NAME",
                    help="print a link that sets a new password for this user, and exit (nobody else can make one)")
    args = ap.parse_args()
    settings = {"reserve_laps": args.reserve, "finish_margin_laps": args.margin, "pit_loss_s": args.pit_loss}
    if args.reset_link:
        accounts = Accounts(os.path.join(args.data, "accounts.db"))
        user = accounts.user_by_name(args.reset_link)
        if user is None:
            print(f"no user {args.reset_link!r}")
            accounts.close()
            return 1
        print(f"open <hub address>/#reset={accounts.new_link('reset', uid=user['id'])} within 24 hours")
        accounts.close()
        return 0
    teams = Teams(args.data, args.key, settings)
    shown = "<team key>"                         # keep secrets out of logs
    if not teams.accounts.has_hub_key():         # a new hub without --key: one is made
        shown = secrets.token_urlsafe(8)
        teams.accounts.ensure_first_team(shown)
    teams.hub(1)                                 # load team 1 now
    mailer, pusher = Mailer.from_env(), Pusher.create(os.path.join(args.data, "vapid.pem"))
    teams.notifier = Notifier(teams, mailer, pusher).start()
    teams.season.start()                         # iRacing's schedule for the Stint plan page, once a day
    teams.bucket = Bucket.from_env()
    teams.claude = Claude.from_env()
    teams.ai_monthly = int(os.environ.get("TEAMDASH_AI_MONTHLY") or MONTHLY)
    srv = serve(teams, port=args.port)
    print(f"team hub running on port {args.port}: http://localhost:{args.port}/ (teammates: this PC's Tailscale/LAN address)")
    print(f"  notifications: email {'through ' + mailer.host if mailer else 'off (no TEAMDASH_SMTP_*)'}, "
          f"web push {'on' if pusher else 'off (no cryptography: uv run --group hub hub.py)'}")
    b = teams.bucket
    where = f"bucket {b.bucket} at {b.netloc}, under {b.prefix or '/'}" if b else "no bucket (no TEAMDASH_S3_*): the agents send only the laps"
    print(f"  telemetry files: {where}")
    print(f"  Coach page: {f'advice written by {teams.claude.model}, {teams.ai_monthly} reports a month per team' if teams.claude else 'calculated advice only (no ANTHROPIC_API_KEY, or no anthropic package)'}")
    if teams.accounts.needs_setup():
        print(f"  set up: open the dashboard and enter the team key {shown} with your name and a password;")
        print("  that account owns team 1 and is the hub's admin. Then invite your teammates from it.")
    print(f"  agents: uv run agent.py --hub http://<address>:{args.port} --key {shown}  (or each member's own key)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        teams.close()


if __name__ == "__main__":
    sys.exit(main())
