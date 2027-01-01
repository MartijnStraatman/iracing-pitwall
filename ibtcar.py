"""The car on each lap of an .ibt: its setup and what was on the wheel, for the dashboard's
Setups page (experimental). Standard library only; the agent runs it with ibt.py, in the same process of
its own (ibtsync.py).

    info, laps = ibt.read(path)
    ibtcar.add(path, laps)          # each lap gets its "rig", when the file has a setup

iRacing writes the whole garage into the file's session info (CarSetup) as the car leaves the garage, and
its name (DriverSetupName). It starts a new file each time you get in the car, so a file has one setup;
what the driver changes on the wheel (brake bias, ABS, traction control) is in the telemetry, lap by lap.

Apart from ibt.py on purpose: that one reads a file exactly as the page does.
"""
from __future__ import annotations

import array
import bisect
import os
import re
import statistics
import struct

import ibt

RIG_V = 2                     # goes up when a lap's "rig" says more: the agents then send it again. 2 once had how the car
                              # behaved too (the Handling page, gone since 2027-01-01): the next one is 3
MAX_VALUES, MAX_TEXT = 200, 60       # the hub's limits too (setups.validate)
# iRacing's variable -> (its name in "dc", decimals): what the driver sets on the wheel
WHEEL = {"dcBrakeBias": ("bias", 2), "dcABS": ("abs", 1), "dcTractionControl": ("tc", 1)}
OTHER = ("SessionTime", "SessionNum", "AirTemp", "TrackTempCrew", "TrackTemp", "FuelLevel")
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


def add(path, laps):
    """Give each lap of ibt.read its "rig" (its "car" is the car's name): {"v", "setup", "name", "modified", "dc": {"bias", "abs", "tc"},
    "air", "track_temp" [C], "fuel" [l at the line]}; no "rig" when the file has no setup. Returns laps."""
    with open(path, "rb") as f:
        h = ibt.header(f, os.fstat(f.fileno()).st_size)
        f.seek(h["s_off"])
        y = ibt._text(f.read(h["s_len"]))
        values = setup(y)
        if not values or not laps:
            return laps
        cols = _columns(f, h, set(WHEEL) | set(OTHER))
    title, modified = name(y)
    t = cols.get("SessionTime") or []
    parts = _sessions(cols) if t else []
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
        lap["rig"] = rig
    return laps
