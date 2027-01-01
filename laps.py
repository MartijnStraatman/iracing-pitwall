"""Laps from iRacing telemetry files (.ibt), to compare two drivers' laps. Standard library only.

The dashboard reads an .ibt on the driver's own PC (an hour of driving is ~230 MB, so the file is
never uploaded whole) and sends the hub each complete lap on a grid of STEP metres of LapDist:

    {"driver", "driver_id", "car", "car_path", "track", "track_path", "track_id", "track_len_m",
     "sub", "session_num", "session_type", "start", "lap", "lap_time", "t_start", "off_s",
     "incidents", "file", "team", "step": 2,
     "ch": {"t": [s since the line], "v": [km/h], "thr": [%], "brk": [%], "gear", "steer": [deg],
            "ax": [g, long], "ay": [g, lat], "lat": [deg], "lon": [deg]}}

The agents send the same laps by themselves (ibt.py, ibtsync.py), each with "ibt": the id of its
file in the team's bucket (IbtFiles: <data>/ibt.json), and "rig": the setup it was driven on (ibtcar.py,
setups.py). A lap the hub has without that (added by hand, or from before) is completed when it comes.

LapStore keeps them in <data>/laps/<id>.json.gz plus index.json; compare(a, b) is what the
dashboard draws: the gap along the lap, the corners (where either lap brakes) with each
driver's brake point, apex, throttle and speeds, 50 m segments and both racing lines.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import threading
import time

import setups

STEP = 2.0                     # metres between grid points
COMPARE_V = 2                  # bump when compare() changes (part of its ETag)
# channel: (low, high, decimals, required)
CHANNELS = {"t": (0, 3600, 3, True), "v": (0, 500, 1, True), "thr": (0, 100, 1, True), "brk": (0, 100, 1, True),
            "gear": (-1, 12, 0, False), "steer": (-1800, 1800, 0, False), "ax": (-10, 10, 2, False),
            "ay": (-10, 10, 2, False), "lat": (-90, 90, 7, False), "lon": (-180, 180, 7, False)}
TEXT = ("driver", "car", "car_path", "track", "track_path", "session_type", "file", "team", "ibt")
INTS = ("driver_id", "track_id", "sub", "session_num", "start", "lap", "incidents")
FLOATS = ("track_len_m", "lap_time", "t_start", "off_s")
ID_RE = re.compile(r"^[0-9a-f]{16}$")


def _num(v, what):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValueError(f"{what}: not a number")
    return v


def validate(lap):
    """A lap as the dashboard sends it -> the lap as stored (meta cleaned up, channels rounded).
    ValueError says what's wrong."""
    if not isinstance(lap, dict):
        raise ValueError("send a lap")
    out = {}
    for k in TEXT:
        v = lap.get(k)
        if v is not None:
            if not isinstance(v, str):
                raise ValueError(f"{k}: not text")
            v = v.strip()[:120]
        out[k] = v or None
    for k in INTS:
        v = lap.get(k)
        out[k] = None if v is None else int(_num(v, k))
    for k in FLOATS:
        v = lap.get(k)
        out[k] = None if v is None else float(_num(v, k))
    for k in ("driver", "car", "track"):
        if not out[k]:
            raise ValueError(f"{k} is missing")
    if out["ibt"] is not None and not ID_RE.match(out["ibt"]):
        raise ValueError("ibt: not a file id")
    if not out["track_path"]:
        out["track_path"] = out["track"].lower()
    if out["lap"] is None or out["lap"] < 0:
        raise ValueError("lap is missing")
    if out["t_start"] is None:
        raise ValueError("t_start is missing")
    if out["lap_time"] is None or not 10 <= out["lap_time"] <= 3600:
        raise ValueError("lap_time out of range")
    L = out["track_len_m"]
    if L is None or not 200 <= L <= 30000:
        raise ValueError("track_len_m out of range")
    if lap.get("step", STEP) != STEP:
        raise ValueError(f"step must be {STEP}")
    ch = lap.get("ch")
    if not isinstance(ch, dict):
        raise ValueError("ch is missing")
    want = int(L // STEP) + 1
    chans, n = {}, None
    for k, (lo, hi, dec, req) in CHANNELS.items():
        arr = ch.get(k)
        if arr is None:
            if req:
                raise ValueError(f"channel {k} is missing")
            continue
        if not isinstance(arr, list):
            raise ValueError(f"channel {k}: not a list")
        if n is None:
            n = len(arr)
            if not 50 <= n <= 20000 or abs(n - want) > 1:
                raise ValueError(f"{n} points for a {L:.0f} m lap (want {want})")
        elif len(arr) != n:
            raise ValueError(f"channel {k}: {len(arr)} points, not {n}")
        vals = []
        for v in arr:
            v = _num(v, f"channel {k}")
            if not lo <= v <= hi:
                raise ValueError(f"channel {k}: {v} out of range")
            vals.append(int(round(v)) if dec == 0 else round(float(v), dec))
        chans[k] = vals
    if ("lat" in chans) != ("lon" in chans):
        raise ValueError("send lat and lon together")
    t = chans["t"]
    if t[0] > 5 or any(b < a for a, b in zip(t, t[1:])) or t[-1] > out["lap_time"] + 1:
        raise ValueError("channel t must run from the line to the lap time")
    out["step"] = STEP
    out["ch"] = chans
    if lap.get("rig") is not None:
        try:
            out["rig"] = _on_grid(setups.validate(lap["rig"]), chans)
        except ValueError:
            pass                               # the lap is worth keeping without it
    return out


def _on_grid(rig, ch):
    """A lap's "rig", without its driving data when that isn't on the grid of the lap's own channels, or those lack what
    it goes with (the sideways g)."""
    fits = rig.get("ch") and "ay" in ch and len(rig["ch"]["st"]) == len(ch["t"])
    return rig if fits else {k: v for k, v in rig.items() if k != "ch"}


def lap_id(m):
    key = f'{m.get("driver_id") or m["driver"]}|{m.get("sub")}|{m.get("session_num")}|{m.get("start")}|{m["lap"]}|{m["t_start"]:.1f}'
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def summary(m, lid):
    """What the index keeps of a lap (everything but the channels)."""
    s = {k: m.get(k) for k in TEXT + INTS + FLOATS}
    v = m["ch"]["v"]
    s.update(id=lid, top_speed=max(v) if v else None, line="lat" in m["ch"], points=len(v))
    if m.get("rig"):
        s.update(setups.summary(m["rig"]))
    return s


class LapStore:
    """Uploaded laps: <data>/laps/<id>.json.gz (the lap) and index.json (every lap's summary)."""

    MAX_LAPS = 4000
    MAX_BYTES = 500_000_000
    KEEP_BEST = 5                  # _make_room keeps each driver's fastest laps per track and car

    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, "laps")
        os.makedirs(self.dir, exist_ok=True)
        self.index_path = os.path.join(self.dir, "index.json")
        self.lock = threading.Lock()
        self.index = {}
        self._load()

    def _file(self, lid):
        return os.path.join(self.dir, f"{lid}.json.gz")

    def _load(self):
        files = {n[:-8] for n in os.listdir(self.dir) if n.endswith(".json.gz") and ID_RE.match(n[:-8])}
        try:
            with open(self.index_path, encoding="utf-8") as f:
                idx = json.load(f)
            if isinstance(idx, dict) and set(idx) == files:
                self.index = idx
                return
        except (OSError, ValueError):
            pass
        for lid in sorted(files):                  # no index, or it doesn't match the files: rebuild it
            try:
                with gzip.open(self._file(lid), "rt", encoding="utf-8") as f:
                    m = json.load(f)
                s = summary(m, lid)
                s["uploaded"] = m.get("uploaded") or os.path.getmtime(self._file(lid))
                s["bytes"] = os.path.getsize(self._file(lid))
                self.index[lid] = s
            except (OSError, ValueError, KeyError, TypeError):
                continue
        self._save_index()

    def _save_index(self):
        tmp = self.index_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.index, f, separators=(",", ":"))
        os.replace(tmp, self.index_path)

    @property
    def version(self):
        return hashlib.sha1("|".join(sorted(f"{lid}:{s.get('rig_v') or ''}{'d' if s.get('drive') else ''}" for lid, s in self.index.items())).encode()).hexdigest()[:12]

    def add(self, lap, now=None):
        """(id, True if new). ValueError if the lap isn't valid, OverflowError if the hub is full.
        A lap from an agent (one with its file in the bucket) first makes room, if it can (_make_room)."""
        m = validate(lap)
        lid = lap_id(m)
        with self.lock:
            if lid in self.index:
                if m.get("rig"):
                    self._complete(lid, m["rig"])
                return lid, False
            if self._full() and not (m.get("ibt") and self._make_room()):
                raise OverflowError("the hub is full of laps: delete old ones first")
            m["uploaded"] = now or time.time()
            self._write(lid, m)
        return lid, True

    def _write(self, lid, m):
        data = gzip.compress(json.dumps(m, separators=(",", ":")).encode("utf-8"), 6)
        tmp = self._file(lid) + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, self._file(lid))
        s = summary(m, lid)
        s.update(uploaded=m["uploaded"], bytes=len(data))
        self.index[lid] = s
        self._save_index()

    def _read(self, lid):
        try:
            with gzip.open(self._file(lid), "rt", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def rig_v(self, lid):
        """Which version of a lap's "rig" is here; 0: none, its setup isn't known."""
        with self.lock:
            return (self.index.get(lid) or {}).get("rig_v") or 0

    def _complete(self, lid, rig):
        """Put a lap's "rig" with a lap that's here (self.lock held); False if it says no more than what's there."""
        s = self.index[lid]
        says = lambda r: (r["v"], bool(r.get("ch")))       # the same version can lack the driving data: a hub from before it dropped that
        had = (s.get("rig_v") or 0, bool(s.get("drive")))
        m = self._read(lid) if says(rig) > had else None
        if m is None:
            return False
        rig = _on_grid(rig, m["ch"])
        if says(rig) <= had:
            return False
        m["rig"] = rig
        m.setdefault("uploaded", self.index[lid].get("uploaded") or time.time())
        self._write(lid, m)
        return True

    def complete(self, lap, rig):
        """(id, True if it was new) of the lap with these LAP_ID fields, now with its "rig"; None: no such
        lap (deleted: it stays deleted). ValueError if they aren't valid."""
        rig = setups.validate(rig)
        if not isinstance(lap, dict) or not isinstance(lap.get("driver"), str) or lap.get("lap") is None:
            raise ValueError("send the lap's driver, session, lap and start")
        m = {"driver": lap["driver"].strip()[:120], "t_start": float(_num(lap.get("t_start"), "t_start"))}
        for k in ("driver_id", "sub", "session_num", "start", "lap"):
            m[k] = None if lap.get(k) is None else int(_num(lap[k], k))
        lid = lap_id(m)
        with self.lock:
            return (lid, self._complete(lid, rig)) if lid in self.index else None

    def _full(self, laps=0, size=0):
        return (len(self.index) >= self.MAX_LAPS - laps
                or sum(s.get("bytes") or 0 for s in self.index.values()) >= self.MAX_BYTES - size)

    def _make_room(self):
        """Delete the oldest laps an agent sent (their file is in the bucket: they can be cut again)
        that aren't among the KEEP_BEST fastest of their driver, track and car, until 1 % is free.
        Laps added by hand stay. False if that doesn't free enough."""
        groups = {}
        for lid, s in self.index.items():
            groups.setdefault((s.get("driver_id") or s.get("driver"), s.get("track_path"), s.get("car_path")), []).append(lid)
        best = set()
        for ids in groups.values():
            best.update(sorted(ids, key=lambda i: self.index[i].get("lap_time") or 1e9)[:self.KEEP_BEST])
        spare = sorted((i for i, s in self.index.items() if s.get("ibt") and i not in best),
                       key=lambda i: self.index[i].get("uploaded") or 0)
        laps, size = max(1, self.MAX_LAPS // 100), self.MAX_BYTES // 100
        gone = False
        for lid in spare:
            if not self._full(laps, size):
                break
            del self.index[lid]
            try:
                os.remove(self._file(lid))
            except OSError:
                pass
            gone = True
        if gone:
            self._save_index()
        return not self._full()

    def list(self):
        with self.lock:
            return sorted(self.index.values(), key=lambda s: (s.get("track") or "", s.get("lap_time") or 0))

    def get(self, lid):
        if not isinstance(lid, str) or not ID_RE.match(lid):
            return None
        with self.lock:
            if lid not in self.index:
                return None
            m = self._read(lid)
        if m is None:
            return None
        m["id"] = lid
        return m

    def delete(self, lid):
        if not isinstance(lid, str) or not ID_RE.match(lid):
            return False
        with self.lock:
            if lid not in self.index:
                return False
            del self.index[lid]
            try:
                os.remove(self._file(lid))
            except OSError:
                pass
            self._save_index()
        return True


# ---- the .ibt files in the team's bucket ------------------------------------------------------------
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_IBT_BYTES = 5_000_000_000            # one PUT to S3 takes up to 5 GB (a 3-hour race is ~250 MB gzipped)


def _key_part(v, default="unknown"):
    """A part of a bucket key: lower case letters, digits and . _ - only."""
    s = re.sub(r"[^a-z0-9._-]+", "-", str(v if v is not None else "").lower()).strip("-.")
    return s[:60] or default


def _text(m, k, n=120):
    v = m.get(k)
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError(f"{k}: not text")
    return v.strip()[:n] or None


def _int(m, k, lo=0, hi=2 ** 62):
    v = m.get(k)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ValueError(f"{k}: not a whole number in range")
    return v


class IbtFiles:
    """The .ibt files the agents put in the team's bucket: <data>/ibt.json. An agent announces a
    file (announce: its key in the bucket, for which the hub signs an upload link, s3.py), uploads
    it gzipped, then says it's there (done); the page lists them and downloads one through a signed
    link. The id is the first 16 hex digits of the file's sha256, so a file is there once."""

    MAX_FILES = 20000

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "ibt.json")
        self.lock = threading.Lock()
        self.files = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                self.files = {k: v for k, v in d.items() if ID_RE.match(k) and isinstance(v, dict)}
        except (OSError, ValueError):
            pass

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.files, f, separators=(",", ":"))
        os.replace(tmp, self.path)

    @property
    def version(self):
        with self.lock:
            parts = sorted(f'{k}:{v.get("uploaded")}:{len(v.get("laps") or [])}' for k, v in self.files.items())
        return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]

    def announce(self, m, team_id, prefix="", now=None):
        """(the file's entry, True if it still has to be uploaded). ValueError if m isn't a file's
        description, OverflowError when the list is full."""
        if not isinstance(m, dict):
            raise ValueError("send the file's description")
        sha = m.get("sha256")
        if not isinstance(sha, str) or not SHA_RE.match(sha):
            raise ValueError("sha256: 64 hex digits")
        if m.get("id") != sha[:16]:
            raise ValueError("id: the first 16 digits of sha256")
        name = _text(m, "name", 200)
        if not name or not name.lower().endswith(".ibt") or "/" in name or "\\" in name:
            raise ValueError("name: the .ibt file's name")
        e = {"id": sha[:16], "sha256": sha, "name": name, "size": _int(m, "size", 1, MAX_IBT_BYTES),
             "raw_size": _int(m, "raw_size")}
        if e["size"] is None:
            raise ValueError("size: the gzipped file's bytes")
        for k in ("driver", "car", "car_path", "track", "track_path", "team"):
            e[k] = _text(m, k)
        for k in ("driver_id", "track_id", "sub", "start"):
            e[k] = _int(m, k, -2 ** 62)
        st = m.get("session_types") or []
        laps = m.get("laps") or []
        if (not isinstance(st, list) or len(st) > 20 or not all(isinstance(x, str) for x in st)
                or not isinstance(laps, list) or len(laps) > 5000
                or not all(isinstance(x, str) and ID_RE.match(x) for x in laps)):
            raise ValueError("session_types: a list of text, laps: a list of lap ids")
        e["session_types"] = [x[:40] for x in st]
        e["laps"] = laps
        now = now or time.time()
        with self.lock:
            old = self.files.get(e["id"])
            if old is not None:
                old["laps"] = sorted(set(old.get("laps") or []) | set(laps))
                self._save()
                if old.get("uploaded"):
                    return dict(old), False
                old["announced"] = now
                return dict(old), True
            if len(self.files) >= self.MAX_FILES:
                raise OverflowError("the hub's list of telemetry files is full")
            day = time.strftime("%Y-%m-%d", time.gmtime(e["start"] or now))
            who = e["driver_id"] if e["driver_id"] else e["driver"]
            e["key"] = prefix + "/".join((f"team-{int(team_id)}", _key_part(e["track_path"] or e["track"]), day,
                                          f"{_key_part(who)}-{e['start'] or 0}-{sha[:8]}.ibt.gz"))
            e["announced"], e["uploaded"] = now, None
            self.files[e["id"]] = e
            self._save()
            return dict(e), True

    def done(self, fid, now=None):
        """The agent's word that the file is in the bucket; its entry, or None if there's no such file."""
        with self.lock:
            e = self.files.get(fid) if isinstance(fid, str) else None
            if e is None:
                return None
            if not e.get("uploaded"):
                e["uploaded"] = now or time.time()
                self._save()
            return dict(e)

    def get(self, fid):
        with self.lock:
            e = self.files.get(fid) if isinstance(fid, str) else None
            return dict(e) if e else None

    def list(self):
        with self.lock:
            return sorted((dict(e) for e in self.files.values()),
                          key=lambda e: -(e.get("start") or e.get("announced") or 0))


# ---- comparing two laps ---------------------------------------------------------------------------
def brake_zones(v, thr, brk, on=5.0, off=2.0, min_peak=10.0, min_drop=5.0):
    """Brake zones of a lap (indices on the grid), as brakecoach finds them (olap_reader.brake_zones):
    from the brake going over `on` % until it's under `off` % with the throttle back on; the apex is
    the slowest point up to 80 m later. A dab that doesn't slow the car (min_drop km/h) isn't one."""
    zones, i, n = [], 0, len(v)
    while i < n:
        if brk[i] >= on:
            j = i
            while j < n and not (brk[j] < off and thr[j] > 8):
                j += 1
            hi = min(n, j + 40)
            k = min(range(i, hi), key=lambda x: v[x])
            if max(brk[i:max(j, i + 1)]) >= min_peak and v[i] - v[k] >= min_drop:
                zones.append({"start": i, "end": max(i, j - 1), "apex": k})
            i = j
        i += 1
    # off the brake and on it again before the apex (or towards the same apex) is still one corner
    merged = []
    for z in zones:
        m = merged[-1] if merged else None
        if m and (z["start"] <= m["apex"] + 5 or z["apex"] == m["apex"]):
            m["end"] = max(m["end"], z["end"])
            m["apex"] = min(range(m["start"], min(n, m["end"] + 41)), key=lambda x: v[x])
        else:
            merged.append(z)
    return merged


def _corner_zones(ref, other, near=25):
    """The corners of a comparison: the reference lap's brake zones, and the other lap's where the
    reference doesn't brake (a long corner one driver only lifts for; seen at Watkins Glen's Outer
    Loop). Zones that overlap, or start within `near` points (50 m) of the other's apex, are the
    same corner."""
    extra = [o for o in other
             if not any(o["start"] <= z["apex"] + near and z["start"] <= o["apex"] + near for z in ref)]
    return sorted(ref + extra, key=lambda z: z["start"])


def _brake_point(v, brk, w0, apex, rise=5.0):
    """Where the braking for this apex starts (None: no brake). A touch of the brake after the main
    braking is still the same braking, unless the car gained more than `rise` km/h in between."""
    start, j, top = None, apex, v[apex]          # top: the highest speed since the later braking
    while True:
        while j >= w0 and brk[j] < 5:
            top = max(top, v[j])
            j -= 1
        if j < w0 or (start is not None and top - v[j] > rise):
            return start
        while j - 1 >= w0 and brk[j - 1] >= 2:
            j -= 1
        start, top = j, v[j]
        j -= 1


def _corner(c, w0, w1, z, n, top_end):
    """One lap through one corner (window w0..w1, the reference's zone z): brake point, apex,
    full throttle, speeds (the top speed up to top_end: the next corner's brake point). Indices on
    the grid."""
    v, thr, brk = c["v"], c["thr"], c["brk"]
    end = min(w1, n)
    lo, hi = max(w0, z["start"] - 25), min(end - 1, z["apex"] + 25)       # +-50 m around the reference
    apex = min(range(lo, hi + 1), key=lambda x: v[x]) if hi >= lo else z["apex"]
    brake = _brake_point(v, brk, w0, apex)
    full = None
    for i in range(apex, end):
        if all(thr[k] >= 90 for k in range(i, min(end, i + 15))):         # and stays there 30 m
            full = i
            break
    ex = min(z["apex"] + 50, end - 1)                                       # 100 m after the apex
    return {"brake": brake, "brake_v": v[brake] if brake is not None else None,
            "peak": max(brk[brake:apex + 1]) if brake is not None else 0.0,
            "apex": apex, "apex_v": v[apex], "full": full, "exit_v": v[ex],
            "top_v": max(v[apex:top_end]) if top_end > apex else v[apex]}


def _reasons(a, b, step):
    """What lap A does differently from B in a corner, in plain words (only differences that count)."""
    out = []
    if a["brake"] is not None and b["brake"] is not None:
        dm = (a["brake"] - b["brake"]) * step
        if abs(dm) >= 5:
            out.append(f"brakes {abs(dm):.0f} m {'earlier' if dm < 0 else 'later'}")
        dv = a["brake_v"] - b["brake_v"]
        if abs(dv) >= 2:
            out.append(f"{abs(dv):.0f} km/h {'slower' if dv < 0 else 'faster'} into the braking")
    elif a["brake"] is None and b["brake"] is not None:
        out.append("doesn't brake")
    elif a["brake"] is not None and b["brake"] is None:
        out.append("brakes where the other doesn't")
    for k, where in (("apex_v", "at the apex"), (None, None), ("exit_v", "on exit"), ("top_v", "at the end of the straight")):
        if k is None:                          # full throttle, between the apex and the exit
            if a["full"] is not None and b["full"] is not None:
                dm = (a["full"] - b["full"]) * step
                if abs(dm) >= 10:
                    out.append(f"full throttle {abs(dm):.0f} m {'later' if dm > 0 else 'earlier'}")
            continue
        dv = a[k] - b[k]
        if abs(dv) >= 2:
            out.append(f"{abs(dv):.0f} km/h {'slower' if dv < 0 else 'faster'} {where}")
    return out


def _metres(lat, lon, lat0, lon0):
    R = 6378137.0
    k = math.cos(math.radians(lat0))
    return [[round(math.radians(lo - lon0) * R * k, 2), round(math.radians(la - lat0) * R, 2)]
            for la, lo in zip(lat, lon)]


def compare(a, b):
    """Lap A against lap B (both as LapStore.get returns them): what the dashboard draws."""
    if (a.get("track_path") or "").lower() != (b.get("track_path") or "").lower():
        raise ValueError("the laps are on different tracks")
    step = STEP
    A, B = a["ch"], b["ch"]
    n = min(len(A["t"]), len(B["t"]))
    L = max(min(a["track_len_m"], b["track_len_m"]), (n - 1) * step)
    # the gap along the lap (A's time minus B's: above 0 = A behind), at the line the lap times'
    gap = [round(A["t"][i] - B["t"][i], 3) for i in range(n)] + [round(a["lap_time"] - b["lap_time"], 3)]
    ref_is_a = a["lap_time"] < b["lap_time"]
    R, O = (A, B) if ref_is_a else (B, A)
    zones = _corner_zones(*(brake_zones(c["v"][:n], c["thr"][:n], c["brk"][:n]) for c in (R, O)))
    # each corner's window: from halfway along the straight before it to halfway along the one after,
    # so the corners' times add up to the gap at the line
    bounds = [0] + [(zones[k - 1]["apex"] + zones[k]["start"]) // 2 for k in range(1, len(zones))] + [n]
    corners = []
    for k, z in enumerate(zones):
        w0, w1 = bounds[k], bounds[k + 1]
        top_end = zones[k + 1]["start"] if k + 1 < len(zones) else n
        ca, cb = _corner(A, w0, w1, z, n, top_end), _corner(B, w0, w1, z, n, top_end)
        d = lambda i: None if i is None else round(i * step, 1)
        side = lambda c: {"brake_d": d(c["brake"]), "brake_v": c["brake_v"], "peak": c["peak"],
                          "apex_d": d(c["apex"]), "apex_v": c["apex_v"], "full_d": d(c["full"]),
                          "exit_v": c["exit_v"], "top_v": c["top_v"]}
        corners.append({"n": k + 1, "from_d": d(w0), "to_d": round(min(w1 * step, L), 1), "brake_d": d(z["start"]),
                        "apex_d": d(z["apex"]), "time": round(gap[w1] - gap[w0], 3),
                        "a": side(ca), "b": side(cb), "reasons": _reasons(ca, cb, step)})
    worst = [c["n"] for c in sorted(corners, key=lambda c: -c["time"]) if c["time"] >= 0.02][:3]
    segs = []
    for i0 in range(0, n, 25):                 # every 50 m: time won or lost, mean speed difference
        i1 = min(i0 + 25, n)
        dv = sum(A["v"][i] - B["v"][i] for i in range(i0, i1)) / max(1, i1 - i0)
        segs.append({"from_d": round(i0 * step, 1), "to_d": round(min(i1 * step, L), 1),
                     "time": round(gap[i1] - gap[i0], 3), "dv": round(dv, 1)})
    lines = None
    if "lat" in A and "lat" in B:
        lat0, lon0 = sum(B["lat"][:n]) / n, sum(B["lon"][:n]) / n
        lines = {"a": _metres(A["lat"][:n], A["lon"][:n], lat0, lon0),
                 "b": _metres(B["lat"][:n], B["lon"][:n], lat0, lon0)}
    keep = ("v", "thr", "brk", "ax", "gear")
    meta = lambda m: {k: m.get(k) for k in ("id",) + TEXT + INTS + FLOATS}
    return {"version": COMPARE_V, "step": step, "n": n, "len_m": round(L, 1), "ref": "a" if ref_is_a else "b",
            "a": meta(a), "b": meta(b), "gap": gap,
            "trace": {"a": {k: A[k][:n] for k in keep if k in A}, "b": {k: B[k][:n] for k in keep if k in B}},
            "top": {"a": max(A["v"][:n]), "b": max(B["v"][:n])},
            "corners": corners, "worst": worst, "segments": segs, "lines": lines}
