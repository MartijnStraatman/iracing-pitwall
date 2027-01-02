"""What the practice overlay says in the car, and when: the Coach page's advice (coach.py) on the lap being driven.

No window, sound or iRacing in here (overlay.py has those), so the tests can drive it. Standard library only.

    live = LiveCoach(plan)                 # what to work on and the lap to compare with (overlay.Hub.plan)
    for what, x in live.update(frame):     # every frame of telemetry, 60 a second
        ...                                # ("beep", "tick", "brake" or "throttle"), ("result", {...}), ("lap", {...}), ("hole", {...})
    live.view                              # what to show right now

Three moments, only at the corners that cost the most: before it the one thing to change there, at the braking or
throttle point a bar that fills up, with beeps, and on the next straight how it went. A corner that went well twice
in a row makes room for the next one. A corner is measured as the Coach page does it (coach._through on the 2 m
grid), so a lap says the same here and, once it's on the hub, there.
"""
from __future__ import annotations

import math
from typing import Callable, NamedTuple

import coach
from laps import STEP

LEAD_S = 5.0                  # what to do comes this long before the braking
COUNT_S = 2.5                 # the bar fills up in the last seconds before the point
TICKS = (1.0, 0.5)            # the beeps before the one at the point itself
SOON_S = 0.08                 # that one comes a little early, for the sound card and the ears
NOW_S = 0.45                  # "Brake" stays this long
READ_S = 4.5                  # how it went stays this long, unless the next corner comes first ...
GLANCE_S, LATE_S = 2.0, 3.0   # ... which waits for the first 2 s of it, as long as its braking is more than 3 s away
FOCUS = 3                     # corners at a time
GOOD_S, GOOD_SHARE = 0.05, 0.5      # a good pass: at most this much lost, or this share of what it usually costs
SLOW, SLOW_NEW = 0.25, 0.6    # a pass this share slower than the other's is traffic and doesn't count (the second: without laps of your own)
MAX_SHIFT_M = 40.0            # a brake point moves at most this much for a faster or slower approach
GAP_S = 0.5                   # frames further apart than this: a hole in the lap (a busy PC)
JUMP_M = 15.0                 # so much further (or less far) than the speed says is a reset or a tow
OFF_S = 0.5                   # off the track for longer than this: the corner doesn't count (as coach.clean)
MOVING = 10.0                 # m/s: put on the track faster than this is iRacing's Active Reset
BRAKE, THROTTLE = "brake", "throttle"
FILE = "the lap file"         # who we drive against, when it's one of the driver's own lap files (a VRS datapack's)


class Frame(NamedTuple):
    """One frame of telemetry."""
    t: float                  # SessionTime, s
    d: float                  # LapDist, metres after the line
    p: float                  # LapDistPct, 0..1
    v: float                  # m/s
    thr: float                # 0..1
    brk: float                # 0..1
    pit: bool = False         # on pit road, the stall included
    off: bool = False         # off the track
    inc: int = 0              # incidents so far


class Plan(NamedTuple):
    """What to drive against. advice: the Coach's analysis of this driver against `other` (None: their own best
    corners). learn: this driver has no laps here yet, so where `other` brakes, at every corner (the analysis of that
    lap against itself). gap: only the gap to the lap."""
    kind: str
    analysis: dict | None
    lap: dict                 # the lap the gap and the graph are against, as the hub has it
    other: str | None         # whose it is; FILE for a lap file
    note: str | None = None   # something to say about it in the pits


class Tip(NamedTuple):
    """The one thing to change in a corner."""
    text: str
    pedal: str                # "brk" or "thr": what the graph shows under the speed
    cue: str | None           # BRAKE or THROTTLE: what the bar and the beeps count down to
    at: float | None          # where that is, metres after the line
    start: float              # where the braking starts: the text comes LEAD_S before it
    did: Callable             # what was done there, in words, from the corner as measured


def _metres(index):
    return None if index is None else round(index * STEP)


def _clock(s):
    n = round(s * 100)
    return f"{n // 6000}:{n % 6000 / 100:05.2f}"


def _braked(m):
    def did(f):
        if f["brake"] is None:
            return "Didn't brake"
        if m["brake_d"] is None:
            return f"Braked, {f['peak']:.0f} %"
        d = _metres(f["brake"]) - m["brake_d"]
        return "Braked as usual" if abs(d) < 5 else f"Braked {abs(d)} m {'later' if d > 0 else 'earlier'}"
    return did


def _throttled(m):
    def did(f):
        if f["full"] is None:
            return "No full throttle"
        if m["full_d"] is None:
            return "Full throttle"
        d = _metres(f["full"]) - m["full_d"]
        return "Full throttle as usual" if abs(d) < 5 else f"Full throttle {abs(d)} m {'later' if d > 0 else 'sooner'}"
    return did


def tip(c):
    """The Coach's first instruction for a corner (coach._todo), short enough to read at speed. None: it has none there."""
    if not c["todo"]:
        return None
    say, m, r = c["todo"][0], c["mine"], c["ref"]
    point, start = r["brake_d"], next(x for x in (r["brake_d"], m["brake_d"], max(0, c["apex_d"] - 80)) if x is not None)
    if say.startswith(("get to full throttle", "wait ")):
        d = None if m["full_d"] is None else m["full_d"] - r["full_d"]
        text = "Full throttle before the next corner" if d is None else f"Full throttle {d} m sooner" if d > 0 else f"Full throttle {-d} m later"
        return Tip(text, "thr", THROTTLE, r["full_d"], start, _throttled(m))
    cue = BRAKE if point is not None else None
    if say.startswith("try only lifting"):
        return Tip("Only lift, don't brake", "brk", None, None, start, lambda f: "Only lifted" if f["brake"] is None else _braked(m)(f))
    if say.startswith("brake here"):
        return Tip(f"Brake here, about {r['peak']} %", "brk", cue, point, start, _braked(m))
    if say.startswith("brake "):
        d = m["brake_d"] - point
        far = "much" if abs(d) > 40 else f"{abs(d)} m"          # so far apart it's another way to take the corner: the bar says where
        return Tip(f"Brake {far} {'later' if d < 0 else 'earlier'}", "brk", cue, point, start, _braked(m))
    if say.startswith("press the brake harder"):
        return Tip(f"Brake harder: {r['peak']} %, not {m['peak']}", "brk", cue, point, start,
                   lambda f: f"Braked {f['peak']:.0f} %, usually {m['peak']}")
    if say.startswith(("carry more speed", "slow down more")):
        what = "Carry more speed" if say.startswith("carry") else "Slow down more"
        return Tip(f"{what}: {r['apex_v']:.0f} km/h, not {m['apex_v']:.0f}", "brk", cue, point, start,
                   lambda f: f"{f['apex_v']:.0f} km/h, usually {m['apex_v']:.0f}")
    return Tip(say[0].upper() + say[1:], "brk", cue, point, start, _braked(m))      # a newer hub's words: as they are


def first_look(c, name):
    """A corner for who has no laps here yet: how hard the other brakes, and down to what speed."""
    r = c["ref"]
    if r["brake_d"] is None:
        return None

    def did(f):
        if f["brake"] is None:
            return "Didn't brake"
        d = _metres(f["brake"]) - r["brake_d"]
        return f"Braked where {name} does" if abs(d) < 5 else f"Braked {abs(d)} m {'after' if d > 0 else 'before'} {name}"
    return Tip(f"Brake {r['peak']} %, down to {r['apex_v']:.0f} km/h", "brk", BRAKE, r["brake_d"], r["brake_d"], did)


class Tape:
    """The lap being driven on the hub's grid: a point every STEP metres, between the two frames around it (as ibt.grid).
    `first`: the first point that was driven (0 for a lap from the line, later after a reset). Times are the session's."""

    def __init__(self, f, d):
        self.first = math.ceil(d / STEP - 1e-9)
        self.ch = {k: [x] * self.first for k, x in self._of(f).items()}
        self.far, self.last = d, f
        if self.first * STEP <= d:
            self._point(f, f, 0.0)

    @staticmethod
    def _of(f):
        return {"t": f.t, "v": max(0.0, f.v) * 3.6, "thr": f.thr * 100, "brk": f.brk * 100}

    def _point(self, a, b, x):
        p, q = self._of(a), self._of(b)
        for k, ch in self.ch.items():
            ch.append(p[k] + (q[k] - p[k]) * x if k == "t" else round(p[k] + (q[k] - p[k]) * x, 1))      # rounded as the hub's laps

    def __len__(self):
        return len(self.ch["t"])

    def fill(self, f, n):
        """The other lap's grid can be a point or two longer, as the track's length is rounded."""
        while len(self) < n:
            self._point(f, f, 0.0)

    def add(self, f, d):
        """On to a frame at d metres; driving back (after a spin) adds nothing."""
        while len(self) * STEP <= d and d > self.far:
            self._point(self.last, f, max(0.0, min(1.0, (len(self) * STEP - self.far) / (d - self.far))))
        self.far, self.last = max(self.far, d), f


class RefLap:
    """The lap to compare with: its times, speeds and pedals by distance."""

    def __init__(self, lap):
        self.ch, self.time, self.n = lap["ch"], lap["lap_time"], len(lap["ch"]["t"])

    def at(self, k, d):
        x = max(0.0, min(self.n - 1.0, d / STEP))
        i, a = min(int(x), self.n - 2), self.ch[k]
        return a[i] + (a[i + 1] - a[i]) * (x - i)

    def t(self, d, length):
        """Seconds since the line; after the grid's last point on to the lap's time."""
        end, t = (self.n - 1) * STEP, self.ch["t"][-1]
        return t + (self.time - t) * min(1.0, (d - end) / (length - end)) if d > end and length > end else self.at("t", d)


class Spot:
    """One corner: where it is on the grid, what to do there, and how this pass and this stint go."""

    def __init__(self, c, n, last, the_tip, usual):
        m, r = c["mine"], c["ref"]
        self.n, self.w0, self.w1 = c["n"], round(c["from_d"] / STEP), n if last else round(c["to_d"] / STEP)
        start = next(x for x in (r["brake_d"], m["brake_d"], max(0, c["apex_d"] - 100)) if x is not None)
        self.z = {"start": int(start // STEP), "apex": round(c["apex_d"] / STEP)}
        self.top_end = n                   # LiveCoach sets it: the next corner's braking
        self.ref, self.tip, self.usual = r, the_tip, usual
        self.decel = 10.0
        self.row, self.done = 0, False     # good passes in a row
        self.again()

    def again(self):
        """Ready for the next time through."""
        self.beeps, self.fired, self.fresh, self.early, self.froze, self.over = set(), False, False, False, 0.0, False


class LiveCoach:
    def __init__(self, plan):
        self.plan, self.ref = plan, RefLap(plan.lap)
        self.n, self.length = self.ref.n, plan.lap["track_len_m"]
        self.file = plan.other == FILE
        self.name = FILE if self.file else plan.other.split()[0] if plan.other else None
        a = plan.analysis
        corners = a["corners"] if a else []
        learn = plan.kind == "learn"
        self.spots = [Spot(c, self.n, c is corners[-1], first_look(c, self.name) if learn else tip(c), None if learn else c["loss"])
                      for c in corners]
        for s, after in zip(self.spots, self.spots[1:]):
            s.top_end = after.z["start"]
        for s in self.spots:
            if s.tip and s.tip.cue == BRAKE:
                s.decel = self._decel(s)
        sure = {c["n"] for c in corners if c["sure"] and c["loss"] >= coach.MIN_LOSS}
        todo = [s for s in self.spots if s.tip and (learn or s.n in sure)]
        if not learn:
            todo.sort(key=lambda s: -s.usual)
        self.focus, self.waiting = (todo, []) if learn else (todo[:FOCUS], todo[FOCUS:])
        self.done = []
        self.cold = True                   # on the way out of the pits: nothing until the line
        self.prev = self.tape = self.t0 = None
        self.slips = []                    # (grid point, seconds off the track or None for an incident) on this lap
        self.holes = []                    # (from, to) in metres: nothing came while we drove there
        self.now = self.result = None
        self.view = {"mode": "pits"}

    # ---- along the lap ------------------------------------------------------------------------------------------------
    def _ahead(self, d, to):
        """Metres from d on to `to`, over the line too; negative once it's behind us."""
        x = to - d
        return x + self.length if x < -self.length / 2 else x - self.length if x > self.length / 2 else x

    def _secs(self, f, to):
        """Seconds until we're there: the other's time from here, at our speed (over the line too)."""
        t = self.ref.t(to, self.length) - self.ref.t(f.d, self.length)
        if self._ahead(f.d, to) >= 0 > to - f.d:
            t += self.ref.time
        return t * min(3.0, self.ref.at("v", f.d) / max(5.0, f.v * 3.6))

    def _decel(self, s):
        """How hard the other brakes for a corner (m/s2), until most of the speed is off."""
        v = lambda d: self.ref.at("v", d) / 3.6
        v0, d = v(s.tip.at), s.tip.at
        target = v0 - 0.6 * (v0 - v(s.z["apex"] * STEP))
        while d < s.tip.at + 400 and v(d) > target:
            d += STEP
        return max(5.0, (v0 ** 2 - v(d) ** 2) / (2 * max(4.0, d - s.tip.at)))

    def _point(self, s, f):
        """Where the cue is: where the other brakes, sooner if we arrive faster than they did, later if slower."""
        if s.tip.cue != BRAKE:
            return s.tip.at
        v0 = self.ref.at("v", s.tip.at) / 3.6
        v = max(1.0, v0 + f.v - self.ref.at("v", f.d) / 3.6)
        return s.tip.at - max(-MAX_SHIFT_M, min(MAX_SHIFT_M, (v * v - v0 * v0) / (2 * s.decel)))

    # ---- a frame ---------------------------------------------------------------------------------------------------------
    def update(self, f):
        """One frame: [(what, details)] that happened in it, and self.view."""
        p, self.prev, out = self.prev, f, []
        if p and p.t == f.t:
            return out                         # the same one again: iRacing has nothing new yet
        if f.p > 0.05:
            self.length = f.d / f.p            # exact: the session info rounds it to 10 m
        if f.pit:
            self.cold = True
            self._forget()
            self.view = {"mode": "pits"}
            return out
        over = p is not None and p.p > 0.9 and f.p < 0.1
        dt = f.t - p.t if p else 0.0
        put = p is None or abs(f.d - p.d + over * self.length - (p.v + f.v) / 2 * dt) > JUMP_M
        if put or dt < 0:
            self._forget(f)                    # iRacing's reset, a tow, another session: the lap isn't whole any more
            if put and f.v > MOVING:
                self.cold = False              # put on the track at speed, or we only start now: this is no out lap
        else:
            hole = dt > GAP_S                  # the lap goes on and the gap still holds, but how that piece was driven we don't know
            if hole:
                self.holes.append((p.d, self.length if over else f.d))
                for s in self.spots:
                    s.beeps = set()            # no beep now that was due in there
                out.append(("hole", {"secs": round(dt, 2), "d": round(p.d)}))
            if over:
                out += self._line(p, f)
                self.holes = [(0.0, f.d)] if hole else []
            elif self.tape:
                self.tape.add(f, f.d)
            if f.off:
                self.slips.append((int(f.d // STEP), dt))
            if f.inc > p.inc:
                self.slips.append((int(f.d // STEP), None))
        if self.cold:
            self.view = {"mode": "out"}
            return out
        out += self._corners(f.t)
        self._look(f._replace(v=self._speed(f)) if self.file and self.tape else f, out)
        return out

    def _forget(self, f=None):
        """Start again from here: no lap time, and no corner that's half behind us."""
        self.tape = Tape(f, f.d) if f else None
        self.t0 = self.now = self.result = None
        self.slips, self.holes = [], []
        for s in self.spots:
            s.again()

    def _line(self, p, f):
        """Over the line, between two frames: the last corner and the lap's time, and a new lap."""
        x = (1 - p.p) / ((1 - p.p) + f.p)
        mix = lambda k: getattr(p, k) + (getattr(f, k) - getattr(p, k)) * x
        line, out = f._replace(**{k: mix(k) for k in ("t", "v", "thr", "brk")}), []
        if self.tape and not self.cold:
            self.tape.add(line, self.length)
            self.tape.fill(line, self.n)
            out += self._corners(line.t, line.t)
            if self.t0 is not None:
                lap = line.t - self.t0
                out.append(("lap", {"time": round(lap, 3), "gap": round(lap - self.ref.time, 3), "clean": not self._slipped(0, self.n) and not self.holes}))
        self.cold, self.t0, self.slips = False, line.t, []
        self.tape = Tape(line, 0.0)
        self.tape.add(f, f.d)
        for s in self.spots:
            s.over = False
        return out

    # ---- a corner that's behind us --------------------------------------------------------------------------------------
    def _corners(self, t, end=None):
        """The corners we just left (end: the time at the line, for the lap's last one)."""
        out = []
        for s in self.spots:
            if s.over or not self.tape or not (end is not None if s.w1 >= self.n else len(self.tape) > s.w1):
                continue
            s.over = True
            r = self._pass(s, end)
            s.again()
            s.over = True
            if r and s in self.focus:
                self._judge(s, r)
                self.result = {**r, "at": t}
                out.append(("result", r))
        return out

    def _slipped(self, w0, w1):
        here = [x for i, x in self.slips if w0 <= i <= w1]
        return None in here or sum(x for x in here if x is not None) > OFF_S

    def _pass(self, s, end):
        """This time through a corner, measured as the Coach page does; None if that can't be, or doesn't count."""
        w0 = max(s.w0, self.tape.first)
        if w0 > s.w0 and w0 > s.z["start"] - 10:
            return None                        # a reset right before the braking, or after it
        if any(a < s.w1 * STEP and b > w0 * STEP for a, b in self.holes):
            return None
        ch = self._measured()
        f = coach._through(ch, end, w0, s.w1, s.z, self.n, s.top_end)
        t = self.ref.ch["t"]
        other = s.ref["time"] - (t[w0] - t[s.w0])          # after a reset: only from there on
        lost = f["time"] - other
        if lost > (SLOW_NEW if s.usual is None else SLOW) * other:
            return None
        r = {"corner": s.n, "lost": round(lost, 3), "usual": s.usual, "text": s.tip.did(f) if s.tip else "", "good": False,
             "counts": True, "brake_d": _metres(f["brake"]), "peak": round(f["peak"]), "apex_v": round(f["apex_v"], 1),
             "full_d": _metres(f["full"])}
        if self._slipped(w0, s.w1):
            return {**r, "counts": False, "over": f"Corner {s.n}", "text": "Off the track: doesn't count", "graph": None}
        won = f"Corner {s.n}: {abs(lost):.2f} s {'won' if lost <= -0.005 else 'lost'}"
        r["over"] = won if s.usual is None else f"{won}, usually {abs(s.usual):.2f}{'' if lost > -0.005 else ' lost'}"
        r["graph"] = self._graph(s, f, w0, ch) if s.tip else None
        return r

    def _measured(self):
        """Our lap so far, its speeds measured as the other's. A lap file has no speedometer: its speed is metres of track over time. The
        car's own counts the metres driven, up to 5 km/h more or less in a corner, so against a file ours is turned into that (as in
        coach.analyze)."""
        ch, a = self.tape.ch, self.tape.first
        return {**ch, "v": ch["v"][:a] + coach._along({k: ch[k][a:] for k in "tv"})} if self.file else ch

    def _speed(self, f):
        """Our speed right now, m/s, likewise: over the last 40 m."""
        t, v = self.tape.ch["t"], self.tape.ch["v"]
        a = max(self.tape.first, len(t) - 21)
        driven = sum((v[i - 1] + v[i]) / 7.2 * (t[i] - t[i - 1]) for i in range(a + 1, len(t)))
        return f.v * (len(t) - 1 - a) * STEP / driven if driven > 0 else f.v

    def _judge(self, s, r):
        """Twice good in a row: the next corner's turn."""
        if not r["counts"] or s.usual is None:
            return
        r["good"] = r["lost"] <= max(GOOD_S, GOOD_SHARE * s.usual)
        s.row = s.row + 1 if r["good"] else 0
        if s.row < 2:
            return
        s.done = True
        self.focus.remove(s)
        self.done.append(s)
        r["over"] = f"Corner {s.n}: good twice in a row"
        r["text"] = "Done"
        if self.waiting:
            self.focus.append(self.waiting.pop(0))
            r["text"] = f"Done. Next one: corner {self.focus[-1].n}"
        elif not self.focus:
            r["text"] = "Done, and that was the last one"

    def _graph(self, s, f, w0, ch):
        """Our speed and pedal against the other's through the corner, from before the braking until full throttle."""
        idx = lambda d: None if d is None else d / STEP
        a = min(x for x in (idx(s.ref["brake_d"]), f["brake"], s.z["apex"] - 30) if x is not None) - 30
        b = max(x for x in (idx(s.ref["full_d"]), f["full"], s.z["apex"]) if x is not None) + 30
        a, b = max(w0, int(a)), min(s.w1, self.n, len(self.tape), int(b) + 1)
        k = s.tip.pedal
        return {"pedal": k, **{x: (ch[x][a:b], self.ref.ch[x][a:b]) for x in ("v", k)}}

    # ---- what to show ----------------------------------------------------------------------------------------------------
    def _look(self, f, out):
        gap = None if self.t0 is None else f.t - self.t0 - self.ref.t(f.d, self.length)
        v = {"mode": "drive", "gap": gap, "over": "", "text": "", "good": False, "dist": None, "bar": None, "look": "", "graph": None}
        fresh = f.t - self.result["at"] if self.result else READ_S
        if fresh < READ_S:
            v.update({k: self.result[k] for k in ("over", "text", "good", "graph")})
        coming = []
        for s in self.focus:
            at = self._point(s, f) if s.tip.cue else s.z["apex"] * STEP
            until, start = self._ahead(f.d, at), self._ahead(f.d, s.tip.start)
            if s.tip.cue and s.beeps and not s.fired and not s.early and -60 < until < 0:
                self._cue(s, f, out)           # a frame too late is better than not at all
            secs = self._secs(f, s.tip.start) if start >= 0 else 0.0
            waits = fresh < GLANCE_S and secs > LATE_S
            if not s.fired and 0 <= until < 0.45 * self.length and secs < LEAD_S and not waits:
                coming.append((until, s.n, s, at))
        if coming:
            self._coming(*min(coming)[2:], f, v, out)      # the nearest one
        if self.now and f.t < self.now[0]:
            s = self.now[1]
            v.update(over=f"Corner {s.n}", text="Brake" if s.tip.cue == BRAKE else "Full throttle", good=False, dist=None, bar=1.0,
                     look="now", graph=None)
        self.view = v

    def _coming(self, s, at, f, v, out):
        """The corner we're getting to: what to do there, the bar and the beeps."""
        x = s.tip
        v.update(over=f"Corner {s.n}", text=x.text, good=False, graph=None)
        if not x.cue:
            return
        t = self._secs(f, at)
        fill = max(0.0, min(1.0, 1 - t / COUNT_S))
        if x.cue == BRAKE:
            if f.brk < 0.05:
                s.fresh = True
            elif s.fresh and not s.early and t > SOON_S:
                s.early, s.froze = True, fill  # on the brake before the point: the countdown stops there
        elif f.thr >= 0.9 and self._ahead(f.d, s.z["apex"] * STEP) < 0 and not s.early and t > SOON_S:
            s.early, s.froze = True, fill
        if s.early:
            v.update(bar=s.froze, look="off")
            return
        v.update(dist=round(self._ahead(f.d, at)), bar=fill, look="near" if t < TICKS[0] else "")
        for i, before in enumerate(TICKS):
            if before - 0.3 < t <= before and i not in s.beeps:
                s.beeps.add(i)
                if x.cue != BRAKE or f.brk < 0.05:         # not while braking for the corner before it
                    out.append(("beep", "tick"))
        if t <= SOON_S:
            self._cue(s, f, out)

    def _cue(self, s, f, out):
        s.fired = True
        self.now = (f.t + NOW_S, s)
        out.append(("beep", s.tip.cue))

    # ---- in the pits -----------------------------------------------------------------------------------------------------
    def todo(self):
        """What this stint is about: (title, [(corner, what to do, what it costs)])."""
        a, lap = self.plan.analysis, _clock(self.ref.time)
        note = [("", self.plan.note, "")] if self.plan.note else []
        best = f"The lap file: {lap}" if self.file else f"{self.name}'s best here: {lap}" if self.name else f"Your best here: {lap}"
        if self.plan.kind == "learn":
            return best, [("", "You have no laps here yet.", ""),
                          ("", f"It counts down to where {self.name} brakes, at every corner.", "")] + note
        if not self.focus and not self.done:
            return best, [("", "Nothing to work on yet: only the gap.", "")] + note
        title = (f"Against {self.name}: {_clock(a['ref']['best'])}, you {_clock(a['mine']['best'])}" if self.name else
                 f"Against your own best corners: {_clock(a['ref']['best'])}")
        return title, [(f"Corner {s.n}", "Done" if s.done else s.tip.text, "" if s.done else f"{s.usual:.2f} s")
                       for s in sorted(self.focus + self.done, key=lambda s: s.n)] + note
