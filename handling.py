"""The Handling page (experimental): how the car behaves in the corners on one setup, or on two beside each
other. Hub side, standard library only.

An agent's lap has the steering, yaw rate and side slip every STEP metres, and its file the two lengths K and
B of the car (ibtcar.py). In a corner taken without any sliding the steering would be K x yaw rate / speed and
the slip at the middle of the car B x yaw rate / speed. What's measured beyond that, per g of cornering:

    front    the extra steering, degrees at the wheel: the front tyres slide wider than the rear ones.
             More: the car pushes (understeer). Around 0 or below: it turns by the rear (oversteer).
    rear     the rear's slip, degrees: how far the rear steps out.

A number can be held against the same one on another setup or of another driver, not a slow corner's against a
fast one's: K and B are a bit off (ibtcar.py), the same for every lap of a car but not for every speed.

Per lap these are averaged over the turns (where the fastest lap here corners at over TURN_G), by the speed
of the turn and by the pedals: on the brakes is the way in, on the throttle the way out. One lap says little: on a real
file the same corners on the same setup differed 10-20 % from lap to lap. So every number has its spread over the laps, nothing is shown
for fewer than MIN_LAPS, and two are only called different when the gap is well over what chance gives (differs).
"""
from __future__ import annotations

import math
import statistics

import coach
import setups
from laps import STEP, brake_zones

HANDLING_V = 1                 # bump when the numbers change (part of the cache key)
MIN_LAPS = 5                   # a side with fewer says so and shows no numbers
POOL = 20                      # at most this many laps a side, the fastest
MATES, MATE_POOL = 2, 10       # teammates on the same setup, and laps of each
WARM = 0.975                   # tyres count as warm from this share of the highest pressure of that run
TURN_G = 0.7                   # a turn: where the car corners at more than this
MIN_TURN_M, GAP_M = 30, 20     # shorter isn't a turn; a dip below TURN_G this short doesn't end one
MIN_POINTS = 10                # of a lap in one box of the table (20 m), or that lap doesn't count there
SPEEDS = (("slow", 0, 110), ("medium", 110, 165), ("fast", 165, 1000))       # by the turn's lowest speed, km/h
PHASES = ("in", "mid", "out")
SURE = 2.807                   # a difference counts when chance gives one that big once in 200 times (a page has some 40 of them) ...
FLOOR = {"front": 0.5, "rear": 0.05}                 # ... and it has this size: less, nobody feels
OTHER_WHEEL = 0.15             # a driver whose K is this much off the car's has their steering wheel set up otherwise
FUEL_L, TRACK_C = 15, 8        # conditions further apart than this are named: they change the handling too


# ---- which laps count --------------------------------------------------------------------------------
def pick(index, track, car, driver, sid):
    """The driver's laps on a setup that count, the fastest first, and why others don't: {"old": no driving data,
    "wet", "slow", "cold": tyres still warming up}."""
    ls = [s for s in index if s.get("setup_id") == sid and coach.same(s.get("track_path"), track) and coach.same(s.get("car_path"), car)
          and coach.same(s.get("driver"), driver) and coach.clean(s)]
    out = {"old": sum(1 for s in ls if not s.get("drive")), "wet": sum(1 for s in ls if s.get("drive") and s.get("wet"))}
    ls = [s for s in ls if s.get("drive") and not s.get("wet")]
    hot = {}
    for s in ls:
        hot[s.get("start")] = max(hot.get(s.get("start"), 0), s.get("press") or 0)
    warm = [s for s in ls if (s.get("press") or 0) >= WARM * hot[s.get("start")]]
    out["cold"] = len(ls) - len(warm)
    best = min((s["lap_time"] for s in warm), default=0)
    pace = sorted((s for s in warm if s["lap_time"] <= best * coach.NEAR), key=lambda s: (s["lap_time"], s["id"]))
    out["slow"] = len(warm) - len(pace)
    return pace, out


def reference(index, track, car):
    """The lap that says where the turns are: the fastest here with driving data, whoever drove it."""
    return min((s for s in index if s.get("drive") and not s.get("wet") and coach.clean(s) and coach.same(s.get("track_path"), track)
                and coach.same(s.get("car_path"), car)), key=lambda s: (s["lap_time"], s["id"]), default=None)


def geometry(index, car, driver=None):
    """(K, B) of a car [m]: the middle of what its files say, on any track. They're the car's own, so one
    pair for every setup and driver: else a file's small error would look like a difference. Only a driver whose wheel
    turns much more or less for the same corner (another steering ratio in iRacing) has a K of their own."""
    files = {(s["driver"].lower(), s.get("start")): s["geo"] for s in index if s.get("geo") and coach.same(s.get("car_path"), car)}
    if not files:
        return None
    mid = lambda i, who=None: statistics.median(g[i] for (d, _), g in files.items() if who in (None, d))
    k, b, who = mid(0), mid(1), (driver or "").strip().lower()
    if any(d == who for d, _ in files) and abs(mid(0, who) / k - 1) > OTHER_WHEEL:
        k = mid(0, who)
    return round(k, 3), round(b, 3)


# ---- the turns -----------------------------------------------------------------------------------------
def turns(lap):
    """The turns of the reference lap: [{"from", "to" (points of the grid), "sign" (1: left), "v" (lowest speed),
    "speed" (SPEEDS), "apex", "name"}]. Names: a corner someone brakes for has a number, as on the Coach page
    (two brakings in one turn: "1–2"), a bend after it that's taken without braking a letter: "2a"."""
    ch = lap["ch"]
    g, v = ch["ay"], ch["v"]
    n, w = len(g), 3
    smooth = [statistics.fmean(g[max(0, i - w):i + w + 1]) for i in range(n)]
    runs = []
    for i, x in enumerate(smooth):
        if abs(x) <= TURN_G:
            continue
        last = runs[-1] if runs else None
        if last and last["sign"] * x > 0 and (i - last["to"]) * STEP <= GAP_M:
            last["to"] = i
        else:
            runs.append({"from": i, "to": i, "sign": 1 if x > 0 else -1})
    out = [t for t in runs if (t["to"] - t["from"]) * STEP >= MIN_TURN_M]
    zones = brake_zones(v, ch["thr"], ch["brk"])
    for t in out:
        t["apex"] = min(range(t["from"], t["to"] + 1), key=v.__getitem__)
        t["v"] = v[t["apex"]]
        t["speed"] = next(k for k, lo, hi in SPEEDS if lo <= t["v"] < hi)
        t["corners"] = []
    for k, z in enumerate(zones, 1):           # each corner's number goes to the turn nearest its slowest point
        gap = lambda t: max(t["from"] - z["apex"], z["apex"] - t["to"], 0)
        near = min(out, key=lambda t: (gap(t), abs(t["apex"] - z["apex"])), default=None)
        if near and gap(near) * STEP <= 60:
            near["corners"].append(k)
    first = next((i for i, t in enumerate(out) if t["corners"]), 0)
    last, letter = 0, 0
    for t in out[first:] + out[:first]:        # before the first corner it's still the way out of the last one
        own = t.pop("corners")
        if own:
            last, letter = own[-1], 0
            t["name"] = str(own[0]) if len(own) == 1 else f"{own[0]}–{own[-1]}"
        else:
            letter += 1
            t["name"] = f"{last or ''}{chr(96 + letter)}"
    return out


# ---- one lap -----------------------------------------------------------------------------------------------
def reduce(lap, where, geo):
    """What the page needs of one lap: per turn and phase [points, extra steering, rear slip, g] (sums), and the numbers
    of the whole lap. Small, so the hub keeps it. None: no driving data."""
    rig, ch = lap.get("rig") or {}, lap["ch"]
    d = rig.get("ch")
    if not d or "ay" not in ch:
        return None
    (K, B), sums = geo, []
    st, yr, sl, ay, v, thr, brk = d["st"], d["yr"], d["sl"], ch["ay"], ch["v"], ch["thr"], ch["brk"]
    n = len(ay)
    for t in where:
        s, by = t["sign"], {p: [0, 0.0, 0.0, 0.0] for p in PHASES}
        for i in range(t["from"], min(n, t["to"] + 1)):
            g = s * ay[i]
            if g <= TURN_G or v[i] < 20:
                continue
            path = yr[i] / (v[i] / 3.6)                    # degrees per metre
            a = by["in" if brk[i] > 5 else "out" if thr[i] > 40 else "mid"]
            a[0] += 1
            a[1] += s * (st[i] - K * path)
            a[2] -= s * (sl[i] - B * path)
            a[3] += g
        sums.append(by)
    return {"turns": sums, **{k: rig[k] for k in ("heights", "abs_share", "tyres") if rig.get(k) is not None}}


# ---- several laps -------------------------------------------------------------------------------------------
def stat(vals, digits=2):
    """{"mean", "sd", "laps"} over the laps; None for fewer than MIN_LAPS."""
    vals = [x for x in vals if x is not None]
    if len(vals) < MIN_LAPS:
        return None
    return {"mean": round(statistics.fmean(vals), digits), "sd": round(statistics.stdev(vals), digits + 1), "laps": len(vals)}


def _per_g(parts):
    """(front, rear) of one lap over these sums; (None, None) with too little of it."""
    n, f, r, g = (sum(p[k] for p in parts) for k in range(4))
    return (f / g, r / g) if n >= MIN_POINTS else (None, None)


def side(laps, where):
    """One setup's laps (reduce) together: "table" {speed: {phase: {"front", "rear"}}}, "turns" [{"front", "rear"}], and
    the numbers of the whole lap."""
    both = lambda pairs: dict(zip(("front", "rear"), (stat(x) for x in zip(*pairs))))
    table = {}
    for speed, _, _ in SPEEDS:
        ix = [i for i, t in enumerate(where) if t["speed"] == speed]
        if ix:
            table[speed] = {p: both([_per_g([x["turns"][i][p] for i in ix]) for x in laps]) for p in PHASES}
    of = lambda key, k: stat([(x.get(key) or {}).get(k) for x in laps], 1)
    out = {"table": table, "turns": [both([_per_g(list(x["turns"][i].values())) for x in laps]) for i in range(len(where))],
           "front_mm": of("heights", "front"), "rear_mm": of("heights", "rear"), "abs": stat([x.get("abs_share") for x in laps], 1), "low": None, "tyres": None}
    low = min((x["heights"] for x in laps if (x.get("heights") or {}).get("low") is not None), key=lambda h: h["low"], default=None)
    if low:
        out["low"] = {"mm": low["low"], "at": round(low["low_d"]), "typical": round(statistics.median(x["heights"]["low"] for x in laps if (x.get("heights") or {}).get("low") is not None), 1)}
    warm = [x["tyres"] for x in laps if x.get("tyres")]
    if warm:
        mean = lambda xs: round(statistics.fmean(xs), 1)
        out["tyres"] = {w: {"p": mean(t[w]["p"] for t in warm), "t": [mean(t[w]["t"][k] for t in warm) for k in range(3)]} for w in warm[0]}
    return out


def differs(a, b, what):
    """1: a is clearly more than b, -1: clearly less, 0: can't tell, None: one of them has too few laps. Welch's t-test: with few
    laps the spread itself is a guess, so the gap must be bigger (3.8 x its standard error with 5 laps each, 3.0 with 20)."""
    if not a or not b:
        return None
    va, vb = a["sd"] ** 2 / a["laps"], b["sd"] ** 2 / b["laps"]
    d, se, z = a["mean"] - b["mean"], math.sqrt(va + vb), SURE
    if se:
        df = (va + vb) ** 2 / (va ** 2 / (a["laps"] - 1) + vb ** 2 / (b["laps"] - 1))
        z += (z ** 3 + z) / (4 * df) + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df ** 2)       # Student's t at that chance
    return (d > 0) - (d < 0) if abs(d) >= FLOOR[what] and abs(d) > z * se else 0


def gaps(a, b):
    """Two sides beside each other: where b differs from a, in side()'s shape."""
    one = lambda x, y: {k: differs(y[k], x[k], k) for k in FLOOR}
    return {"table": {s: {p: one(a["table"][s][p], b["table"][s][p]) for p in PHASES} for s in a["table"]},
            "turns": [one(x, y) for x, y in zip(a["turns"], b["turns"])]}


def conditions(ga, gb):
    """What else wasn't the same (setups.groups' entries of the laps that count): the page says so."""
    out = []
    mid = lambda g, k: g[k] and (g[k][0] + g[k][1]) / 2
    for k, name, unit, most in (("fuel", "fuel", "L", FUEL_L), ("track_temp", "track temperature", "°C", TRACK_C)):
        a, b = mid(ga, k), mid(gb, k)
        if a is not None and b is not None and abs(a - b) > most:
            out.append({"what": name, "a": round(a), "b": round(b), "unit": unit})
    for k, (name, _, _) in setups.WHEEL.items():
        a, b = ga["wheel"][k], gb["wheel"][k]
        if a and b and a != b:
            out.append({"what": name, "a": a, "b": b, "unit": "%" if k == "bias" else ""})
    return out


def less(mine, mate):
    """Where a teammate on the same setup clearly has less of it: [{"what", "speed", "phase", "mine", "theirs"}], the
    biggest difference first (in shares of ours)."""
    out = [{"what": k, "speed": s, "phase": p, "mine": a[k]["mean"], "theirs": b[k]["mean"]}
           for s, row in mine["table"].items() for p, a in row.items() for b in (mate["table"][s][p],) for k in FLOOR if differs(a[k], b[k], k) == 1]
    return sorted(out, key=lambda x: x["theirs"] / x["mine"] if x["mine"] > 0 else 1)
