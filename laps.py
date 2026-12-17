"""Laps from iRacing telemetry files (.ibt), to compare two drivers' laps. Standard library only.

The dashboard reads an .ibt on the driver's own PC (an hour of driving is ~230 MB, so the file is
never uploaded whole) and sends the hub each complete lap on a grid of STEP metres of LapDist:

    {"driver", "driver_id", "car", "car_path", "track", "track_path", "track_id", "track_len_m",
     "sub", "session_num", "session_type", "start", "lap", "lap_time", "t_start", "off_s",
     "incidents", "file", "team", "step": 2,
     "ch": {"t": [s since the line], "v": [km/h], "thr": [%], "brk": [%], "gear", "steer": [deg],
            "ax": [g, long], "ay": [g, lat], "lat": [deg], "lon": [deg]}}

LapStore keeps them in <data>/laps/<id>.json.gz plus index.json; compare(a, b) is what the
dashboard draws: the gap along the lap, the corners (brake zones of the faster lap) with each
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

STEP = 2.0                     # metres between grid points
COMPARE_V = 1                  # bump when compare() changes (part of its ETag)
# channel: (low, high, decimals, required)
CHANNELS = {"t": (0, 3600, 3, True), "v": (0, 500, 1, True), "thr": (0, 100, 1, True), "brk": (0, 100, 1, True),
            "gear": (-1, 12, 0, False), "steer": (-1800, 1800, 0, False), "ax": (-10, 10, 2, False),
            "ay": (-10, 10, 2, False), "lat": (-90, 90, 7, False), "lon": (-180, 180, 7, False)}
TEXT = ("driver", "car", "car_path", "track", "track_path", "session_type", "file", "team")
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
    return out


def lap_id(m):
    key = f'{m.get("driver_id") or m["driver"]}|{m.get("sub")}|{m.get("session_num")}|{m.get("start")}|{m["lap"]}|{m["t_start"]:.1f}'
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def summary(m, lid):
    """What the index keeps of a lap (everything but the channels)."""
    s = {k: m.get(k) for k in TEXT + INTS + FLOATS}
    v = m["ch"]["v"]
    s.update(id=lid, top_speed=max(v) if v else None, line="lat" in m["ch"], points=len(v))
    return s


class LapStore:
    """Uploaded laps: <data>/laps/<id>.json.gz (the lap) and index.json (every lap's summary)."""

    MAX_LAPS = 4000
    MAX_BYTES = 500_000_000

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
        return hashlib.sha1("|".join(sorted(self.index)).encode()).hexdigest()[:12]

    def add(self, lap, now=None):
        """(id, True if new). ValueError if the lap isn't valid, OverflowError if the hub is full."""
        m = validate(lap)
        lid = lap_id(m)
        with self.lock:
            if lid in self.index:
                return lid, False
            if (len(self.index) >= self.MAX_LAPS
                    or sum(s.get("bytes") or 0 for s in self.index.values()) >= self.MAX_BYTES):
                raise OverflowError("the hub is full of laps: delete old ones first")
            m["uploaded"] = now or time.time()
            data = gzip.compress(json.dumps(m, separators=(",", ":")).encode("utf-8"), 6)
            tmp = self._file(lid) + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, self._file(lid))
            s = summary(m, lid)
            s.update(uploaded=m["uploaded"], bytes=len(data))
            self.index[lid] = s
            self._save_index()
        return lid, True

    def list(self):
        with self.lock:
            return sorted(self.index.values(), key=lambda s: (s.get("track") or "", s.get("lap_time") or 0))

    def get(self, lid):
        if not isinstance(lid, str) or not ID_RE.match(lid):
            return None
        with self.lock:
            if lid not in self.index:
                return None
            try:
                with gzip.open(self._file(lid), "rt", encoding="utf-8") as f:
                    m = json.load(f)
            except (OSError, ValueError):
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


def _corner(c, w0, w1, z, n, top_end):
    """One lap through one corner (window w0..w1, the reference's zone z): brake point, apex,
    full throttle, speeds (the top speed up to top_end: the next corner's brake point). Indices on
    the grid."""
    v, thr, brk = c["v"], c["thr"], c["brk"]
    end = min(w1, n)
    lo, hi = max(w0, z["start"] - 25), min(end - 1, z["apex"] + 25)       # +-50 m around the reference
    apex = min(range(lo, hi + 1), key=lambda x: v[x]) if hi >= lo else z["apex"]
    j = apex                                   # the braking that leads into this apex
    while j >= w0 and brk[j] < 5:
        j -= 1
    brake = None
    if j >= w0:
        while j - 1 >= w0 and brk[j - 1] >= 2:
            j -= 1
        brake = j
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
    R = A if ref_is_a else B
    zones = brake_zones(R["v"][:n], R["thr"][:n], R["brk"][:n])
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
