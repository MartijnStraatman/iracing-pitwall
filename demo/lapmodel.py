"""Made-up laps of a GT3 car, worked out from a track's shape alone: for the demo, so nobody's telemetry goes online.

A small lap-time simulation, standard library only. The speed in a corner follows from how tight it is and the grip (more
at speed: the wings); before it the brakes, after it the engine against the drag, and both share the tyres with the
cornering. A driver is that car with a little less in some corners: brakes softer and so earlier, carries less speed, waits
with the throttle.

    line = Line(points)                    # the track: [(x, y)] in metres, evenly spread over the lap, x east and y north
    lap = line.drive(grip)                 # {"t", "v", "thr", "brk", "gear", "steer", "ax", "ay"} every STEP metres
"""
from __future__ import annotations

import math

STEP = 2.0                                  # metres between the points, as in laps.py
TURN, WING = 15.5, 0.0019                   # cornering: m/s2, and how much more per (m/s)2
STOP, STOP_WING = 14.5, 0.0017              # braking
POWER, PULL, DRAG = 285.0, 7.2, 0.00060     # W per kg, the most the tyres take (m/s2), air per (m/s)2
GEARS = (62, 98, 134, 172, 214)             # km/h: into 2nd, 3rd, 4th, 5th, 6th
WHEELBASE, RATIO = 2.7, 13.0
TOP_BRAKE = 88.0                            # % of the pedal at the hardest braking
LIFT = 1.9                                  # m/s2: as much slows the engine the car; for more it takes the brakes


def _round_trip(values, metres, every):
    """A closed line's values smoothed over about `metres` (a bell curve); `every`: metres between them."""
    r = max(1, round(3 * metres / every))
    w = [math.exp(-0.5 * (i * every / metres) ** 2) for i in range(-r, r + 1)]
    total, n = sum(w), len(values)
    return [sum(k * values[(i + j - r) % n] for j, k in enumerate(w)) / total for i in range(n)]


class Line:
    def __init__(self, points):
        n = len(points)
        side = [math.hypot(points[(i + 1) % n][0] - p[0], points[(i + 1) % n][1] - p[1]) for i, p in enumerate(points)]
        self.length, self.points, self.every = sum(side), points, sum(side) / n
        self.n = int(self.length // STEP) + 1                     # grid points, the line's included
        head = [math.atan2(points[(i + 1) % n][1] - p[1], points[(i + 1) % n][0] - p[0]) for i, p in enumerate(points)]
        turn = [math.remainder(head[i] - head[i - 1], 2 * math.pi) / self.every for i in range(n)]      # 1/m, left is +
        self.turn = [self._at(_round_trip(turn, 11.0, self.every), i) for i in range(self.n)]

    def _at(self, values, i):
        k = i * STEP / self.every
        a, f = int(k) % len(values), k % 1.0
        return values[a] * (1 - f) + values[(a + 1) % len(values)] * f

    def place(self, d, aside=0.0):
        """(x, y) at d metres from the line, `aside` metres to the left of it: a smooth curve through the points."""
        p, k = self.points, d / self.every
        i, f, n = int(k), k % 1.0, len(p)
        q = [p[(i + j - 1) % n] for j in range(4)]
        at = lambda c: 0.5 * (2 * q[1][c] + (q[2][c] - q[0][c]) * f + (2 * q[0][c] - 5 * q[1][c] + 4 * q[2][c] - q[3][c]) * f * f
                              + (3 * q[1][c] - q[0][c] - 3 * q[2][c] + q[3][c]) * f ** 3)
        dx, dy = q[2][0] - q[1][0], q[2][1] - q[1][1]
        h = math.hypot(dx, dy) or 1.0
        return at(0) - dy / h * aside, at(1) + dx / h * aside

    def drive(self, grip=1.0, less=()):
        """One flying lap. less: [(from, to, {"grip", "brake": share, "wait": metres on a light throttle after the
        slowest point})] on the grid: where this driver is worse than the car."""
        n, k = self.n - 1, [abs(x) for x in self.turn[:-1]]       # the last point is the line again
        turn_g, stop_g, wait = [grip] * n, [grip] * n, {}
        for a, b, x in less:
            for i in range(a, b):
                turn_g[i % n] *= x.get("grip", 1.0)
                stop_g[i % n] *= x.get("brake", 1.0)
            wait[(a, b)] = round(x.get("wait", 0) / STEP)
        top = (POWER / DRAG) ** (1 / 3) * 1.02
        v = []
        for i in range(n):
            hard, wing = TURN * turn_g[i], WING * turn_g[i]
            v.append(min(top, math.sqrt(hard / (k[i] - wing))) if k[i] > wing else top)
        slowest = set()                                           # where the driver waits with the throttle
        for (a, b), m in wait.items():
            if m:
                j = min(range(a, b), key=lambda i: v[i % n])
                slowest.update((j + x) % n for x in range(m))

        def spare(i, u):                                          # of the tyres, beside the cornering
            used = min(1.0, u * u * k[i] / ((TURN + WING * u * u) * turn_g[i]))
            return math.sqrt(max(0.0, 1 - used * used))

        for i in list(range(n)) * 2:                              # twice round: the lap starts as it ends
            u = v[i]
            pull = min(PULL * grip * spare(i, u), POWER / u) * (0.4 if i in slowest else 1.0) - DRAG * u * u
            v[(i + 1) % n] = min(v[(i + 1) % n], math.sqrt(u * u + 2 * STEP * pull))
        for i in list(range(n - 1, -1, -1)) * 2:
            u, j = v[(i + 1) % n], (i + 1) % n
            push = (STOP + STOP_WING * u * u) * stop_g[i] * max(0.12, spare(j, u)) + DRAG * u * u
            v[i] = min(v[i], math.sqrt(u * u + 2 * STEP * push))
        t, out = 0.0, {"t": [0.0], "thr": [], "brk": [], "ax": []}
        for i in range(n):
            u, w = v[i], v[(i + 1) % n]
            a = (w * w - u * u) / (2 * STEP)
            t += 2 * STEP / (u + w)
            need = a + DRAG * u * u                               # what the car itself has to do, beside the air
            out["t"].append(t)
            out["ax"].append(a / 9.81)
            out["thr"].append(min(100.0, max(0.0, 100 * need / min(PULL, POWER / u))))
            out["brk"].append(min(TOP_BRAKE, TOP_BRAKE * -need / (STOP + STOP_WING * u * u)) if need < -LIFT else 0.0)
        for c in ("thr", "brk"):                                  # feet take a moment
            out[c] = [0.0 if x < 1.0 else 100.0 if x > 99.0 else x for x in _round_trip(out[c], 4.0, STEP)]
        out["v"] = [u * 3.6 for u in v]
        out["gear"] = [1 + sum(u >= g for g in GEARS) for u in out["v"]]
        out["steer"] = [math.degrees(x * (WHEELBASE + 0.0011 * u * u)) * RATIO for x, u in zip(self.turn, v)]
        out["ay"] = [x * u * u / 9.81 for x, u in zip(self.turn, v)]
        for c, x in out.items():
            if c != "t":
                x.append(x[0])                                    # the line again
        return out

    def grip_for(self, seconds):
        """The grip that laps in so many seconds."""
        lo, hi = 0.5, 2.0
        for _ in range(30):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if self.drive(mid)["t"][-1] > seconds else (lo, mid)
        return hi
