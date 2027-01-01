"""The car on each lap of an .ibt: its setup, what was on the wheel and how the car behaved, for the dashboard's
Setup pages (experimental). Standard library only; the agent runs it with ibt.py, in the same process of
its own (ibtsync.py).

    info, laps = ibt.read(path)
    ibtcar.add(path, laps)          # each lap gets its "rig", when the file has a setup

iRacing writes the whole garage into the file's session info (CarSetup) as the car leaves the garage, and
its name (DriverSetupName). It starts a new file each time you get in the car, so a file has one setup;
what the driver changes on the wheel (brake bias, ABS, traction control) is in the telemetry, lap by lap.

How it behaved: the steering, yaw rate and side slip every ibt.STEP metres of the lap, and two lengths (`geo`) that
say what the steering and the slip are without any sliding. In slow, gentle driving (every file starts with a pit
exit) the steering is K x yaw rate / speed, K the steering ratio x the wheelbase, and the slip at the middle of the
car B x yaw rate / speed, B the distance to the rear axle. What's more than that at speed is the front or the rear
tyres sliding (handling.py). On a real Porsche 992 GT3 R: K 50 m, B 1.14 m. They're a bit off, as tyres slip a little
at pit speed too (slower still, B was 1.4): the same for every lap in that car, so it doesn't matter between setups or drivers.

Apart from ibt.py on purpose: that one reads a file exactly as the page does.
"""
from __future__ import annotations

import array
import bisect
import math
import os
import re
import statistics
import struct

import ibt

RIG_V = 2                     # goes up when a lap's "rig" says more: the agents then send it again
MAX_VALUES, MAX_TEXT = 200, 60       # the hub's limits too (setups.validate)
# iRacing's variable -> (its name in "dc", decimals): what the driver sets on the wheel
WHEEL = {"dcBrakeBias": ("bias", 2), "dcABS": ("abs", 1), "dcTractionControl": ("tc", 1)}
OTHER = ("SessionTime", "SessionNum", "AirTemp", "TrackTempCrew", "TrackTemp", "FuelLevel")
WET = ("WeatherDeclaredWet", "PlayerTireCompound")      # a wet lap, as on the rest of the dashboard: declared wet and on rain tyres
DRIVING = ("LapDist", "Speed", "SteeringWheelAngle", "YawRate", "LatAccel", "VelocityX", "VelocityY")      # all of them, or no "ch"
HEIGHTS = ("LFrideHeight", "RFrideHeight", "LRrideHeight", "RRrideHeight")
LOWEST = "CFSRrideHeight"                            # under the splitter
WHEELS = ("LF", "RF", "LR", "RR")
TYRES = tuple(w + x for w in WHEELS for x in ("pressure", "tempL", "tempM", "tempR"))
FAST = 150 / 3.6                                     # ride heights count from this speed on (m/s)
SLOW = (5.0, 20.0)                                   # m/s, where the lengths K and B show
MIN_SLOW = 60                                        # records of that (1 s), or the file doesn't say
LINE = re.compile(r"^( +)([^:]+):[ \t]*(.*?)\s*$")


def setup(y):
    """The garage from the session YAML: {"Chassis/LeftFront/Camber": "-4.0 deg", ...} as iRacing
    writes it, in its order. {} without one."""
    out, path = {}, []                                     # path: (indent, name) of the sections we're in
    for line in ibt._sect(y, "CarSetup").split("\n"):
        m = LINE.match(line)
        if not m:
            continue
        indent, name, value = len(m.group(1)), m.group(2).strip(), m.group(3).strip('"')
        while path and path[-1][0] >= indent:
            path.pop()
        if value:
            if len(out) < MAX_VALUES:
                out["/".join([p for _, p in path] + [name])[:3 * MAX_TEXT]] = value[:MAX_TEXT]
        else:
            path.append((indent, name))
    return out


def name(y):
    """(the setup's name without folder and .sto, was it changed since it was saved)."""
    di = ibt._sect(y, "DriverInfo")
    n = re.sub(r"\.sto$", "", re.split(r"[\\/]", ibt._get(di, "DriverSetupName") or "")[-1], flags=re.I).strip()
    return n[:MAX_TEXT] or None, ibt._get(di, "DriverSetupIsModified") == "1"


def _columns(f, h, names):
    """{variable: its value in every record}, for the variables this file has."""
    f.seek(h["v_off"])
    vh, at = f.read(h["n_vars"] * ibt.VAR_HEADER), {}
    for i in range(h["n_vars"]):
        o = i * ibt.VAR_HEADER
        n = ibt._text(vh[o + 16:o + 48]).split("\0", 1)[0]
        if n in names:
            ty, off = struct.unpack_from("<ii", vh, o)
            code, size = ibt.TYPES.get(ty, ("B", 1))
            if 0 <= off <= h["buf_len"] - size:
                at[n] = (off, code, size)
    fmt, pos, keys = "<", 0, []
    for n, (off, code, size) in sorted(at.items(), key=lambda kv: kv[1][0]):
        if off < pos:                                  # two variables on one place: not iRacing's
            raise ibt.IbtError(ibt.NOT_IBT)
        fmt += f"{off - pos}x{code}"
        pos = off + size
        keys.append(n)
    rec = struct.Struct(fmt + f"{h['buf_len'] - pos}x")
    cols = [array.array(at[n][1]) for n in keys]        # packed: an hour has 216 000 records
    per = max(1, ibt.CHUNK // h["buf_len"])
    f.seek(h["buf_off"])
    for r0 in range(0, h["records"], per):
        data = f.read(min(per, h["records"] - r0) * h["buf_len"])
        for c, v in zip(cols, zip(*rec.iter_unpack(data[:len(data) // h["buf_len"] * h["buf_len"]]))):
            c.extend(v)
    return dict(zip(keys, cols))


def _sessions(cols):
    """[(session, first record, one past its last)]: SessionTime starts again in each."""
    sn, out, i0 = cols.get("SessionNum") or [0] * len(cols["SessionTime"]), [], 0
    for i in range(1, len(sn) + 1):
        if i == len(sn) or sn[i] != sn[i0]:
            out.append((sn[i0], i0, i))
            i0 = i
    return out


def geometry(c):
    """[K, B] of this car in metres (see the top), from the file's slow and gentle driving; None without enough of it."""
    v, steer, yaw, ay, vx, vy = (c[k] for k in ("Speed", "SteeringWheelAngle", "YawRate", "LatAccel", "VelocityX", "VelocityY"))
    ks, bs = [], []
    for i in range(6, len(v) - 6):
        # slow, a real corner, hardly any g and no turning in or out: the tyres just roll
        if SLOW[0] < v[i] < SLOW[1] and abs(yaw[i]) > 0.05 and abs(ay[i]) < 4.9 and abs(yaw[i + 6] - yaw[i - 6]) < 0.06:
            ks.append(steer[i] * v[i] / yaw[i])
            bs.append(math.atan2(vy[i], vx[i]) * v[i] / yaw[i])
    if len(ks) < MIN_SLOW:
        return None
    k, b = statistics.median(ks), statistics.median(bs)
    return [round(k, 2), round(b, 3)] if 5 < k < 200 and 0 < b < 5 else None


def _driving(c, a, b, n, length):
    """The lap's "ch" on the grid of its other channels (n points): steering [deg], yaw rate [deg/s], side slip
    [deg]. a, b: its records."""
    dist = c["LapDist"]
    a, b = max(0, a - 1), min(len(dist), b + 1)        # one before and one after: the line lies in between
    d, top = [], -math.inf
    for i in range(a, b):
        x = dist[i]
        if i < a + 3 and x > length / 2:
            x -= length
        elif i > b - 4 and x < length / 2:
            x += length
        top = max(top, x)                              # never backwards
        d.append(top)
    st, yr = c["SteeringWheelAngle"], c["YawRate"]
    slip = [math.degrees(math.atan2(c["VelocityY"][i], c["VelocityX"][i])) if c["VelocityX"][i] > 3 else 0.0 for i in range(a, b)]
    out, j, last = {"st": [], "yr": [], "sl": []}, 0, len(d) - 2
    for g in range(0, n * ibt.STEP, ibt.STEP):
        while j < last and d[j + 1] < g:
            j += 1
        span = d[j + 1] - d[j]
        f = min(1.0, max(0.0, (g - d[j]) / span)) if span > 0 else 0.0
        at = lambda p, q: p + (q - p) * f
        out["st"].append(round(math.degrees(at(st[a + j], st[a + j + 1])), 1))
        out["yr"].append(round(math.degrees(at(yr[a + j], yr[a + j + 1])), 2))
        out["sl"].append(round(at(slip[j], slip[j + 1]), 2))
    return out


def _around(c, a, b):
    """Numbers of the whole lap: ride heights [mm] on the fast parts and the lowest point with its place [m], the share
    of the braking with ABS at work [%], each tyre's pressure at the end [kPa] and surface temperature [C]
    from the outside to the inside."""
    out, mean = {}, statistics.fmean
    if all(k in c for k in HEIGHTS + ("Speed",)):
        fast = [i for i in range(a, b) if c["Speed"][i] > FAST]
        if len(fast) > 60:
            lf, rf, lr, rr = (1000 * mean(c[k][i] for i in fast) for k in HEIGHTS)
            out["heights"] = {"front": round((lf + rf) / 2, 1), "rear": round((lr + rr) / 2, 1)}
            if LOWEST in c and "LapDist" in c:
                low = min(range(a, b), key=c[LOWEST].__getitem__)
                out["heights"].update(low=round(1000 * c[LOWEST][low], 1), low_d=round(c["LapDist"][low]))
    if "BrakeABSactive" in c and "Brake" in c:
        brk = [i for i in range(a, b) if c["Brake"][i] > 0.05]
        if brk:
            out["abs_share"] = round(100 * sum(1 for i in brk if c["BrakeABSactive"][i]) / len(brk), 1)
    if all(k in c for k in TYRES):
        end, out["tyres"] = max(a, b - 300), {}            # the last 5 seconds
        for w in WHEELS:
            t = [round(mean(c[f"{w}temp{x}"][a:b]), 1) for x in ("LMR" if w[0] == "L" else "RML")]
            out["tyres"][w] = {"p": round(mean(c[w + "pressure"][end:b]), 1), "t": t}
    return out


def add(path, laps):
    """Give each lap of ibt.read its "rig" (its "car" is the car's name): {"v", "setup", "name", "modified", "dc": {"bias", "abs", "tc"},
    "air", "track_temp" [C], "fuel" [l at the line], "wet", "geo", "ch" (_driving), "heights", "abs_share", "tyres" (_around)}, each as
    far as the file has it; no "rig" when it has no setup. Returns laps."""
    with open(path, "rb") as f:
        h = ibt.header(f, os.fstat(f.fileno()).st_size)
        f.seek(h["s_off"])
        y = ibt._text(f.read(h["s_len"]))
        values = setup(y)
        if not values or not laps:
            return laps
        cols = _columns(f, h, {*WHEEL, *OTHER, *WET, *DRIVING, *HEIGHTS, *TYRES, LOWEST, "Brake", "BrakeABSactive"})
    title, modified = name(y)
    t = cols.get("SessionTime") or []
    parts = _sessions(cols) if t else []
    drives = bool(t) and all(k in cols for k in DRIVING)
    geo = geometry(cols) if drives else None
    for lap in laps:
        a = b = 0
        for sn, i0, i1 in parts:
            if sn == lap["session_num"]:
                a = bisect.bisect_left(t, lap["t_start"], i0, i1)
                b = bisect.bisect_left(t, lap["t_start"] + lap["lap_time"], a, i1)
                if b > a:
                    break
        rig = {"v": RIG_V, "setup": values, "name": title, "modified": modified, "dc": {}}
        if b > a:
            for var, (key, dec) in WHEEL.items():
                if var in cols:
                    rig["dc"][key] = round(statistics.median_low(cols[var][a:b]), dec)     # as it was for most of the lap
            for key, var in (("air", "AirTemp"), ("track_temp", "TrackTempCrew" if "TrackTempCrew" in cols else "TrackTemp")):
                if var in cols:
                    rig[key] = round(statistics.fmean(cols[var][a:b]), 1)
            if "FuelLevel" in cols:
                rig["fuel"] = round(cols["FuelLevel"][a], 1)
            if all(k in cols for k in WET) and 2 * sum(1 for i in range(a, b) if cols[WET[0]][i] and cols[WET[1]][i] >= 1) > b - a:
                rig["wet"] = True
            rig.update(_around(cols, a, b))
            if drives:
                rig.update(geo=geo, ch=_driving(cols, a, b, len(lap["ch"]["t"]), lap["track_len_m"]))
        lap["rig"] = rig
    return laps
