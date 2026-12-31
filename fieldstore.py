"""Hub side of the opponents' pit-stop predictor (stdlib only).

Every agent runs its own tracker (fieldwatch.py) and sends two kinds of messages:
  fev    each event its tracker logged, numbered per agent (seq): stored, never twice
  field  the current table every 2 s: only the newest one is kept
The hub keeps them per session (subsession x session number) and per agent ("source"), and
shows one source: the primary. It stays the primary while it keeps sending; when it goes quiet
for LIVE_S the hub picks another, preferring one that saw the green flag (it knows every car's
starting fuel), then the longest log.

FuelConfig is the fuel data the agents run on, edited on the dashboard: fuel/lap per track and
car model, tank sizes per car model (they don't change with the track), and the predictor's
settings. ``resolve(track)`` turns it into pitcore's config format for one track.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import unicodedata

from pitcore import evaluate, summarize

LIVE_S = 10.0              # a source without a table for this long is no longer live
SUMMARY_EVERY_S = 5.0      # accuracy tiles are recomputed at most this often


def _safe(s):
    return re.sub(r"[^A-Za-z0-9_-]", "", str(s))[:40] or "x"


class Source:
    """What one agent's tracker sent for one session."""

    def __init__(self, agent_id, name=None):
        self.agent_id = agent_id
        self.name = name
        self.events = []
        self.last_seq = 0
        self.field = None
        self.field_wall = 0.0
        self.cfg_version = None
        self.joined_late = None        # None until its tracker saw the green flag
        self.team_car = None           # car index of the team car

    def add(self, ev):
        self.events.append(ev)
        if ev.get("type") == "green":
            self.joined_late = bool(ev.get("joined_late"))

    def age(self, now):
        return round(now - self.field_wall, 1) if self.field_wall else None


class FieldSession:
    def __init__(self, sub, session_num, folder):
        self.sub, self.session_num = int(sub), int(session_num)
        self.key = f"{self.sub}_{self.session_num}"
        self.folder = folder
        self.sources: dict[str, Source] = {}
        self.primary_id = None
        self.updated = 0.0
        self.files = {}
        self._summary = (None, 0.0, None)          # (cache key, computed at, summary)
        self.first_meta = None                      # any source's: its track and cars, for known()

    # ---- input --------------------------------------------------------------
    def _source(self, aid, name=None):
        src = self.sources.get(aid)
        if src is None:
            src = self.sources[aid] = Source(aid, name)
        if name:
            src.name = name
        return src

    def ingest(self, m, now):
        aid = str(m.get("agent_id") or "")
        if not aid:
            return
        src = self._source(aid, m.get("from"))
        if m.get("car") is not None:
            src.team_car = m["car"]
        self.updated = now
        if m["type"] == "fev":
            seq, ev = m.get("seq"), m.get("ev")
            if not isinstance(seq, int) or not isinstance(ev, dict) or seq <= src.last_seq:
                return                                  # resent after a lost answer: already stored
            src.last_seq = seq
            self._add(src, ev)
            self._write(src, {"seq": seq, "from": src.name, "car": src.team_car, "ev": ev})
        elif isinstance(m.get("view"), dict):
            src.field, src.field_wall, src.cfg_version = m["view"], now, m.get("cfg_version")

    def _add(self, src, ev):
        src.add(ev)
        if self.first_meta is None and ev.get("type") == "meta":
            self.first_meta = ev

    def _write(self, src, rec):
        f = self.files.get(src.agent_id)
        if f is None:
            os.makedirs(self.folder, exist_ok=True)
            path = os.path.join(self.folder, f"{self.key}_{_safe(src.agent_id)}.jsonl")
            f = self.files[src.agent_id] = open(path, "a", encoding="utf-8")
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()

    def load(self, aid, path):
        src = self._source(aid)
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    seq, ev = int(rec["seq"]), rec["ev"]
                except (ValueError, KeyError, TypeError):
                    continue
                if seq <= src.last_seq or not isinstance(ev, dict):
                    continue
                src.last_seq = seq
                src.name = rec.get("from") or src.name
                if rec.get("car") is not None:
                    src.team_car = rec["car"]
                self._add(src, ev)
        self.updated = max(self.updated, os.path.getmtime(path))

    def close(self):
        for f in self.files.values():
            f.close()
        self.files.clear()

    # ---- output -------------------------------------------------------------
    def primary(self, now):
        cur = self.sources.get(self.primary_id)
        if cur is not None and cur.field_wall and now - cur.field_wall < LIVE_S:
            return cur
        live = [s for s in self.sources.values() if s.field_wall and now - s.field_wall < LIVE_S]
        pool = live or [s for s in self.sources.values() if s.events] or list(self.sources.values())
        if not pool:
            return None
        best = max(pool, key=lambda s: (s.joined_late is False, len(s.events), s.field_wall))
        self.primary_id = best.agent_id
        return best

    def events(self, now=None):
        p = self.primary(time.time() if now is None else now)
        return p.events if p else []

    def meta(self, now=None):
        return next((e for e in self.events(now) if e.get("type") == "meta"), None) or next(
            (e for s in self.sources.values() for e in s.events if e.get("type") == "meta"), {})

    def team_car(self, now=None):
        p = self.primary(time.time() if now is None else now)
        if p and p.team_car is not None:
            return p.team_car
        return next((c["car"] for c in self.meta(now).get("cars", []) if c.get("player")), None)

    def summary(self, now):
        p = self.primary(now)
        if p is None:
            return None
        key, at, val = self._summary
        ck = (p.agent_id, len(p.events))
        if key != ck and (key is None or key[0] != ck[0] or now - at >= SUMMARY_EVERY_S):
            val = summarize(evaluate(p.events))
            self._summary = (ck, now, val)
        return val

    def view(self, now):
        p = self.primary(now)
        if p is None:
            return None
        meta = self.meta(now)
        return {"session": self.key, "track": meta.get("track"), "session_type": meta.get("session_type"),
                "source": {"name": p.name, "agent_id": p.agent_id, "joined_late": p.joined_late,
                           "age": p.age(now), "live": bool(p.field_wall and now - p.field_wall < LIVE_S)},
                "field": p.field, "summary": self.summary(now), "events": len(p.events),
                "sources": [{"name": s.name, "agent_id": s.agent_id, "events": len(s.events), "age": s.age(now),
                             "joined_late": s.joined_late, "cfg_version": s.cfg_version,
                             "primary": s is p} for s in self.sources.values()],
                "updated": self.updated}

    def rivals(self, now, around=2):
        """Our class, `around` places ahead and behind, from the primary's current table."""
        p = self.primary(now)
        rows = (p.field or {}).get("rows") if p and p.field_wall and now - p.field_wall < LIVE_S else None
        me = next((r for r in rows or [] if r.get("player")), None)
        if not me or not me.get("class_pos"):
            return None
        mine = sorted((r for r in rows if r.get("class") == me.get("class") and r.get("class_pos")),
                      key=lambda r: r["class_pos"])
        i = mine.index(me)
        return [{k: r.get(k) for k in ("car", "label", "model", "class_pos", "pos", "progress", "state",
                                       "point", "earliest", "latest", "stops", "player")}
                for r in mine[max(0, i - around):i + around + 1]]


class FieldStore:
    """All sessions' field data, saved under <data>/field/."""

    NAME = re.compile(r"^(-?\d+)_(\d+)_([A-Za-z0-9_-]+)\.jsonl$")   # an offline session: minus

    def __init__(self, data_dir):
        self.folder = os.path.join(data_dir, "field")
        self.sessions: dict[str, FieldSession] = {}
        self.lineups = {}                  # agent_id -> (arrival, newest `cars` message): untracked sessions
        if os.path.isdir(self.folder):
            for name in sorted(os.listdir(self.folder)):
                m = self.NAME.match(name)
                if m:
                    self._session(m.group(1), m.group(2)).load(m.group(3), os.path.join(self.folder, name))

    def _session(self, sub, num):
        key = f"{int(sub)}_{int(num)}"
        s = self.sessions.get(key)
        if s is None:
            s = self.sessions[key] = FieldSession(sub, num, self.folder)
        return s

    def ingest(self, m, now):
        try:
            sess = self._session(m["sub"], m["session_num"])
        except (KeyError, TypeError, ValueError):
            return
        sess.ingest(m, now)

    def ingest_cars(self, m, now):
        aid = str(m.get("agent_id") or "")
        if aid and isinstance(m.get("cars"), list) and m.get("sub") is not None:
            self.lineups[aid] = (now, m)

    def lineup(self, now, recent_s, fresh_s=60.0):
        """The newest session an agent is in without predicting it (practice, qualifying): its
        track, cars and the agents in it, or None. Kept in memory only: it's resent every 10 s."""
        live = [(at, m) for at, m in self.lineups.values() if now - at < recent_s]
        if not live:
            return None
        at, m = max(live, key=lambda x: x[0])
        same = (m.get("sub"), m.get("session_num"))
        agents = [{"name": x.get("from"), "cfg_version": x.get("cfg_version"), "age": round(now - t, 1)}
                  for t, x in live if (x.get("sub"), x.get("session_num")) == same and now - t < fresh_s]
        return {"at": at, "key": f"{same[0]}_{same[1]}", "track": m.get("track"), "track_path": m.get("track_path"),
                "session_type": m.get("session_type"), "cars": m["cars"], "agents": agents}

    def known(self):
        """Every track and car model the agents have reported, in any session the hub has (the
        saved ones and the line-ups in memory): the fuel data editor offers them by exact name."""
        tracks, models = {}, {}
        metas = [s.first_meta for s in sorted(self.sessions.values(), key=lambda s: s.updated) if s.first_meta]
        for m in metas + [m for _, m in sorted(self.lineups.values(), key=lambda x: x[0])]:   # oldest first
            if m.get("track"):
                t = tracks.setdefault(m["track"].lower(), {"name": m["track"], "path": None})
                t["path"] = m.get("track_path") or t["path"]          # sent by agents since the catalog
            for c in m.get("cars") or []:
                n = c.get("car_name")
                if n:
                    old = models.pop(n.lower(), {})                   # re-inserted: the newest last
                    models[n.lower()] = {"name": n, "path": c.get("car_path") or old.get("path"),
                                         "class": c.get("class"), "color": c.get("class_color")}
        newest = {}                    # one car model per path, under the name the sim used last
        for m in models.values():
            if m["path"] in newest:
                m["aka"] = newest[m["path"]].get("aka", []) + [newest[m["path"]]["name"]]
            newest[m["path"] or m["name"].lower()] = m
        return {"tracks": sorted(tracks.values(), key=lambda t: t["name"].lower()),
                "models": sorted(newest.values(), key=lambda m: (str(m["class"]), m["name"].lower()))}

    def get(self, key=None, recent_s=None, now=None):
        """A session by key, else the most recently active one."""
        if key:
            return self.sessions.get(key)
        ss = self.recent(recent_s, now)
        return ss[0] if ss else None

    def recent(self, recent_s=None, now=None):
        now = time.time() if now is None else now
        ss = sorted(self.sessions.values(), key=lambda s: -s.updated)
        if recent_s is None:
            return ss
        return [s for s in ss if now - s.updated < recent_s] or ss[:1]

    def close(self):
        for s in self.sessions.values():
            s.close()


# ---------------------------------------------------------------------------
# fuel data
# ---------------------------------------------------------------------------
DEFAULT_SPEC = {
    "reserve_laps": (0, 5), "fill_rate_lps": (0.1, 20), "fallback_fill_rate_lps": (0.1, 20),
    "stall_overhead_s": (0, 30), "min_stop_s": (0, 60), "caution_fuel_factor": (0.05, 1.5),
    "start_fuel": "start_fuel", "formation_fuel_l": (0, 50), "formation_fuel_laps": (0, 5),
    "short_stop_s": (0, 120), "long_stop_s": (1, 1000), "early_fuel_frac": (0, 1),
    "final_stop_guess": ("middle", "latest"), "tire_change_s": (0, 120), "learn_weight": (0, 1),
    "learn_clamp": (0, 1), "learn_threshold": (0, 10), "practice": bool, "wet_fuel_factor": (0.5, 1.5),
}
MODEL_SPEC = {"tank_l": (1, 500), "usable_l": (1, 500), "fill_rate_lps": (0.1, 20)}
FPL_RANGE = (0.05, 50)
MAX_NAMES = 500


def _num(v, rng, where):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{where}: must be a number")
    lo, hi = rng
    if not lo <= v <= hi:
        raise ValueError(f"{where}: {v} is outside {lo}–{hi}")
    return float(v)


def _name(n, where):
    if not isinstance(n, str) or not n.strip() or len(n) > 200:
        raise ValueError(f"{where}: a name of 1–200 characters is needed")
    return n.strip()


def validate(doc):
    """The fuel data as the dashboard sends it -> a clean copy (unset values dropped), or ValueError."""
    if not isinstance(doc, dict):
        raise ValueError("fuel data: an object with defaults, models and tracks is needed")
    extra = set(doc) - {"defaults", "models", "tracks"}
    if extra:
        raise ValueError(f"fuel data: unknown key {sorted(extra)[0]!r} (allowed: defaults, models, tracks)")
    out = {"defaults": {}, "models": {}, "tracks": {}}
    for k, v in (doc.get("defaults") or {}).items():
        spec = DEFAULT_SPEC.get(k)
        if spec is None:
            raise ValueError(f"defaults.{k}: unknown setting")
        if v is None or v == "":
            continue
        if spec is bool:
            if not isinstance(v, bool):
                raise ValueError(f"defaults.{k}: must be true or false")
            out["defaults"][k] = v
        elif spec == "start_fuel":
            out["defaults"][k] = "full" if v == "full" else _num(v, (0, 500), f"defaults.{k}")
        elif isinstance(spec[0], str):
            if v not in spec:
                raise ValueError(f"defaults.{k}: one of {', '.join(spec)}")
            out["defaults"][k] = v
        else:
            out["defaults"][k] = _num(v, spec, f"defaults.{k}")
    models = doc.get("models") or {}
    if not isinstance(models, dict) or len(models) > MAX_NAMES:
        raise ValueError(f"models: an object of at most {MAX_NAMES} car models is needed")
    for name, m in models.items():
        name = _name(name, "models")
        if not isinstance(m, dict):
            raise ValueError(f"models.{name}: an object is needed")
        clean = {}
        for k, v in m.items():
            if k not in MODEL_SPEC:
                raise ValueError(f"models.{name}.{k}: unknown (allowed: {', '.join(MODEL_SPEC)})")
            if v is not None and v != "":
                clean[k] = _num(v, MODEL_SPEC[k], f"models.{name}.{k}")
        if clean:
            out["models"][name] = clean
    tracks = doc.get("tracks") or {}
    if not isinstance(tracks, dict) or len(tracks) > MAX_NAMES:
        raise ValueError(f"tracks: an object of at most {MAX_NAMES} tracks is needed")
    for track, cars in tracks.items():
        track = _name(track, "tracks")
        if not isinstance(cars, dict) or len(cars) > MAX_NAMES:
            raise ValueError(f"tracks.{track}: an object of car model -> fuel per lap is needed")
        clean = {}
        for name, v in cars.items():
            name = _name(name, f"tracks.{track}")
            if v is not None and v != "":
                clean[name] = _num(v, FPL_RANGE, f"tracks.{track}.{name} (fuel per lap)")
        if clean:
            out["tracks"][track] = clean
    return out


def _hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:12]


def fold(s):
    """A name for matching: no accents, no case, words only ('Huracán GT3 EVO' = 'huracan gt3 evo')."""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^0-9a-z]+", " ", s.casefold()).strip()


class Catalog:
    """iRacing's cars and track layouts (iracing_catalog.json, made by make_catalog.py): the
    picklists' names, and the key every entry of the fuel data is stored under: the path the sim
    reports (CarPath, WeekendInfo.TrackName). Names differ between iRacing's list and the sim
    (the list writes 'Huracán', the sim 'Huracan'; the list has typos), paths don't."""

    def __init__(self, path=None):
        data = {"cars": [], "tracks": [], "groups": [], "source": {}}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        self.data = data
        self.etag = '"' + _hash(data) + '"'
        self.cars = {c["path"]: c for c in data["cars"]}
        self.tracks = {t["path"]: t for t in data["tracks"]}
        self._car_names, self._track_names = {}, {}
        for c in sorted(data["cars"], key=lambda c: not c["legacy"]):    # current cars win
            self._car_names[fold(c["name"])] = c["path"]
            self._car_names.setdefault(fold(c["name"].replace("[Legacy] ", "")), c["path"])
        for t in sorted(data["tracks"], key=lambda t: not t["legacy"]):
            self._track_names[fold(t["name"])] = t["path"]

    def learn(self, models, tracks=()):
        """The sim's names of the car models the agents reported ([{name, path, aka}]): iRacing's
        list lags behind the sim (it says 'BMW M4 GT3' for the sim's 'BMW M4 GT3 EVO', same path,
        and lacks cars released since). The same for tracks ([{name, path}]): Paul Ricard was in the
        sim before it was on the list. True when a name was new."""
        new = False
        for t in tracks:
            if t.get("name") and t.get("path") and fold(t["name"]) not in self._track_names:
                self._track_names[fold(t["name"])] = t["path"]
                new = True
        for m in models:
            for name in [m.get("name")] + list(m.get("aka") or []):
                if name and m.get("path") and fold(name) not in self._car_names:   # iRacing's names win
                    self._car_names[fold(name)] = m["path"]
                    new = True
        return new

    def car_key(self, name):
        """A car's key: its path when the name (or path) is iRacing's or the sim's, else the name
        as given."""
        if name in self.cars:
            return name
        return self._car_names.get(fold(name)) or self._path_of(name, self.cars) or name

    def track_key(self, name):
        if name in self.tracks:
            return name
        return self._track_names.get(fold(name)) or self._path_of(name, self.tracks) or name

    @staticmethod
    def _path_of(name, entries):
        low = str(name).strip().lower()
        return low if low in entries else None

    def car_name(self, key):
        c = self.cars.get(key)
        return c["name"] if c else None

    def track_name(self, key):
        t = self.tracks.get(key)
        return t["name"] if t else None


def _lookup(d, name):
    if name in d:
        return d[name]
    low = {k.lower(): v for k, v in d.items()}
    return low.get(name.lower())


class FuelConfig:
    """<data>/fuel_config.json: {defaults, models: {car: {tank_l, ...}}, tracks: {track: {car: fpl}}}.

    Cars and tracks are stored under their key (Catalog.car_key/track_key: the sim's path when
    iRacing's list knows the name); older files with names are converted when loaded or saved."""

    def __init__(self, data_dir, catalog=None):
        self.path = os.path.join(data_dir, "fuel_config.json")
        self.catalog = catalog or Catalog()
        self.doc = {"defaults": {}, "models": {}, "tracks": {}}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.doc = self.canonical(validate(json.load(f)))

    @property
    def version(self):
        return _hash(self.doc)

    def canonical(self, doc):
        """Names -> keys. Two spellings of one car (a name and its path) are merged."""
        cat, out = self.catalog, {"defaults": doc["defaults"], "models": {}, "tracks": {}}
        for k, m in doc["models"].items():
            out["models"].setdefault(cat.car_key(k), {}).update(m)
        for t, cars in doc["tracks"].items():
            per = out["tracks"].setdefault(cat.track_key(t), {})
            for k, v in cars.items():
                per[cat.car_key(k)] = v
        return out

    def set(self, doc, base=None):
        """Replace the fuel data. base: the version the editor started from (None: don't check).
        Returns the new version; ValueError for bad data, LookupError if someone saved in between."""
        clean = self.canonical(validate(doc))
        if base is not None and base != self.version:
            raise LookupError("the fuel data was changed in the meantime: reload and try again")
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=1, sort_keys=True, ensure_ascii=False)
        os.replace(tmp, self.path)
        self.doc = clean
        return self.version

    def track_entry(self, track, path=None):
        """The key of a session's track in the fuel data: by the sim's path (agents since the
        catalog send it), else by its name (iRacing's or as stored, without accents or case)."""
        tracks, cat = self.doc["tracks"], self.catalog
        if path and path in tracks:
            return path
        want = {fold(x) for x in (path, track, cat.track_key(track) if track else None) if x}
        return next((k for k in tracks if fold(k) in want or fold(cat.track_name(k) or "") in want), None)

    def resolve(self, track, path=None, defaults=None):
        """pitcore's config for one track: every car model with a fuel/lap there, plus its tank.
        A car is listed under its key (the sim's CarPath) and under iRacing's name, so pitcore's
        lookup (CarScreenName, CarPath, short name) finds it either way. defaults: settings the
        hub adds (the wet factor measured on our car), part of the version."""
        key = self.track_entry(track, path) if track or path else None
        cars = {}
        for k, fpl in (self.doc["tracks"].get(key) or {}).items():
            entry = {"fuel_per_lap": fpl, **(_lookup(self.doc["models"], k) or {})}
            cars[k] = entry
            name = self.catalog.car_name(k)
            if name and name not in cars:
                cars[name] = entry
        cfg = {"defaults": {**self.doc["defaults"], **(defaults or {})}, "cars": cars}
        return _hash(cfg), cfg
