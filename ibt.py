"""Laps from iRacing's telemetry files (.ibt), as Compare laps on the dashboard reads them.

A port of the page's ibtInfo, ibtRead and cmpGrid (dashboard.html) with the same rules, numbers and
rounding. A lap the agent sends and the same lap picked by hand on the page are then one lap on the
hub (laps.lap_id). tests/test_ibt.py runs the page's own code on the same files and expects the same
output. Standard library only; the agent runs it in a process of its own (ibtsync.py).

    info, laps = read(r"C:\\Users\\me\\Documents\\iRacing\\telemetry\\ferrari296gt3_monza ....ibt")

A lap counts from the line to the line, never on pit road, without a reset, a tow or a gap in time.
Each lap is laps.validate's format: meta plus its channels on a grid every STEP metres of the lap.
"""
from __future__ import annotations

import codecs
import math
import os
import re
import struct
from decimal import ROUND_HALF_UP, Decimal

STEP = 2                      # metres between grid points (laps.STEP)
HEADER = 144                  # the header with the disk header (112..144)
VAR_HEADER = 144
CHUNK = 16_000_000            # bytes of records read at a time (the page reads 16 MB slices)
# iRacing's variable -> the short name the page and the hub use
CHANNELS = {"SessionTime": "t", "SessionNum": "sn", "Lap": "lap", "LapDist": "d", "LapDistPct": "p", "Speed": "v",
            "Throttle": "thr", "Brake": "brk", "Gear": "gear", "SteeringWheelAngle": "steer", "LongAccel": "ax",
            "LatAccel": "ay", "Lat": "lat", "Lon": "lon", "OnPitRoad": "pit", "PlayerTrackSurface": "surf",
            "PlayerCarMyIncidentCount": "inc", "IsOnTrack": "on", "LapLastLapTime": "llt"}
NEED = ("t", "lap", "d", "p", "v", "thr", "brk")
DISCRETE = ("gear", "pit", "surf", "inc", "lap", "sn")      # taken, not interpolated, at the line
GRID_EXTRA = ("gear", "steer", "ax", "ay", "lat", "lon")
TYPES = {5: ("d", 8), 4: ("f", 4), 2: ("i", 4), 3: ("i", 4)}  # irsdk types; char and bool are one byte
NOT_IBT = "not an iRacing telemetry file (.ibt)"


class IbtError(ValueError):
    """The file can't be read as an .ibt; the message says why."""


# ---- the page's JavaScript, number by number --------------------------------------------------------
def _fixed(x, n):
    """+x.toFixed(n): to n decimals, a tie away from zero. Python's round() takes the even one, but
    only on an exact tie, which the product below then shows exactly."""
    d = abs(x) * 10 ** n
    if d - math.floor(d) == 0.5:
        return float(Decimal(x).quantize(Decimal(1).scaleb(-n), rounding=ROUND_HALF_UP))
    return round(x, n)


def _round(x):
    """Math.round: the nearest integer, a tie towards +infinity."""
    f = math.floor(x)
    return int(f) + 1 if x - f >= 0.5 else int(f)


def _clamp(v, a, b):
    return min(b, max(a, v))


_NUM = re.compile(r"[+-]?(?:\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)")


def _num(v):
    """Unary + on the YAML's text: None and "" are 0, a number its value, anything else NaN."""
    if v is None:
        return 0
    t = v.strip()
    if not t:
        return 0
    if _NUM.fullmatch(t):
        x = float(t)
        return int(x) if x.is_integer() and not re.search(r"[.eE]", t) else x
    return math.nan


def _truthy(x):
    return not (x is None or x == 0 or x == "" or (isinstance(x, float) and math.isnan(x)))


def _either(*vals):
    """a || b || ...: the first that's truthy, else the last."""
    for v in vals:
        if _truthy(v):
            return v
    return vals[-1]


def _w1252_fallback(err):          # the WHATWG windows-1252 the page decodes with: 0x81 etc. as themselves
    return err.object[err.start:err.end].decode("latin-1"), err.end


codecs.register_error("ibt-w1252", _w1252_fallback)


def _text(b):
    return b.decode("cp1252", errors="ibt-w1252")


# ---- the session YAML: the few things needed (iRacing's is regular enough for regexes) ---------------
def _sect(y, name):
    m = re.search(rf"^{name}:[^\n]*\n", y, re.M)
    if not m:
        return ""
    rest = y[m.end():]
    j = re.search(r"^\S", rest, re.M)
    return rest if j is None else rest[:j.start()]


def _get(s, k):
    m = re.search(rf"^\s*{k}:[ \t]*(.*)$", s, re.M)
    if not m:
        return None
    v = m.group(1).strip()
    q = re.fullmatch(r'"(.*)"', v)
    return q.group(1) if q else v


def _items(s, k):
    return re.split(rf"^\s*- (?={k}:)", s, flags=re.M)[1:]


def info(y):
    """Driver, car, track and sessions from the session YAML (the page's ibtInfo)."""
    wk, di, si = _sect(y, "WeekendInfo"), _sect(y, "DriverInfo"), _sect(y, "SessionInfo")
    ln = re.search(r"([\d.]+)\s*(km|mi)", _get(wk, "TrackLength") or "")
    drivers = [{"idx": _num(_get(s, "CarIdx")), "name": _get(s, "UserName"), "uid": _num(_get(s, "UserID")),
                "team": _get(s, "TeamName"), "car": _get(s, "CarScreenName"), "car_path": _get(s, "CarPath")}
               for s in _items(di, "CarIdx")]
    me, uid = _num(_get(di, "DriverCarIdx")), _num(_get(di, "DriverUserID"))
    d = (next((x for x in drivers if x["uid"] == uid and x["idx"] == me), None)
         or next((x for x in drivers if x["idx"] == me), None) or {})
    sessions = {}
    for s in _items(si, "SessionNum"):
        sessions[_num(_get(s, "SessionNum"))] = _get(s, "SessionType")
    track_len = None
    if ln:
        m = re.match(r"\d+(?:\.\d*)?|\.\d+", ln.group(1))
        if m:
            track_len = _round(float(m.group(0)) * (1609.344 if ln.group(2) == "mi" else 1000) * 10) / 10
    return {"driver": d.get("name") or None, "driver_id": _either(uid, d.get("uid"), None),
            "team": d.get("team") or None, "car": d.get("car") or None, "car_path": d.get("car_path") or None,
            "track": _get(wk, "TrackDisplayName") or _get(wk, "TrackName"), "track_path": _get(wk, "TrackName"),
            "track_id": _either(_num(_get(wk, "TrackID")), None), "track_len_m": track_len or None,
            "sub": _either(_num(_get(wk, "SubSessionID")), 0), "sessions": sessions}


# ---- the file -----------------------------------------------------------------------------------------
def header(f, size):
    """The header's numbers, checked as the page checks them; IbtError if it isn't an .ibt."""
    f.seek(0)
    h = f.read(HEADER)
    if size < HEADER or len(h) < HEADER:
        raise IbtError(NOT_IBT)
    i32 = lambda o: struct.unpack_from("<i", h, o)[0]
    ver, s_len, s_off, n_vars, v_off, buf_len, buf_off = i32(0), i32(16), i32(20), i32(24), i32(28), i32(36), i32(52)
    if (not 1 <= ver <= 9 or not 0 < n_vars < 5000 or not buf_len > 0 or not 0 < buf_off < size
            or not (s_off > 0 and s_off + s_len <= size) or not (v_off > 0 and v_off + n_vars * VAR_HEADER <= size)):
        raise IbtError(NOT_IBT)
    fit = (size - buf_off) // buf_len
    n_rec = i32(140)
    closed = 0 < n_rec <= fit
    return {"s_len": s_len, "s_off": s_off, "n_vars": n_vars, "v_off": v_off, "buf_len": buf_len, "buf_off": buf_off,
            "records": n_rec if closed else fit, "closed": closed, "start": struct.unpack_from("<q", h, 112)[0] or None}


def closed(path):
    """True once iRacing has closed the file: it writes the record count when it does."""
    try:
        with open(path, "rb") as f:
            return header(f, os.fstat(f.fileno()).st_size)["closed"]
    except (OSError, IbtError, struct.error):
        return False


def _record_struct(f, h):
    """One struct for the channels this file has: (their short names in its order, the struct)."""
    f.seek(h["v_off"])
    vh = f.read(h["n_vars"] * VAR_HEADER)
    at = {}
    for i in range(h["n_vars"]):
        o = i * VAR_HEADER
        name = _text(vh[o + 16:o + 48]).split("\0", 1)[0]
        key = CHANNELS.get(name)
        if key:
            at[key] = struct.unpack_from("<ii", vh, o)          # type, offset
    miss = [k for k in NEED if k not in at]
    if miss:
        raise IbtError("the file has no " + ", ".join(miss))
    fmt, pos, keys = "<", 0, []
    for key, (ty, off) in sorted(at.items(), key=lambda kv: kv[1][1]):
        code, size = TYPES.get(ty, ("B", 1))
        if off < pos or off + size > h["buf_len"]:
            raise IbtError(NOT_IBT)
        if off > pos:
            fmt += f"{off - pos}x"
        fmt += code
        pos = off + size
        keys.append(key)
    if h["buf_len"] > pos:
        fmt += f"{h['buf_len'] - pos}x"
    return keys, struct.Struct(fmt)


def read(path, on_progress=None):
    """(info, laps) of an .ibt: every complete lap (the page's ibtRead). IbtError if it can't."""
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        h = header(f, size)
        keys, rec = _record_struct(f, h)
        f.seek(h["s_off"])
        meta = info(_text(f.read(h["s_len"])))
        meta["start"] = h["start"]
        meta["file"] = os.path.basename(path)
        if not meta["track_len_m"] or not meta["driver"] or not meta["track"]:
            raise IbtError("the file doesn't say which track, car or driver")
        laps = _Laps(keys, meta)
        n_rec, buf_len = h["records"], h["buf_len"]
        per = max(1, CHUNK // buf_len)
        for r0 in range(0, n_rec, per):
            n = min(per, n_rec - r0)
            f.seek(h["buf_off"] + r0 * buf_len)
            data = f.read(n * buf_len)
            n = len(data) // buf_len
            for row in rec.iter_unpack(data[:n * buf_len]):
                laps.step(dict(zip(keys, row)))
            if on_progress:
                on_progress((r0 + n) / n_rec)
    return meta, laps.done()


class _Laps:
    """The page's step(): frame by frame, the laps that are whole."""

    def __init__(self, keys, meta):
        self.keys, self.meta = keys, meta
        self.sessions = meta["sessions"]
        self.L = meta["track_len_m"]
        self.has_on, self.has_surf = "on" in keys, "surf" in keys
        self.laps, self.pend = [], []
        self.prev = self.cur = None

    def _lerp(self, p, s, f):
        return {k: (s[k] if k in DISCRETE else p[k] + (s[k] - p[k]) * f) for k in self.keys}

    def _finish(self, pd):
        c = pd["lap"]
        ours = pd["t1"] - c["t0"]
        llt = pd["llt"]
        lt = llt if llt is not None and abs(llt - ours) < 0.1 else ours      # iRacing's own time when it agrees
        meta = {k: v for k, v in self.meta.items() if k != "sessions"}
        sn = c["sn"]
        inc1 = pd["inc1"] if pd["inc1"] is not None else 0
        inc0 = c["inc0"] if c["inc0"] is not None else 0
        return {**meta, "session_num": sn if sn is not None else 0, "session_type": self.sessions.get(sn) or None,
                "lap": c["lap"], "lap_time": _fixed(lt, 3), "t_start": _fixed(c["t0"], 3), "off_s": _fixed(c["off"], 1),
                "incidents": max(0, inc1 - inc0), "step": STEP, "ch": grid(c["pts"], self.L)}

    def step(self, s):
        pend = self.pend
        sl = s.get("llt")
        for p in pend:                     # iRacing's lap time updates ~1.6 s after the line
            if p["llt"] is None and sl is not None and sl > 0 and sl != p["llt0"]:
                p["llt"] = sl
        while pend and (pend[0]["llt"] is not None or s["t"] > pend[0]["due"]):
            self.laps.append(self._finish(pend.pop(0)))
        p = self.prev
        out = self.has_on and not s["on"]
        self.prev = None if out else s
        if p is None:
            return
        if out or s.get("sn") != p.get("sn") or not s["t"] > p["t"] or s["t"] - p["t"] > 0.5:
            self.cur = None
            return
        wrap = p["p"] > 0.9 and s["p"] < 0.1
        if not wrap and abs(s["p"] - p["p"]) > 0.02:
            self.cur = None                # a tow or reset: that lap isn't one
        if wrap:
            den = (1 - p["p"]) + s["p"]
            f = (1 - p["p"]) / (den if _truthy(den) else 1)
            tc = p["t"] + f * (s["t"] - p["t"])
            x = self._lerp(p, s, f)
            cur = self.cur
            if cur is not None:
                cur["pts"].append({**x, "d": self.L, "t": tc})
                if not cur["pit"]:
                    pend.append({"lap": cur, "t1": tc, "due": tc + 3, "llt0": sl, "llt": None, "inc1": s.get("inc")})
            self.cur = {"pts": [{**x, "d": 0, "t": tc}], "t0": tc, "lap": s["lap"], "sn": s.get("sn"),
                        "pit": bool(s.get("pit")), "off": 0, "inc0": s.get("inc")}
        cur = self.cur
        if cur is None:
            return
        if s.get("pit"):
            cur["pit"] = True
        if self.has_surf and s["surf"] == 0:
            cur["off"] += s["t"] - p["t"]   # all four wheels off the track
        cur["pts"].append(s)

    def done(self):
        while self.pend:
            self.laps.append(self._finish(self.pend.pop(0)))
        for lap in self.laps:
            ch = lap["ch"]
            if "lat" in ch and all(v == 0 for v in ch["lat"]):
                del ch["lat"], ch["lon"]
        return self.laps


def grid(pts, L):
    """A lap's samples (60 a second) on a grid every STEP metres of the distance along the lap."""
    n = math.floor(L / STEP) + 1
    ch = {"t": [], "v": [], "thr": [], "brk": []}
    for k in GRID_EXTRA:
        if isinstance(pts[0].get(k), (int, float)) and (k not in ("lat", "lon") or "lon" in pts[0]):
            ch[k] = []
    dm, m = [], -math.inf
    for p in pts:                          # never backwards
        m = max(m, p["d"])
        dm.append(m)
    t0, last, j = pts[0]["t"], len(pts) - 2, 0
    for i in range(n):
        g = i * STEP
        while j < last and dm[j + 1] < g:
            j += 1
        a, b = pts[j], pts[j + 1]
        span = dm[j + 1] - dm[j]
        f = _clamp((g - dm[j]) / span, 0, 1) if span > 0 else 0

        def at(k):
            return a[k] + (b[k] - a[k]) * f
        ch["t"].append(_fixed(at("t") - t0, 3))
        ch["v"].append(_fixed(max(0, at("v")) * 3.6, 1))
        ch["thr"].append(_fixed(_clamp(at("thr") * 100, 0, 100), 1))
        ch["brk"].append(_fixed(_clamp(at("brk") * 100, 0, 100), 1))
        if "gear" in ch:
            ch["gear"].append(_clamp((a if f < 0.5 else b)["gear"], -1, 12))
        if "steer" in ch:
            ch["steer"].append(_round(_clamp(at("steer") * 180 / math.pi, -1800, 1800)))
        if "ax" in ch:
            ch["ax"].append(_fixed(_clamp(at("ax") / 9.80665, -10, 10), 2))
        if "ay" in ch:
            ch["ay"].append(_fixed(_clamp(at("ay") / 9.80665, -10, 10), 2))
        if "lat" in ch:
            ch["lat"].append(_fixed(at("lat"), 7))
            ch["lon"].append(_fixed(at("lon"), 7))
    return ch


def clean(lap):
    """A lap the page ticks for upload by default: off the track at most 0.5 s, no incident."""
    return not (lap.get("off_s") or 0) > 0.5 and not lap.get("incidents")
