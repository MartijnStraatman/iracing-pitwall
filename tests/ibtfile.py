"""Writes real .ibt files for the tests, laid out as iRacing's are: the header (with the disk
header at 112), the variable headers, the session YAML, then one record per 1/60 s.

drive() makes a session of one car on a made-up track: out of the pits, laps, and whatever a test
asks for in a lap (off the track, an incident, a reset, a gap in the file, into the pits), with the
truth: when each lap started and how long it took."""
from __future__ import annotations

import math
import struct

HZ = 60
L = 2400.0                                   # metres
LAT0, LON0 = 36.5682, -79.2067               # VIR's start/finish, roughly
# (name, irsdk type, count): 1 bool, 2 int, 3 bitfield, 4 float, 5 double
VARS = [("SessionTime", 5, 1), ("SessionNum", 2, 1), ("SessionState", 2, 1), ("Lap", 2, 1), ("LapDist", 4, 1),
        ("LapDistPct", 4, 1), ("Speed", 4, 1), ("RPM", 4, 1), ("Throttle", 4, 1), ("Brake", 4, 1), ("Gear", 2, 1),
        ("SteeringWheelAngle", 4, 1), ("LongAccel", 4, 1), ("LatAccel", 4, 1), ("Lat", 5, 1), ("Lon", 5, 1),
        ("OnPitRoad", 1, 1), ("PlayerTrackSurface", 2, 1), ("CarIdxLapDistPct", 4, 64),
        ("PlayerCarMyIncidentCount", 2, 1), ("IsOnTrack", 1, 1), ("LapLastLapTime", 4, 1), ("SessionFlags", 3, 1)]
SIZE = {1: 1, 2: 4, 3: 4, 4: 4, 5: 8}
CODE = {1: "?", 2: "i", 3: "I", 4: "f", 5: "d"}


def yaml(driver="Bas Tester", uid=123456, car="Ferrari 296 GT3", car_path="ferrari296gt3", sub=0,
         track="Virginia International Raceway", track_path="virginia 2022 full", length_m=L,
         session_type="Offline Testing", team="BP-Racing"):
    return f"""---
WeekendInfo:
 TrackName: {track_path}
 TrackID: 465
 TrackLength: {length_m / 1000:.4f} km
 TrackDisplayName: {track}
 TrackConfigName: Full Course
 TrackCity: Alton
 SeriesID: 0
 SubSessionID: {sub}
 SessionID: 0
 WeekendOptions:
  NumStarters: 1
  StartingGrid: single file
DriverInfo:
 DriverCarIdx: 0
 DriverUserID: {uid}
 PaceCarIdx: -1
 Drivers:
 - CarIdx: 0
   UserName: {driver}
   AbbrevName: Tester, B
   UserID: {uid}
   TeamID: 0
   TeamName: {team}
   CarScreenName: {car}
   CarPath: {car_path}
   CarClassID: 0
SessionInfo:
 Sessions:
 - SessionNum: 0
   SessionLaps: unlimited
   SessionTime: unlimited
   SessionType: {session_type}
   SessionName: TESTING
...
"""


def write(path, rows, yaml_text=None, closed=True, start=1798018180, var_list=VARS, pad=12):
    """An .ibt at path: rows are dicts of variable name -> value (missing: 0). closed=False leaves
    the record count 0, as iRacing does until it closes the file."""
    offs, pos = {}, 0
    for name, ty, n in var_list:
        offs[name] = pos
        pos += SIZE[ty] * n
    buf_len = pos + pad                                   # iRacing's records have spare bytes too
    y = (yaml_text if yaml_text is not None else yaml()).encode("cp1252")
    v_off = 144
    s_off = v_off + 144 * len(var_list)
    buf_off = (s_off + len(y) + 15) // 16 * 16
    h = bytearray(144)
    struct.pack_into("<iiiiiiiiii", h, 0, 2, 1, HZ, 1, len(y), s_off, len(var_list), v_off, 1, buf_len)
    struct.pack_into("<ii", h, 48, len(rows), buf_off)
    struct.pack_into("<qddii", h, 112, start, 0.0, rows[-1]["SessionTime"] if rows else 0.0, 0,
                     len(rows) if closed else 0)
    vh = bytearray()
    for name, ty, n in var_list:
        v = bytearray(144)
        struct.pack_into("<iiii", v, 0, ty, offs[name], n, 0)
        v[16:16 + len(name)] = name.encode("ascii")
        vh += v
    out = bytearray(h) + vh + y
    out += bytes(buf_off - len(out))
    for r in rows:
        rec = bytearray(buf_len)
        for name, ty, n in var_list:
            val = r.get(name, 0)
            if n == 1:
                struct.pack_into("<" + CODE[ty], rec, offs[name], val)
        out += rec
    with open(path, "wb") as f:
        f.write(out)
    return path


def point(pct):
    """(lat, lon) at lap progress pct on a made-up loop."""
    th = 2 * math.pi * pct
    r = L / (2 * math.pi)
    x, y = 1.4 * r * math.sin(th), r * (1 - math.cos(th))
    return LAT0 + y / 111320.0, LON0 + x / (111320.0 * math.cos(math.radians(LAT0)))


def speed(pct, k):
    """m/s along the lap: two slow corners; k scales the lap (1.0: ~68 s)."""
    v = 42.0 - 18.0 * math.exp(-((pct - 0.3) / 0.04) ** 2) - 22.0 * math.exp(-((pct - 0.75) / 0.05) ** 2)
    return v / k


def drive(laps=5, pace=None, off=None, incident=None, reset=None, gap=None, through=(), t0=0.0, gps=True):
    """Rows of one session: from the pit stall (lap 0, short of the line) through the out-lap (lap 1,
    on pit road for its first 8 %), `laps` laps (2 .. laps+1), then 2 s into the next. In lap n
    (iRacing's Lap): off={n: seconds off the track}, incident={n: points}, reset={n: progress it
    jumps}, gap={n: seconds missing from the file}, through={n}: a drive-through (on pit road over
    the line into lap n+1), pace={n: factor}. Returns (rows, truth): truth[n] = (start time, lap
    time) of every lap driven line to line."""
    off, incident, reset, gap = dict(off or {}), dict(incident or {}), dict(reset or {}), dict(gap or {})
    through, spoiled = set(through), set()
    rows, truth = [], {}
    dt = 1.0 / HZ
    t, p, lap, inc = t0, 0.92, 0, 0
    cross_t, llt, llt_due, llt_next = None, 0.0, None, 0.0
    off_left, end = 0.0, laps + 2
    while True:
        k = (pace or {}).get(lap, 1.0)
        v = speed(p, k)
        pit = (lap == 0 or (lap == 1 and p < 0.08) or (lap in through and p > 0.93)
               or (lap - 1 in through and p < 0.05))
        if pit:
            v = min(v, 22.0)
        surf = 1 if (lap == 0 and t - t0 < 1.0) else (2 if pit else 3)
        if off_left > 0:
            surf = 0
            off_left -= dt
        if llt_due is not None and t >= llt_due:          # iRacing's lap time, a moment after the line
            llt, llt_due = llt_next, None
        lat, lon = point(p) if gps else (0.0, 0.0)
        rows.append({"SessionTime": t, "SessionNum": 0, "SessionState": 4, "Lap": lap, "LapDist": p * L,
                     "LapDistPct": p, "Speed": v, "RPM": 7000.0, "Throttle": 1.0 if v > 30 else 0.3,
                     "Brake": 0.0 if v > 30 else 0.6, "Gear": 3 + int(v // 12), "SteeringWheelAngle": 0.2,
                     "LongAccel": 1.0, "LatAccel": 3.0, "Lat": lat, "Lon": lon, "OnPitRoad": pit,
                     "PlayerTrackSurface": surf, "PlayerCarMyIncidentCount": inc, "IsOnTrack": True,
                     "LapLastLapTime": llt, "SessionFlags": 0})
        dp = v * dt / L
        t2, p2 = t + dt, p + dp
        if p2 >= 1.0:                                     # the line, between this frame and the next
            tc = t + (1.0 - p) / dp * dt
            if cross_t is not None:
                if lap not in spoiled:
                    truth[lap] = (cross_t, tc - cross_t)
                llt_next, llt_due = tc - cross_t, tc + 1.6
            cross_t = tc
            p2 -= 1.0
            lap += 1
        if lap == end and t2 - cross_t > 2.0:
            break
        if lap in off and p2 > 0.4:
            off_left = off.pop(lap)
        if lap in incident and p2 > 0.5:
            inc += incident.pop(lap)
        if lap in reset and p2 > 0.5:
            p2 += reset.pop(lap)
            spoiled.add(lap)
        if lap in gap and p2 > 0.5:
            skip = gap.pop(lap)
            t2 += skip
            p2 += speed(p2, k) * skip / L
            spoiled.add(lap)
        t, p = t2, p2
    return rows, truth
