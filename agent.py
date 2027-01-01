"""Team agent: runs on every teammate's PC next to iRacing and feeds the team hub.

    uv run agent.py --hub https://teamdash-hub.<tailnet>.ts.net --key OURSECRET --name Bas

Only the PC of the driver who is currently in the car can read the car's fuel. This agent
works out from iRacing's session info whether that's you (your user ID = the car's current
driver), and then also sends the car's private data. When you hand the car over, your PC
goes quiet on fuel and your teammate's PC takes over automatically - nothing to switch.

Every agent (driving or not) also sends what everyone can see: position, laps, pit road,
lap times and the race clock, so the dashboard keeps working if one PC drops out.

It also runs the opponents' pit-stop predictor (fieldwatch.py, pitpredict's model) on the
fuel data from the hub, and sends the hub its predictions (dashboard: Field and Report).
--no-field turns that off. --import-fuel sends a pitpredict config file's fuel data to the hub.

After you leave the car it sends iRacing's telemetry files (.ibt) on: their laps to the hub (Compare
laps) and the files to the team's bucket (ibtsync.py), never while you're in the car or a race
session runs, in a thread and a process of their own. --no-ibt turns that off.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import queue
import secrets
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from fieldwatch import FieldWatcher
from ibtsync import DEFAULT_RATE, IbtUploader
from pitcore import PENALTY_SEEN_S, black_flag

HERE = os.path.dirname(os.path.abspath(__file__))
# The code that runs on a teammate's PC. The hub computes the same hash over the copies it was
# deployed with (hub.agent_version), so a PC that missed a `git pull` shows on the dashboard.
AGENT_FILES = ("agent.py", "fieldwatch.py", "pitcore.py", "ibt.py", "ibtcar.py", "ibtsync.py")


def code_version(folder=HERE):
    """Short hash of the agent's code; line endings don't count (a Windows checkout has CRLF)."""
    h = hashlib.sha256()
    for name in AGENT_FILES:
        with open(os.path.join(folder, name), "rb") as f:
            h.update(f.read().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:10]


CODE_VERSION = code_version()

FLAG_CAUTION = 0x4000 | 0x8000
STATE_RACING = 4
LAPS_UNLIMITED = 32767


def parse_num(v, default=None):
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().split()[0])
    except (ValueError, IndexError):
        return default


def inc_limit(v):
    """An incident limit from the session info (WeekendOptions): a number, or None ("unlimited", 0, missing)."""
    n = parse_num(v)
    return int(n) if n is not None and 0 < n < 10_000 else None


def norm_pct(v):
    p = parse_num(v)
    if p is None:
        return None
    return p / 100.0 if p > 1.0001 else p


def _get(ir, key, default=None):
    try:
        v = ir[key]
    except Exception:
        return default
    return default if v is None else v


OLAP_DELAY_S = 1.0         # a lap is sent at the earliest this long after the line
LAP_TIME_WAIT_S = 4.0      # iRacing updates a lap's time ~1.6 s after the line: wait for it at most this long
SPEED_WINDOW_S = 1.0       # top speed: lap progress over 1 s (shorter windows spike; checked on an .ibt)
MAX_SPEED_MS = 140.0       # 504 km/h: anything faster is a glitch (tow, rejoin)
BOARD_EVERY_S = 1.0
LINEUP_EVERY_S = 10.0
TRK_IN_STALL = 1           # irsdk_TrkLoc: the car is in its pit stall
TRK_OFF_TRACK, TRK_ON_TRACK = 0, 3   # irsdk_TrkLoc (2: approaching the pits)
TRK_NOT_IN_WORLD = -1      # irsdk_TrkLoc: in the garage, or not in the session
MAX_OFF_TRACK_S = 1.0      # a lap for the outline: off track at most this long (a kerb, not a trip across the grass)
OUTLINES_PER_SESSION = 3   # clean laps sent per session; the hub keeps the one that closed best
SECTOR_GAP_S = 0.5         # sector times: frames further apart than this spoil the lap's sectors
SECTOR_SUM_S = 0.25        # a lap's sectors count if they add up to its time within this
LOCAL_SESSION_S = 10       # an offline session's ID: the wall-clock second it started, in steps of this


def _int(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def _at(arr, i):
    return arr[i] if arr is not None and 0 <= i < len(arr) else None


def sector_starts(split_time_info):
    """iRacing's sectors (session info `SplitTimeInfo.Sectors`): where each starts, as lap progress
    (0.0 first; VIR has 6, Monza 5, the Red Bull Ring 3). None if there are fewer than 2 or they
    don't make sense."""
    try:
        starts = sorted(float(s["SectorStartPct"]) for s in (split_time_info or {}).get("Sectors") or [])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if len(starts) < 2 or starts[0] != 0.0 or starts[-1] >= 1.0 or any(b - a < 0.005 for a, b in zip(starts, starts[1:])):
        return None
    return [round(s, 6) for s in starts]


def new_lap_time(v, before, cross_dt):
    """iRacing's time for the lap that just ended, once it's there: a CarIdxLastLapTime that changed
    since just before the line (`before`) and fits the time between the crossings. Else None: until
    ~1.6 s after the line it's still the previous lap's (Watkins Glen 2026-12-28: read after 1 s,
    27 laps had the time of the lap before)."""
    if v and v > 0 and v != before and (cross_dt is None or abs(v - cross_dt) < 1.0):
        return round(v, 3)
    return None


def own_lap_time(sec, cross_dt):
    """A lap's time when iRacing's didn't come (or was the same to the digit): the sectors' sum
    (interpolated, within ~10 ms), else the time between the frames that saw the crossings."""
    return round(sum(sec), 3) if sec else round(cross_dt, 3) if cross_dt else None


class FieldBoard:
    """Every car as everyone sees it, for the Race tab: the leaderboard once a second and the line-up
    every 10 s (both in the snapshot), and each car's laps as `olap` messages, with the lap's top
    speed from its lap progress (live telemetry has no other car's speed) and its sector times
    (iRacing's sectors, each crossing interpolated between two frames). For the driving PC's own
    car (`own`: its index and Speed) also each sector's lowest and highest speed."""

    def __init__(self):
        self.cars = {}                 # idx -> what we saw of that car this lap
        self.board_at = self.lineup_at = -1e9
        self.lineup_sig = None
        self.done = {}                 # idx -> {lap: the olap as sent}, the last few (lap_info)

    @staticmethod
    def racing_cars(drivers):
        return {i: d for i, d in drivers.items() if not d.get("CarIsPaceCar") and not d.get("IsSpectator")}

    def lap_info(self, idx, lap):
        """What the board sent about a car's lap (sectors, top speed), if it has: for the team's lap."""
        return self.done.get(idx, {}).get(lap)

    def tick(self, t, drivers, lcs, pct, onpit, surf, lastlap, caution, track_m, sectors=None, own=None):
        out = []
        for idx, d in self.racing_cars(drivers).items():
            lc, p = _at(lcs, idx), _at(pct, idx)
            s = self.cars.get(idx)
            if lc is None or lc < 0 or p is None or p < 0:        # not on track (garage, disconnected)
                if s:
                    s["hist"].clear()
                    s["sp"] = None
                continue
            on_pit, in_stall = bool(_at(onpit, idx)), _at(surf, idx) == TRK_IN_STALL
            if s is None:
                s = self.cars[idx] = {"lc": lc, "hist": [], "pending": [], "cross_t": None, "full": False,
                                      "vmax": 0.0, "pit": on_pit, "stall": in_stall, "caution": caution,
                                      "sp": None, "t0": None, "marks": [], "spd": [], "cur": None, "done": None,
                                      "last": None}
            speed = own[1] if own and own[0] == idx and isinstance(own[1], (int, float)) else None
            self._sectors(s, t, p, sectors, speed, track_m)
            if lc == s["lc"] + 1:                                  # crossed the line
                s["pending"].append((t, {
                    "type": "olap", "idx": idx, "lap": lc, "driver": d.get("UserName"),
                    "pit": s["pit"] or on_pit, "stall": s["stall"], "caution": s["caution"] or caution,
                    "vmax": round(s["vmax"] * 3.6, 1) if s["vmax"] else None, "full": s["full"],
                    "_cross_dt": t - s["cross_t"] if s["cross_t"] is not None else None, "_before": s["last"]}))
                s.update(lc=lc, cross_t=t, full=True, vmax=0.0, pit=on_pit, stall=in_stall, caution=caution)
            elif lc != s["lc"]:                                    # jumped (reset, tow, rejoin): start clean
                s.update(lc=lc, cross_t=None, full=False, vmax=0.0, pit=on_pit, stall=in_stall, caution=caution)
                s["hist"].clear()
            s["pit"] = s["pit"] or on_pit
            s["stall"] = s["stall"] or in_stall
            s["caution"] = s["caution"] or caution
            prog, h = lc + p, s["hist"]
            if h and (prog < h[-1][1] or t - h[-1][0] > 0.5):     # went backwards, or we missed frames
                h.clear()
            h.append((t, prog))
            while len(h) > 2 and t - h[1][0] >= SPEED_WINDOW_S:
                h.pop(0)
            if track_m and not on_pit and t - h[0][0] >= SPEED_WINDOW_S - 1e-6:
                v = (prog - h[0][1]) * track_m / (t - h[0][0])
                if v <= MAX_SPEED_MS:
                    s["vmax"] = max(s["vmax"], v)
                else:
                    h.clear()
            s["last"] = _at(lastlap, idx)
            keep = []
            for cross_t, rec in s["pending"]:                      # sent once iRacing has the lap's time
                v = new_lap_time(s["last"], rec["_before"], rec["_cross_dt"])
                if t < cross_t + (OLAP_DELAY_S if v else LAP_TIME_WAIT_S):
                    keep.append((cross_t, rec))
                    continue
                cross_dt = rec.pop("_cross_dt")
                del rec["_before"]
                done = s["done"] if s["done"] and abs(s["done"]["t"] - cross_t) <= OLAP_DELAY_S else None
                rec["time"] = v or own_lap_time(done and done["sec"], cross_dt)
                # the sectors of the lap that ended at this line crossing, if they add up to its time
                if done and abs(sum(done["sec"]) - rec["time"]) <= SECTOR_SUM_S:
                    rec["sec"] = done["sec"]
                    if done.get("smin"):
                        rec["smin"], rec["smax"] = done["smin"], done["smax"]
                out.append(rec)
                kept = self.done.setdefault(idx, {})
                kept[rec["lap"]] = rec
                for k in sorted(kept)[:-3]:
                    del kept[k]
            s["pending"] = keep
        return out

    @staticmethod
    def _sectors(s, t, p, starts, speed, track_m):
        """Sector times from lap progress: where the car crosses a sector's start (or the line) is
        interpolated between this frame and the one before. A lap's sectors count only if every
        crossing was seen from the line to the line, without a gap in the frames or a jump (reset,
        tow); the finished lap goes into s["done"] with the line's time. With `speed` (the driving
        PC's own car, m/s) each sector's lowest and highest speed in km/h too."""
        prev, s["sp"] = s["sp"], (t, p)
        if not starts:
            return
        spoil = prev is None or not 0 < t - prev[0] <= SECTOR_GAP_S
        if not spoil:
            t0, p0 = prev
            p1 = p + 1.0 if p0 > 0.9 and p < 0.1 else p            # over the line
            fast = (p1 - p0) * track_m / (t - t0) > MAX_SPEED_MS if track_m else p1 - p0 > 0.05
            spoil = p1 < p0 - 1e-4 or fast
        if spoil:
            s["t0"], s["marks"], s["spd"], s["cur"] = None, [], [], None
            return
        bounds = [b for b in starts[1:] + [1.0] + [1.0 + b for b in starts[1:]] if p0 < b <= p1]
        for b in bounds:
            tb = t0 + (b - p0) / (p1 - p0) * (t - t0)
            if b == 1.0:                                           # the line: a lap ends, the next begins
                if s["t0"] is not None and len(s["marks"]) == len(starts) - 1:
                    edges = [s["t0"]] + s["marks"] + [tb]
                    done = {"t": tb, "sec": [round(b2 - a2, 3) for a2, b2 in zip(edges, edges[1:])]}
                    spd = s["spd"] + ([s["cur"]] if s["cur"] else [])
                    if len(spd) == len(starts) and all(spd):
                        done["smin"] = [round(x[0] * 3.6, 1) for x in spd]
                        done["smax"] = [round(x[1] * 3.6, 1) for x in spd]
                    s["done"] = done
                s["t0"], s["marks"], s["spd"], s["cur"] = tb, [], [], None
            elif s["t0"] is not None:
                s["marks"].append(tb)
                s["spd"].append(s["cur"])
                s["cur"] = None
        if speed is not None and s["t0"] is not None and 0 <= speed <= MAX_SPEED_MS:
            c = s["cur"]
            s["cur"] = (min(c[0], speed), max(c[1], speed)) if c else (speed, speed)

    def snap_parts(self, wall, t, drivers, lcs, pct, onpit, surf, pos, cpos, lastlap, best, f2):
        """The leaderboard (every BOARD_EVERY_S) and the line-up (every LINEUP_EVERY_S, or when
        it changes) to add to a snapshot."""
        out, cars = {}, self.racing_cars(drivers)
        if wall - self.board_at >= BOARD_EVERY_S:
            self.board_at = wall
            idxs = sorted(cars)

            def arr(a, nd=None, cast=None):
                vals = [_at(a, i) for i in idxs]
                if cast:
                    return [cast(v) if v is not None else None for v in vals]
                return [round(v, nd) if isinstance(v, float) and nd is not None else v for v in vals]
            out["board"] = {"t": round(t, 2), "idx": idxs, "lc": arr(lcs), "pct": arr(pct, 4),
                            "pos": arr(pos), "cpos": arr(cpos), "last": arr(lastlap, 3), "best": arr(best, 3),
                            "f2": arr(f2, 3), "pit": arr(onpit, cast=int),
                            "stall": [1 if _at(surf, i) == TRK_IN_STALL else 0 for i in idxs]}
        lineup = []
        for i in sorted(cars):
            d, col = cars[i], cars[i].get("CarClassColor")
            try:
                color = f"#{int(col):06x}" if col is not None else None
            except (TypeError, ValueError):
                color = None
            lineup.append({"idx": i, "num": d.get("CarNumber"), "driver": d.get("UserName"),
                           "team": d.get("TeamName"), "car": d.get("CarScreenName"), "car_path": d.get("CarPath"),
                           "class": d.get("CarClassShortName"), "color": color})
        sig = json.dumps(lineup, sort_keys=True)
        if sig != self.lineup_sig or wall - self.lineup_at >= LINEUP_EVERY_S:
            self.lineup_sig, self.lineup_at = sig, wall
            out["lineup"] = lineup
        return out


def _interp(ps, pts, q):
    """The point at lap progress q, between the samples (ps ascending)."""
    import bisect
    k = bisect.bisect_left(ps, q)
    if k <= 0:
        return pts[0] if ps and abs(ps[0] - q) < 1e-9 else None
    if k >= len(ps):
        return None
    f = (q - ps[k - 1]) / (ps[k] - ps[k - 1]) if ps[k] > ps[k - 1] else 0.0
    return (pts[k - 1][0] + f * (pts[k][0] - pts[k - 1][0]), pts[k - 1][1] + f * (pts[k][1] - pts[k - 1][1]))


def track_outline(samples, track_m=None, n=500):
    """One lap of (session time, lap progress, VelocityX, VelocityY, Yaw[, YawNorth]), the last
    sample past progress + 1: integrated into the lap's path (car-frame velocity turned by the
    heading), the closing error spread over the lap, resampled to n points at even lap progress.
    None if the lap doesn't close well (> 2 % of its length) or its length is off the track's by
    > 5 %. With YawNorth (a compass heading, so YawNorth + Yaw is the same all lap: checked on a
    real .ibt) the points are turned so x = east, y = north ("north": True)."""
    if len(samples) < 50:
        return None
    pts, x, y = [(0.0, 0.0)], 0.0, 0.0
    for a, b in zip(samples, samples[1:]):
        dt = b[0] - a[0]
        turn = (b[4] - a[4] + math.pi) % (2 * math.pi) - math.pi
        h = a[4] + turn / 2
        vx, vy = (a[2] + b[2]) / 2, (a[3] + b[3]) / 2
        x += (vx * math.cos(h) - vy * math.sin(h)) * dt
        y += (vx * math.sin(h) + vy * math.cos(h)) * dt
        pts.append((x, y))
    ps = [s[1] for s in samples]
    p0 = ps[0]
    end = _interp(ps, pts, p0 + 1.0)
    if end is None:
        return None
    ex, ey = end
    closure = math.hypot(ex, ey)
    pts = [(px - ex * (p - p0), py - ey * (p - p0)) for (px, py), p in zip(pts, ps)]
    length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b, p in zip(pts, pts[1:], ps[1:]) if p <= p0 + 1.0)
    if not length or closure > 0.02 * length or (track_m and abs(length - track_m) > 0.05 * track_m):
        return None
    north = _north(samples)
    turn = math.pi / 2 - north if north is not None else 0.0
    ct, st = math.cos(turn), math.sin(turn)
    out = []
    for k in range(n):
        q = k / n
        q = q + 1.0 if q < p0 else q
        px, py = _interp(ps, pts, q)
        out.append([round(px * ct - py * st, 1), round(px * st + py * ct, 1)])
    return {"len_m": round(length, 1), "closure_m": round(closure, 1), "north": north is not None, "points": out}


def _north(samples, spread=math.radians(2)):
    """YawNorth + Yaw over the lap (the sim's frame against the compass), None if a sample has no
    YawNorth or it doesn't hold within `spread`."""
    a = [s[4] + s[5] for s in samples if len(s) > 5 and s[5] is not None]
    if not a or len(a) != len(samples):
        return None
    c = math.atan2(sum(math.sin(x) for x in a), sum(math.cos(x) for x in a))
    if max(abs((x - c + math.pi) % (2 * math.pi) - math.pi) for x in a) > spread:
        return None
    return c


class TrackRecorder:
    """The track's outline from the driving car's speed and heading over a clean lap (live
    telemetry has no positions on a map). On a real .ibt's flying lap, integrated at 10 Hz, this
    was within 1.3 m of the GPS track; its out-lap was 10 s off track and 51 m off the racing line,
    so a lap only counts if it was off track for at most MAX_OFF_TRACK_S. Only on the driving PC;
    up to OUTLINES_PER_SESSION per session (`trackmap`)."""

    MAX_SAMPLES = 30_000

    def __init__(self):
        self.lap, self.closing, self.clean, self.prev, self.sent = [], None, False, None, 0
        self.off_s = self.closing_off_s = 0.0

    def tick(self, t, pct, vx, vy, yaw, on_pit, on_track, track_m, surface=TRK_ON_TRACK, north=None):
        if self.sent >= OUTLINES_PER_SESSION:
            return None
        if None in (pct, vx, vy, yaw) or pct < 0:
            self.clean, self.closing = False, None
            return None
        prev, self.prev = self.prev, (t, pct)
        smp = (t, pct, vx, vy, yaw, north)
        off = surface == TRK_OFF_TRACK
        bad = (on_pit or not on_track or (surface is not None and surface not in (TRK_ON_TRACK, TRK_OFF_TRACK))
               or (prev is not None and t - prev[0] > 0.5))
        if off and prev is not None:
            self.off_s += t - prev[0]
            if self.closing is not None:
                self.closing_off_s += t - prev[0]
        if prev is not None and prev[1] > 0.9 and pct < 0.1:            # crossed the line
            if self.clean and not bad and self.lap and self.off_s <= MAX_OFF_TRACK_S:
                self.closing, self.closing_off_s = self.lap + [(t, pct + 1.0, vx, vy, yaw, north)], self.off_s
            self.lap, self.clean, self.off_s = [smp], not bad, 0.0
        else:
            if bad or (prev is not None and (pct < prev[1] - 1e-4 or pct - prev[1] > 0.02)):
                self.clean, self.closing = False, None
            if self.closing is not None and self.closing_off_s > MAX_OFF_TRACK_S:
                self.closing = None
            if self.lap:
                self.lap.append(smp)
                if len(self.lap) > self.MAX_SAMPLES:
                    self.lap, self.clean = [], False
            if self.closing is not None:                                # past the line: close the lap
                self.closing.append((t, pct + 1.0, vx, vy, yaw, north))
                if pct >= self.closing[0][1]:
                    out, self.closing = track_outline(self.closing, track_m), None
                    if out:
                        self.sent += 1
                        return out
        return None


class TeamAgent:
    """Turns iRacing telemetry into hub messages. tick() is called ~10x per second."""

    def __init__(self, name, snap_every=0.5):
        self.name = name
        self.agent_id = secrets.token_hex(4)
        self.snap_every = snap_every
        self.last_snap = -1e9
        self.session = None            # (sub, session_num, car)
        self.local = None              # an offline session's own ID (session_sub)
        self._split_info, self._sectors = None, None   # SplitTimeInfo as last read, its sector starts
        self._reset_laps()
        self.recent = {}               # car idx -> recent distinct lap times (public)
        self.last_seen_lap = {}
        self.green_t = None
        self.driving = False           # this PC's user is in the car (set every tick)
        self.in_car = False            # IsOnTrack on this PC: its driver sits in a car on the track
        self.race_running = False      # a race session between getting in the cars and the flag
        self.board = FieldBoard()      # every car (the Race tab)
        self.recorder = TrackRecorder()
        self.warned = set()

    def _warn_once(self, what, e):
        """The Race tab's parts never stop the rest of the agent; say once what went wrong."""
        if what not in self.warned:
            self.warned.add(what)
            print(f"!! {what} stopped working ({type(e).__name__}: {e}); fuel, laps and stops carry on",
                  file=sys.stderr, flush=True)

    def _reset_laps(self):
        self.prev_lc = None
        self.cross_t = None
        self.lap_fuel0 = None
        self.lap_inc0 = None
        self.lap_pit = False
        self.lap_caution = False
        self.pending = []
        self.prev_last = None           # our CarIdxLastLapTime a frame ago
        self.was_driver = False
        self.prev_pit = None
        self.prev_in_world = True
        self.pit_open = False                   # an "in" was sent and its "out" not yet
        self.stall_s = 0.0
        self.prev_t = None
        self.black_t = None                     # when our car last had the black flag (a penalty to serve)
        self.pit_t = None                       # when the open visit began

    # ---- helpers ----------------------------------------------------------------
    def session_sub(self, wi, snum, car, t, wall):
        """The session's ID for the hub: iRacing's subsession ID. An offline session (testing, a
        race against the AI) has none (0), so on the hub every one was the same session: Offline
        Testing on 21, 22 and 23 Dec 2026, by two drivers, became one with the laps on top of each
        other. Such a session gets one of its own: minus the wall-clock second it started (in
        steps of LOCAL_SESSION_S, so an agent restarted during it finds the same), new when the
        session time goes back (iRacing started again), or the track, car or session changes."""
        sub = int(wi.get("SubSessionID") or 0)
        if sub:
            self.local = None
            return sub
        here = (snum, car, wi.get("TrackName"))
        loc = self.local
        if loc is None or loc["here"] != here or t < loc["t"] - 5.0:
            new = -int(round((wall - t) / LOCAL_SESSION_S)) * LOCAL_SESSION_S
            if loc is not None and new == loc["id"]:
                new -= LOCAL_SESSION_S                  # never the one before, however soon after it
            loc = self.local = {"here": here, "id": new}
        loc["t"] = t
        return loc["id"]

    def own_session(self, msgs):
        """The opponents' predictor's messages (FieldWatcher) under the same session ID as ours."""
        if self.local:
            for m in msgs:
                if m.get("sub") == 0:
                    m["sub"] = self.local["id"]
        return msgs

    def _track_lap_times(self, lastlap):
        for i, v in enumerate(lastlap):
            if v and v > 0 and self.last_seen_lap.get(i) != v:
                self.last_seen_lap[i] = v
                self.recent.setdefault(i, []).append(v)
                del self.recent[i][:-6]

    def _avg_lap(self, idx):
        vals = self.recent.get(idx) or []
        if not vals:
            return None
        best = min(vals)
        vals = [v for v in vals if v < best * 1.10][-5:]
        return statistics.median(vals)

    # ---- main -------------------------------------------------------------------
    def tick(self, ir, wall):
        di, wi, si = _get(ir, "DriverInfo"), _get(ir, "WeekendInfo"), _get(ir, "SessionInfo")
        t = _get(ir, "SessionTime")
        lcs = _get(ir, "CarIdxLapCompleted")
        if not di or not wi or t is None or lcs is None:
            return []
        car = int(di.get("DriverCarIdx", -1))
        if car < 0:
            return []
        snum = int(_get(ir, "SessionNum", 0))
        sub = self.session_sub(wi, snum, car, t, wall)
        if (sub, snum, car) != self.session:
            self.session = (sub, snum, car)
            self._reset_laps()
            self.green_t = None
            self.board, self.recorder = FieldBoard(), TrackRecorder()
        stype = "?"
        for s in (si or {}).get("Sessions", []) or []:
            if s.get("SessionNum") == snum:
                stype = s.get("SessionType", "?")
        drivers = {int(d["CarIdx"]): d for d in di.get("Drivers", []) or []}
        me = drivers.get(car, {})
        my_id = di.get("DriverUserID")
        fuel = _get(ir, "FuelLevel")
        on_track = bool(_get(ir, "IsOnTrack", False))
        # you drive when the car's current driver is you; "in the car with fuel" as a safety net,
        # because a crew member's PC reads 0 fuel and is never on track
        ids_match = my_id is not None and me.get("UserID") is not None and me.get("UserID") == my_id
        driving = ids_match or (on_track and (fuel or 0) > 0)
        self.driving = driving
        role = "driver" if driving else "crew"

        pct = _get(ir, "CarIdxLapDistPct")
        onpit = _get(ir, "CarIdxOnPitRoad")
        pos = _get(ir, "CarIdxPosition")
        cpos = _get(ir, "CarIdxClassPosition")
        lastlap = _get(ir, "CarIdxLastLapTime")
        best = _get(ir, "CarIdxBestLapTime")
        self._track_lap_times(lastlap or [])
        state = int(_get(ir, "SessionState", 0))
        self.in_car = on_track
        self.race_running = stype.lower().startswith("race") and 1 <= state <= STATE_RACING
        flags = int(_get(ir, "SessionFlags", 0) or 0)
        caution = bool(flags & FLAG_CAUTION)
        # a black flag: the driver's own SessionFlags, or the car's in CarIdxSessionFlags (every PC)
        if black_flag([flags if driving else 0], 0) or black_flag(_get(ir, "CarIdxSessionFlags"), car):
            self.black_t = t
        if self.green_t is None and state >= STATE_RACING and stype.lower().startswith("race"):
            self.green_t = t

        lc = lcs[car]
        our_prog = lc + pct[car] if lc is not None and lc >= 0 and pct and pct[car] >= 0 else None
        cond = self._conditions(ir, car, driving)
        car_on_pit = bool(onpit[car]) if onpit else False
        surf = _get(ir, "CarIdxTrackSurface")
        car_surf = _at(surf, car)
        in_world = car_surf != TRK_NOT_IN_WORLD           # not reported (None): as if it is
        msgs = []

        # ---- pit road in/out: explicit events, so a dropped snapshot can't lose a stop ----
        dt = t - self.prev_t if self.prev_t is not None else 0.0
        self.prev_t = t
        # A car that appears in its stall (from the garage, a reset) didn't drive in: outside a race
        # that's no stop (in a race a tow is, with its repairs). A visit ends when the car leaves
        # pit road or the world; in the garage the sim reads 0 fuel, so that end has no reading.
        appeared = not self.prev_in_world or car_surf == TRK_IN_STALL
        counts = stype.lower().startswith("race") or not appeared
        ev = None
        if state != STATE_RACING:               # not the drive from the pits to the grid, nor after the flag
            self.pit_open = False
        elif self.prev_pit is None:             # started during a stop: its end still counts
            self.pit_open = car_on_pit and in_world and counts
        elif car_on_pit and not self.prev_pit and counts:
            ev = {"type": "pit", "phase": "in"}
            self.pit_open, self.stall_s, self.pit_t = True, 0.0, t
        elif self.pit_open and (not car_on_pit or not in_world):
            ev = {"type": "pit", "phase": "out", "stall_s": round(self.stall_s, 1)}
            self.pit_open = False
        if ev and self.black_t is not None and self.black_t >= (self.pit_t if self.pit_t is not None else t) - PENALTY_SEEN_S:
            ev["penalty"] = True                # black flag shortly before the visit or during it: served
            if ev["phase"] == "out":
                self.black_t = None             # it says nothing about the next visit
        if ev:
            ev.update(t=t, progress=round(our_prog, 4) if our_prog is not None else None, driver=me.get("UserName"),
                      fuel=round(fuel, 3) if driving and in_world and fuel is not None else None)
            msgs.append(self._stamp(ev, role, sub, snum, car, wall))
        self.prev_pit = car_on_pit
        self.prev_in_world = in_world
        if car_on_pit and driving and bool(_get(ir, "PlayerCarInPitStall", False)) and 0 < dt < 2:
            self.stall_s += dt

        # ---- laps ---------------------------------------------------------------
        team_inc = _get(ir, "PlayerCarTeamIncidentCount") if driving else None
        if driving != self.was_driver:          # handed over / took over mid-lap: this lap is partial
            self.lap_fuel0 = None
            self.lap_inc0 = None
            self.was_driver = driving
        if lc is not None and lc >= 0:
            if self.prev_lc is None:
                self.prev_lc, self.cross_t = lc, None
            elif lc == self.prev_lc + 1:
                rec = {"type": "lap", "lap": lc, "driver": me.get("UserName"), "t": t,
                       "pit": self.lap_pit or car_on_pit, "caution": self.lap_caution or caution,
                       "compound": cond["compound"], "wet": cond["declared_wet"],
                       "_cross_dt": (t - self.cross_t) if self.cross_t is not None else None,
                       "_before": self.prev_last}
                if driving:
                    if self.lap_fuel0 is not None and fuel is not None:
                        rec.update(fuel_start=round(self.lap_fuel0, 3), fuel_end=round(fuel, 3),
                                   fuel_used=round(self.lap_fuel0 - fuel, 3), partial=False)
                    else:
                        rec["partial"] = True
                    if self.lap_inc0 is not None and team_inc is not None:
                        rec["incidents"] = int(team_inc) - int(self.lap_inc0)
                self.pending.append((t, rec))
                self.prev_lc, self.cross_t = lc, t
                self.lap_pit, self.lap_caution = car_on_pit, caution
                self.lap_fuel0 = fuel if driving else None
                self.lap_inc0 = team_inc if driving else None
            elif lc != self.prev_lc:            # jumped (reset, tow, rejoin): start clean
                self.prev_lc, self.cross_t = lc, None
                self.lap_fuel0, self.lap_inc0 = None, None
        self.lap_pit = self.lap_pit or car_on_pit
        self.lap_caution = self.lap_caution or caution
        # ---- every car, and the track's outline (Race tab): never stops the rest ----
        track_m = (parse_num(wi.get("TrackLength"), 0) or 0) * 1000
        try:
            own = (car, _get(ir, "Speed")) if driving else None
            for rec in self.board.tick(t, drivers, lcs, pct, onpit, surf, lastlap, caution, track_m,
                                       sectors=self._sector_starts(ir), own=own):
                msgs.append(self._stamp(rec, role, sub, snum, car, wall))
        except Exception as e:                  # noqa: BLE001 - see _warn_once
            self._warn_once("the leaderboard", e)
        # laps are sent once iRacing has their time (new_lap_time), with the sectors and top speed the
        # board has for that lap
        self.prev_last = _at(lastlap, car)
        keep = []
        for cross_t, rec in self.pending:
            v = new_lap_time(self.prev_last, rec["_before"], rec["_cross_dt"])
            if t < cross_t + (OLAP_DELAY_S if v else LAP_TIME_WAIT_S):
                keep.append((cross_t, rec))
                continue
            cross_dt = rec.pop("_cross_dt")
            del rec["_before"]
            info = self.board.lap_info(car, rec["lap"]) or {}
            v = v or own_lap_time(info.get("sec"), cross_dt)
            if v:
                rec["lap_time"] = v
            for k in ("sec", "smin", "smax", "vmax"):
                if info.get(k) is not None:
                    rec[k] = info[k]
            msgs.append(self._stamp(rec, role, sub, snum, car, wall))
        self.pending = keep
        if driving:
            try:
                yaw, north = _get(ir, "Yaw"), _get(ir, "YawNorth")
                if north is None and yaw is not None:
                    # YawNorth + Yaw is the session's TrackNorthOffset (4.27 rad on the VIR .ibt, as measured)
                    off = parse_num(wi.get("TrackNorthOffset"), None)
                    north = off - yaw if off is not None else None
                tm = self.recorder.tick(t, pct[car] if pct else None, _get(ir, "VelocityX"), _get(ir, "VelocityY"),
                                        yaw, car_on_pit, on_track, track_m, _at(surf, car), north=north)
                if tm:
                    tm.update(type="trackmap", track=self._track_name(wi), track_path=wi.get("TrackName"),
                              track_id=wi.get("TrackID"))
                    msgs.append(self._stamp(tm, role, sub, snum, car, wall))
            except Exception as e:              # noqa: BLE001
                self._warn_once("the track map", e)

        # ---- snapshot -------------------------------------------------------------
        if wall - self.last_snap >= self.snap_every:
            self.last_snap = wall
            snap = self._snap(ir, di, wi, stype, me, drivers, role, driving, t, our_prog, car, car_on_pit,
                              pos, cpos, lastlap, best, lcs, pct, state, caution, fuel, sub, snum, wall)
            snap["race"].update(cond)
            try:
                snap.update(self.board.snap_parts(wall, t, drivers, lcs, pct, onpit, surf, pos, cpos,
                                                  lastlap, best, _get(ir, "CarIdxF2Time")))
            except Exception as e:              # noqa: BLE001
                self._warn_once("the leaderboard", e)
            msgs.append(snap)
        return msgs

    @staticmethod
    def _conditions(ir, car, driving):
        """The weather as the sim says it: wet track (irsdk_TrackWetness: 1 dry .. 7 extremely wet,
        0 unknown), rain at the start/finish line (0..1), declared wet (rain tyres allowed), our
        car's tyres (0 dry, 1 wet; CarIdxTireCompound, public; the driver's own reading else)."""
        wet = _get(ir, "TrackWetness")
        precip = _get(ir, "Precipitation")
        declared = _get(ir, "WeatherDeclaredWet")
        comp = _at(_get(ir, "CarIdxTireCompound"), car)
        if (comp is None or comp < 0) and driving:
            comp = _get(ir, "PlayerTireCompound")
        ok = lambda v, hi: isinstance(v, (int, float)) and math.isfinite(v) and 0 <= v <= hi   # noqa: E731
        return {"wetness": int(wet) if ok(wet, 7) and wet > 0 else None,
                "precip": round(float(precip), 3) if ok(precip, 1) else None,
                "declared_wet": bool(declared) if declared is not None else None,
                "compound": int(comp) if ok(comp, 9) else None}

    def _sector_starts(self, ir):
        """iRacing's sectors for this track (sector_starts), read again when the session info changes."""
        info = _get(ir, "SplitTimeInfo")
        if info is not self._split_info:
            self._split_info, self._sectors = info, sector_starts(info)
        return self._sectors

    @staticmethod
    def _inc_limits(wi):
        o = (wi or {}).get("WeekendOptions") or {}
        return {"inc_limit": inc_limit(o.get("IncidentLimit")), "inc_warn": inc_limit(o.get("IncidentWarningInitialLimit")),
                "inc_warn_every": inc_limit(o.get("IncidentWarningSubsequentLimit")),
                "team_racing": bool(parse_num(wi.get("TeamRacing"), 0)) if wi else None}

    @staticmethod
    def _track_name(wi):
        return " - ".join(x for x in (wi.get("TrackDisplayName"), wi.get("TrackConfigName")) if x)

    def _stamp(self, m, role, sub, snum, car, wall):
        m.update({"from": self.name, "agent_id": self.agent_id, "role": role, "sub": sub,
                  "session_num": snum, "car": car, "wall": wall, "ver": CODE_VERSION})
        return m

    def _finish(self, ir, car, our_prog, lcs, pct, pos):
        """When the race ends for us: our lap count at the chequered flag, the leader's, how many
        seconds until the leader takes the flag, and whether time or laps decide the end."""
        prog = {i: lcs[i] + pct[i] for i in range(len(lcs)) if lcs[i] is not None and lcs[i] >= 0 and pct[i] >= 0}
        if not prog or our_prog is None:
            return {}
        leader = next((i for i in prog if pos and pos[i] == 1), None)
        if leader is None:
            leader = max(prog, key=prog.get)
        lprog = prog[leader]
        lavg = self._avg_lap(leader)
        lf, kind = None, None
        laps_rem = _get(ir, "SessionLapsRemainEx")
        if laps_rem is not None and 0 <= laps_rem < LAPS_UNLIMITED:
            lf, kind = int(lcs[leader]) + int(laps_rem), "laps"
        trem = _get(ir, "SessionTimeRemain")
        if trem is not None and 0 <= trem < 86400 * 2 and lavg:
            tf = math.ceil(lprog + trem / lavg)
            if lf is None or tf < lf:
                lf, kind = tf, "time"
        if lf is None:
            return {}
        out = {"leader_finish": float(lf), "finish_kind": kind}
        ttf = (lf - lprog) * lavg if lavg else None
        if ttf is not None:
            out["finish_in_s"] = round(ttf, 1)
        if leader == car:
            out["finish"] = float(lf)
            return out
        oavg = self._avg_lap(car) or lavg
        if ttf is not None and oavg:
            out["finish"] = float(min(lf, math.ceil(our_prog + ttf / oavg)))
        return out

    def _snap(self, ir, di, wi, stype, me, drivers, role, driving, t, our_prog, car, car_on_pit,
              pos, cpos, lastlap, best, lcs, pct, state, caution, fuel, sub, snum, wall):
        fin = self._finish(ir, car, our_prog, lcs, pct, pos)
        trem = _get(ir, "SessionTimeRemain")
        laps_rem = _get(ir, "SessionLapsRemainEx")
        m = {"type": "snap", "t": t,
             "meta": {"track": self._track_name(wi), "track_path": wi.get("TrackName"), "track_id": wi.get("TrackID"),
                      "track_len_m": (parse_num(wi.get("TrackLength"), 0) or 0) * 1000,
                      "car_name": me.get("CarScreenName"), "car_path": me.get("CarPath"),
                      "car_number": me.get("CarNumber"),
                      "team": me.get("TeamName"), "car_class": me.get("CarClassShortName"),
                      "current_driver": me.get("UserName"), "session_type": stype,
                      "sectors": self._sector_starts(ir),
                      # the session's incident limits (iRacing's settings): disqualified at IncidentLimit,
                      # a penalty at IncidentWarningInitialLimit and every IncidentWarningSubsequentLimit after
                      **self._inc_limits(wi)},
             "race": {"state": state, "caution": caution,
                      "time_remain": trem if trem is not None and 0 <= trem < 86400 * 2 else None,
                      "laps_remain": laps_rem if laps_rem is not None and 0 <= laps_rem < LAPS_UNLIMITED else None,
                      "our_prog": round(our_prog, 4) if our_prog is not None else None,
                      "pos": pos[car] if pos else None, "class_pos": cpos[car] if cpos else None,
                      "on_pit_road": car_on_pit,
                      "last_lap": lastlap[car] if lastlap and lastlap[car] > 0 else None,
                      "best_lap": best[car] if best and best[car] > 0 else None,
                      "avg_lap": self._avg_lap(car), "finish": fin.get("finish"),
                      "leader_finish": fin.get("leader_finish"), "finish_in_s": fin.get("finish_in_s"),
                      "finish_kind": fin.get("finish_kind"), "green_t": self.green_t,
                      # the team's and the driver's incidents as the session info has them (any PC)
                      "team_inc": _int(me.get("TeamIncidentCount")), "drv_inc": _int(me.get("CurDriverIncidentCount"))}}
        if driving:
            tank = parse_num(di.get("DriverCarFuelMaxLtr"))
            pctl = norm_pct(di.get("DriverCarMaxFuelPct"))
            m["priv"] = {"fuel": round(fuel, 3) if fuel is not None else None,
                         "tank_l": tank, "fuel_limit": pctl,
                         "usable": round(tank * (pctl if pctl is not None else 1.0), 2) if tank else None,
                         "in_stall": bool(_get(ir, "PlayerCarInPitStall", False)),
                         "on_track": bool(_get(ir, "IsOnTrack", False)),
                         "incidents_team": _get(ir, "PlayerCarTeamIncidentCount"),
                         "incidents_me": _get(ir, "PlayerCarMyIncidentCount"),
                         "repair_s": _get(ir, "PitRepairLeft"), "opt_repair_s": _get(ir, "PitOptRepairLeft"),
                         "fast_repairs_used": _get(ir, "FastRepairUsed"),
                         # the pit menu (set by the crew chief or the driver): fuel to add, ticks
                         "pit_sv_fuel": _get(ir, "PitSvFuel"), "pit_sv_flags": _get(ir, "PitSvFlags"),
                         "speed": _get(ir, "Speed")}
        return self._stamp(m, role, sub, snum, car, wall)


RELIABLE = ("lap", "pit", "trackmap", "fev", "olap")   # never dropped while the hub is away (up to the caps)
FIELD_KINDS = ("fev", "olap")         # every car's: many, under their own cap
MAX_TEAM_BACKLOG = 500
MAX_FIELD_BACKLOG = 50_000            # ~7,000 predictions + ~6,000 car laps per race; ~200 bytes each
MAX_BATCH = 500                       # reliable messages per post (the hub takes 1 MB)
CONFIG_EVERY_S = 30.0


def cap_backlog(reliable):
    """Keep the newest messages of each kind within its cap, in their order (the hub relies on it)."""
    drop_team = max(0, sum(1 for m in reliable if m["type"] not in FIELD_KINDS) - MAX_TEAM_BACKLOG)
    drop_field = max(0, sum(1 for m in reliable if m["type"] in FIELD_KINDS) - MAX_FIELD_BACKLOG)
    out = []
    for m in reliable:
        if m["type"] in FIELD_KINDS and drop_field:
            drop_field -= 1
        elif m["type"] not in FIELD_KINDS and drop_team:
            drop_team -= 1
        else:
            out.append(m)
    return out


class HubClient:
    """Sends messages to the hub from a background thread; never blocks the telemetry loop.
    If the hub is unreachable, laps, pit events and the predictor's events are kept and resent;
    old snapshots and field tables are dropped. Also fetches the fuel data for ``track`` every
    30 s; the newest is in ``fuel_config`` as (version, config, car models with data)."""

    def __init__(self, hub_url, key, timeout=3.0):
        self.base = hub_url.rstrip("/")
        self.url = self.base + "/api/push"
        self.key = key
        self.timeout = timeout
        self.q = queue.Queue()
        self.ok = None
        self.sent = 0
        self._queued = 0               # messages handed to send() ...
        self._done = 0                 # ... and those sent (or dropped as outdated)
        self._count = threading.Lock()
        self.track = None              # the session's track: its name ...
        self.track_path = None         # ... and its path (WeekendInfo.TrackName), the hub's key
        self.fuel_config = None
        self.hub_version = None        # the agent code the hub was deployed with (code_version)
        self._cfg_track = None
        self._cfg_at = -1e9
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def close(self, timeout=2.0):
        """Stop sending; whatever is still queued is dropped."""
        self._stop.set()
        self._thread.join(timeout)

    def drain(self, timeout=3.0):
        """Wait (up to timeout) until everything handed to send() has been sent."""
        end = time.monotonic() + timeout
        while time.monotonic() < end and self._done < self._queued:
            time.sleep(0.1)
        return self._done >= self._queued

    def send(self, msgs):
        with self._count:
            self._queued += len(msgs)
        for m in msgs:
            self.q.put(m)

    def _post(self, msgs):
        data = json.dumps({"messages": msgs}).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "X-Team-Key": self.key})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            try:
                self.hub_version = json.loads(r.read() or b"{}").get("agent_version") or self.hub_version
            except (ValueError, AttributeError):
                pass
            return r.status == 200

    def _fetch_config(self):
        track = (self.track, self.track_path) if self.track else None
        if not track or (track == self._cfg_track and time.monotonic() - self._cfg_at < CONFIG_EVERY_S):
            return
        self._cfg_at = time.monotonic()
        headers = {"X-Team-Key": self.key}
        if self.fuel_config and track == self._cfg_track:
            headers["If-None-Match"] = f'"{self.fuel_config[0]}"'
        q = urllib.parse.urlencode({"track": track[0], **({"path": track[1]} if track[1] else {})})
        req = urllib.request.Request(f"{self.base}/api/fuel-config?{q}", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read())
            self.fuel_config = (data["version"], data["config"], data.get("models"))
            self._cfg_track = track
        except urllib.error.HTTPError as e:
            if e.code == 304:
                self._cfg_track = track
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError):
            pass

    def _run(self):
        backlog = []
        while not self._stop.is_set():
            self._fetch_config()
            try:
                backlog.append(self.q.get(timeout=0.5) if not backlog else self.q.get_nowait())
            except queue.Empty:
                pass
            while not self.q.empty():
                backlog.append(self.q.get_nowait())
            if not backlog:
                continue
            before = len(backlog)
            reliable = [m for m in backlog if m["type"] in RELIABLE]          # never dropped
            snaps = [m for m in backlog if m["type"] == "snap"][-2:]         # only the newest matter
            fields = [m for m in backlog if m["type"] in ("field", "cars")][-1:]
            batch = reliable[:MAX_BATCH] + snaps + fields
            try:
                ok = self._post(batch)
            except urllib.error.HTTPError as e:
                ok = False
                if e.code == 401 and self.ok is not False:
                    print("hub says: wrong team key", file=sys.stderr)
            except (urllib.error.URLError, OSError, TimeoutError):
                ok = False
            if ok != self.ok:
                print("hub: connected" if ok else f"hub: can't reach {self.url} - retrying", flush=True)
                self.ok = ok
            if ok:
                self.sent += len(batch)
                backlog = reliable[MAX_BATCH:]
            else:
                backlog = cap_backlog(reliable) + snaps + fields
                self._stop.wait(1.0)
            with self._count:
                self._done += before - len(backlog)


def import_fuel(hub_url, key, path, track=None):
    """Send the fuel data of a pitpredict config file (YAML) to the hub: tank sizes per car
    model, fuel/lap for `track` (default: the hub's current session) and the settings."""
    import yaml                      # comes with pyirsdk

    from fieldstore import DEFAULT_SPEC
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    base, headers = hub_url.rstrip("/"), {"X-Team-Key": key, "Content-Type": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(base + "/api/fuel-config", headers=headers), timeout=5) as r:
        cur = json.loads(r.read())
    track = track or (cur.get("session") or {}).get("track")
    if not track:
        return "no --track given, and the hub has no current session to take the track from"
    doc = cur["doc"]
    for k, v in (data.get("defaults") or {}).items():
        if k in DEFAULT_SPEC and v is not None:
            doc["defaults"][k] = v
    n = 0
    for car, c in (data.get("cars") or {}).items():
        c = c or {}
        model = {k: c[k] for k in ("tank_l", "usable_l", "fill_rate_lps") if c.get(k) is not None}
        if model:
            doc["models"].setdefault(car, {}).update(model)
        if c.get("fuel_per_lap") is not None:
            doc["tracks"].setdefault(track, {})[car] = c["fuel_per_lap"]
            n += 1
    req = urllib.request.Request(base + "/api/fuel-config", method="PUT", headers=headers,
                                 data=json.dumps({"doc": doc, "base": cur["version"]}).encode("utf-8"))
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            version = json.loads(r.read())["version"]
    except urllib.error.HTTPError as e:
        return f"hub refused the fuel data: {json.loads(e.read()).get('error', e.code)}"
    print(f"fuel data sent: {n} car models with fuel/lap for {track!r} (version {version})")
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hub", required=True, help="hub address, e.g. https://teamdash-hub.<tailnet>.ts.net "
                                                 "(a hub on a PC: http://<its address>:8765)")
    ap.add_argument("--key", required=True, help="team key the hub was started with")
    ap.add_argument("--name", default=os.environ.get("USERNAME") or os.environ.get("USER") or "me",
                    help="your name on the dashboard")
    ap.add_argument("--hz", type=float, default=10.0, help="telemetry reads per second")
    ap.add_argument("--no-field", action="store_true", help="don't run the opponents' pit-stop predictor")
    ap.add_argument("--import-fuel", metavar="YAML",
                    help="send the fuel data of a pitpredict config file to the hub, then exit")
    ap.add_argument("--track", help="with --import-fuel: the track (as iRacing names it) the fuel/lap "
                                    "numbers are for; default: the hub's current session")
    ap.add_argument("--no-ibt", action="store_true",
                    help="don't send iRacing's telemetry files (.ibt): neither their laps nor the files")
    ap.add_argument("--ibt-dir", help="iRacing's telemetry folder; default: Documents\\iRacing\\telemetry")
    ap.add_argument("--ibt-rate", type=float, default=DEFAULT_RATE / 1e6,
                    help="MB a second at most to the bucket (default %(default)s)")
    ap.add_argument("--ibt-since", metavar="YYYY-MM-DD",
                    help="also send the telemetry files from this day on (normally only the ones recorded "
                         "after the agent first started)")
    args = ap.parse_args()
    if args.import_fuel:
        return import_fuel(args.hub, args.key, args.import_fuel, args.track)
    try:
        import irsdk
    except ImportError:
        sys.exit("pyirsdk is not installed: uv sync")
    since = None
    if args.ibt_since:
        try:
            since = time.mktime(time.strptime(args.ibt_since, "%Y-%m-%d"))
        except ValueError:
            sys.exit("--ibt-since: a day as YYYY-MM-DD, e.g. 2026-12-01")
    client = HubClient(args.hub, args.key)
    agent = TeamAgent(args.name)
    field = None if args.no_field else FieldWatcher(args.name, agent.agent_id)
    # the telemetry files: a thread of their own, the heavy work in a process of its own
    files = None if args.no_ibt else IbtUploader(args.hub, args.key, folder=args.ibt_dir,
                                                 rate=args.ibt_rate * 1e6, since=since).start()
    ir = irsdk.IRSDK()
    connected = False
    last_role = None
    told_version = False
    told_disk = False
    print(f"agent '{args.name}' -> {args.hub}  (code {CODE_VERSION}, Ctrl+C to stop)\nwaiting for iRacing…")
    try:
        while True:
            if files:
                for line in files.notices():
                    print(line, flush=True)
            if not (ir.is_initialized and ir.is_connected):
                if files:
                    files.gate(False, False)        # iRacing closed: the files may go
                if connected:
                    print("iRacing closed, waiting…")
                    connected = False
                    if field:
                        client.send(agent.own_session(field.close("disconnected")))
                    ir.shutdown()
                ir.startup()
                time.sleep(1)
                continue
            if not connected:
                print("connected to iRacing")
                connected = True
            now = time.time()
            ir.freeze_var_buffer_latest()
            try:
                msgs = agent.tick(ir, now)
                if field:
                    msgs += agent.own_session(field.tick(ir, now, agent.driving))
                if files and agent.in_car and not told_disk and _get(ir, "IsDiskLoggingEnabled") is False:
                    told_disk = True
                    print("iRacing isn't recording telemetry (Alt+L in the car), so there's no .ibt for "
                          "Compare laps", flush=True)
            finally:
                ir.unfreeze_var_buffer_latest()
            if files:
                files.gate(agent.in_car, agent.race_running)
            client.send(msgs)
            if client.hub_version and client.hub_version != CODE_VERSION and not told_version:
                told_version = True
                print(f"!! this agent ({CODE_VERSION}) is not the version the hub runs ({client.hub_version}):\n"
                      f"   stop it (Ctrl+C), run `git pull` in the iracing-pitwall folder, start it again")
            if field:
                client.track, client.track_path = field.track, field.track_path
                fc = client.fuel_config
                if fc and fc[0] != field.cfg_version:
                    field.set_config(fc[1], fc[0])
                    n = fc[2] if fc[2] is not None else len(fc[1].get("cars", {}))
                    print(f"field: fuel data version {fc[0]} from the hub ({n} car models for this track)")
                for line in field.notices:
                    print(line)
                field.notices.clear()
            for m in msgs:
                if m["type"] == "snap" and m["role"] != last_role:
                    last_role = m["role"]
                    print("you are DRIVING - sending the car's fuel data" if last_role == "driver"
                          else "you are crew - your teammate's PC sends the car's fuel data")
            time.sleep(1.0 / args.hz)
    except KeyboardInterrupt:
        pass
    if files:
        files.stop(timeout=1.0)
    if field:
        client.send(agent.own_session(field.close("stopped")))
        client.drain()


if __name__ == "__main__":
    sys.exit(main())
