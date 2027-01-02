"""The Coach page: where a driver loses time against a teammate, their own best corners or their own
lap file, and what to change. Hub side, standard library only; the numbers here are the page's and
all that advisor.py gives Claude to write from.

One lap against another (Compare laps) also shows what went right or wrong once. Here each side is a
driver's typical lap: per corner the mean time and the median driving of their TYPICAL fastest
clean laps. The corners are
Compare laps' (a corner is where a lap brakes; each from halfway along the straight before it to
halfway along the one after, so the corners add up to the lap).
"""
from __future__ import annotations

import math
import statistics

from laps import STEP, _corner, _corner_zones, _metres, _reasons, brake_zones

COACH_V = 4                    # bump when analyze() changes (part of its cache key)
TYPICAL = 5                    # a driver's typical lap: from this many of their fastest
POOL = 30                      # at most this many laps for the best corners and the spread
NEAR = 1.03                    # laps slower than this times the best aren't at pace (traffic, rain, warming up)
MAP_M = 10                     # the small maps: a point of the track's shape every so many metres
MIN_LOSS = 0.03                # seconds: less isn't worth naming
GRADES = "ABCDE"


def clean(s):
    """A lap worth learning from: not off the track, no incident (what Compare laps ticks)."""
    return not (s.get("off_s") or 0) > 0.5 and not s.get("incidents")


def key(s):
    return (s or "").strip().lower()


def same(a, b):
    return key(a) == key(b)


def pick(index, track, car, driver):
    """The driver's clean laps at pace on this track in this car, fastest first (summaries)."""
    ls = sorted((s for s in index if same(s.get("track_path"), track) and same(s.get("car_path"), car)
                 and same(s.get("driver"), driver) and clean(s)), key=lambda s: s["lap_time"])
    return [s for s in ls if s["lap_time"] <= ls[0]["lap_time"] * NEAR][:POOL] if ls else []


def options(index):
    """What can be picked: per track and car (the newest first) its drivers (the fastest first)."""
    groups = {}
    for s in index:
        if not clean(s):
            continue
        k = ((s.get("track_path") or "").lower(), (s.get("car_path") or "").lower())
        g = groups.setdefault(k, {"track_path": s.get("track_path"), "track": s.get("track"),
                                  "car_path": s.get("car_path"), "car": s.get("car"), "last": 0, "drivers": {}})
        g["last"] = max(g["last"], s.get("start") or 0)
        d = g["drivers"].setdefault(s["driver"].lower(), {"name": s["driver"], "laps": 0, "best": None, "last": 0})
        d["laps"] += 1
        d["best"] = min(d["best"] or 1e9, s["lap_time"])
        d["last"] = max(d["last"], s.get("start") or 0)
    out = sorted(groups.values(), key=lambda g: -g["last"])
    for g in out:
        g["drivers"] = sorted(g["drivers"].values(), key=lambda d: d["best"])
    return out


def option(opts, track, car):
    """What there is on this track in this car (one of options), None: no laps."""
    return next((g for g in opts if same(g["track_path"], track) and same(g["car_path"], car)), None)


def fits(ghost, g):
    """A lap file for this track and car (another car brakes and turns elsewhere)."""
    return same(ghost.get("track_path"), g.get("track_path")) and same(ghost.get("car_path"), g.get("car_path"))


def against(g, driver, want=None, ghosts=()):
    """Who or what a driver is compared with on one track in one car (g: one of options): `want` (a ref) as far as it's there,
    else their fastest teammate, else their own best corners. The page's rule and, in the car, the practice overlay's."""
    others = [d["name"] for d in g["drivers"] if not same(d["name"], driver)]
    kind, _, val = (want or "").partition(":")
    mate = next((n for n in others if kind == "driver" and same(n, val)), None)
    if mate:
        return "driver:" + mate
    if kind == "ghost" and any(x["id"] == val and fits(x, g) for x in ghosts):
        return "ghost:" + val
    if not others or kind == "self" and len(others) < len(g["drivers"]):       # with laps of their own there
        return "self"
    return "driver:" + others[0]


def choose(opts, me=None, track=None, car=None, driver=None, ref=None, ghosts=()):
    """What to show: the choice as far as it exists, else the newest track, this user (by iRacing
    name) and their fastest teammate there; on their own, their own best corners. None: no laps."""
    if not opts:
        return None
    mine = [g for g in opts if any(same(d["name"], me) for d in g["drivers"])] if me else []
    g = next((g for g in opts if same(g["track_path"], track) and (car is None or same(g["car_path"], car))), None)
    g = g or (max(mine, key=lambda g: next(d["last"] for d in g["drivers"] if same(d["name"], me))) if mine else opts[0])
    names = [d["name"] for d in g["drivers"]]
    find = lambda n: next((x for x in names if n and same(x, n)), None)
    who = find(driver) or find(me) or max(g["drivers"], key=lambda d: d["last"])["name"]
    return {"track": g["track_path"], "car": g["car_path"], "driver": who, "ref": against(g, who, ref, ghosts)}


# ---- laps on one grid -------------------------------------------------------------------------------
def _fit(lap, n, length):
    """A lap's channels on n grid points of a track `length` m long (its own may differ by a few
    metres: a lap file's length is iRacing's, an .ibt's the session info's)."""
    ch, own = lap["ch"], lap["track_len_m"]
    if abs(own - length) > 0.02 * length:
        raise ValueError("This lap is on another layout of the track.")
    keep = [k for k in ("t", "v", "thr", "brk") if k in ch]
    m = len(ch["t"])
    if abs(own - length) < 2 * STEP and m >= n:
        return {k: ch[k][:n] for k in keep}
    out, f = {k: [] for k in keep}, own / length
    for i in range(n):
        x = min(m - 1.0, i * f)
        j = min(int(x), m - 2)
        for k in keep:
            out[k].append(ch[k][j] + (ch[k][j + 1] - ch[k][j]) * (x - j))
    return out


def _along(c, w=10):
    """A lap's speed as a lap file has it: metres of track over time. The car's own meter counts the
    metres driven, and on the inside of a corner those are fewer: up to 5 km/h apart at Watkins Glen.
    Over 2 * w points, as a lap's times are whole milliseconds."""
    t, v, n, d = c["t"], c["v"], len(c["t"]), [0.0]
    for i in range(1, n):
        d.append(d[-1] + (v[i - 1] + v[i]) / 7.2 * (t[i] - t[i - 1]))
    out = []
    for i in range(n):
        a, b = max(0, i - w), min(n - 1, i + w)
        out.append(v[i] * (b - a) * STEP / (d[b] - d[a]) if d[b] > d[a] else v[i])
    return out


def _med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _sd(xs):
    return statistics.stdev(xs) if len(xs) > 1 else None


def _typical(fs):
    """Several laps through one corner as one: the times' mean (so the halves add up to the corner and
    the corners to the lap), the median of the rest. A brake or full-throttle point only when at
    least half of the laps have one."""
    out = {k: statistics.fmean(f[k] for f in fs) for k in ("time", "entry", "exit")}
    for k in ("brake", "brake_v", "peak", "apex", "apex_v", "full", "exit_v", "top_v"):
        vals = [f[k] for f in fs if f[k] is not None]
        out[k] = statistics.median(vals) if vals and 2 * len(vals) >= len(fs) else None
    if out["brake"] is None:
        out["brake_v"], out["peak"] = None, 0.0
    return out


def _through(c, end_t, w0, w1, z, n, top_end):
    f = _corner(c, w0, w1, z, n, top_end)
    at = lambda i: end_t if i >= n else c["t"][i]
    mid = min(z["apex"], n - 1)
    f.update(time=at(w1) - at(w0), entry=at(mid) - at(w0), exit=at(w1) - at(mid))
    return f


# ---- what to do about it ------------------------------------------------------------------------------
def _todo(m, r, entry, exit_):
    """What to change in a corner, as instructions, the half that costs most first. Only what the
    other really does differently: no differences, no advice."""
    first, second = [], []
    if m["brake"] is not None and r["brake"] is not None:
        d = (m["brake"] - r["brake"]) * STEP
        if abs(d) > 40:                        # another way to take the corner, not a brake point to shift
            first.append(f"brake {'later' if d < 0 else 'earlier'}, from about {r['brake'] * STEP:.0f} m after the line")
        elif abs(d) >= 5:
            first.append(f"brake {abs(d):.0f} m {'later' if d < 0 else 'earlier'}")
        if r["peak"] >= 40 and m["peak"] <= r["peak"] - 8:
            first.append(f"press the brake harder: {r['peak']:.0f} % instead of {m['peak']:.0f} %")
    elif m["brake"] is not None and r["brake"] is None:
        first.append("try only lifting: the other doesn't brake here")
    elif m["brake"] is None and r["brake"] is not None:
        first.append(f"brake here, about {r['peak']:.0f} %: the other does")
    dv = m["apex_v"] - r["apex_v"]
    if dv <= -1.5:
        first.append(f"carry more speed: {r['apex_v']:.0f} km/h at the slowest point, not {m['apex_v']:.0f}")
    elif dv >= 1.5 and exit_ > entry:
        first.append(f"slow down more: {r['apex_v']:.0f} km/h at the slowest point, not {m['apex_v']:.0f}, for a better exit")
    if m["full"] is not None and r["full"] is not None:
        d = (m["full"] - r["full"]) * STEP
        if d >= 10:
            second.append(f"get to full throttle {d:.0f} m sooner")
        elif d <= -10 and exit_ > entry:
            second.append(f"wait {-d:.0f} m longer with full throttle, then keep it")
    elif m["full"] is None and r["full"] is not None:
        second.append("get to full throttle before the next corner: the other does")
    return second + first if exit_ > entry else first + second


def _you(d):
    """_reasons' words about "lap A", said to its driver."""
    return d.replace("brakes ", "brake ", 1).replace("doesn't brake", "don't brake", 1) if d.startswith(("brakes", "doesn't")) else d


def _grade(loss, steps):
    return GRADES[sum(1 for s in steps if loss > s)]


def _habits(mine, ref, zones):
    """Habits over the whole lap: ours against the other's (medians of the typical laps)."""
    def one(c):
        hard = [i for i in range(len(c["t"])) if c["brk"][i] >= 20]
        both = [i for i in hard if c["thr"][i] >= 5]
        dt = lambda i: c["t"][i + 1] - c["t"][i] if i + 1 < len(c["t"]) else 0.0
        heavy = [max(c["brk"][z["start"]:z["apex"] + 1] or [0]) for z in zones]
        heavy = [p for p in heavy if p >= 40]
        return {"overlap": 100 * len(both) / len(hard) if hard else 0.0,
                "floor": min((c["thr"][i] for i in hard), default=0.0),
                "coast": sum(dt(i) for i in range(len(c["t"])) if c["thr"][i] < 5 and c["brk"][i] < 5),
                "peak": statistics.mean(heavy) if heavy else None,
                "full": 100 * sum(1 for x in c["thr"] if x >= 95) / len(c["thr"])}
    ms, rs = [one(c) for c in mine], [one(c) for c in ref]
    get = lambda k: (_med([x[k] for x in ms]), _med([x[k] for x in rs]))
    out = []

    def add(key, name, unit, m, r, bad, text, dec=0):
        if m is not None:
            out.append({"key": key, "name": name, "unit": unit, "mine": round(m, dec),
                        "ref": None if r is None else round(r, dec), "bad": bool(bad), "text": text if bad else None})
    m, r = get("overlap")
    floor = get("floor")[0]
    add("overlap", "Throttle still on while braking", "% of the braking", m, r, m >= 20 and m >= r + 10,
        (f"Your throttle never closes while you brake (it stays at {floor:.0f} % or more): lift that foot right off, "
         "and check the pedal's calibration in iRacing." if floor >= 3 else
         "Your throttle foot is still pressing during part of the braking: lift it right off before you brake."))
    m, r = get("peak")
    add("peak", "Hardest braking, on average", "%", m, r, m is not None and r is not None and m <= r - 5,
        "You brake softer than the other: press harder at the start of the braking, then ease off towards the corner.")
    m, r = get("coast")
    add("coast", "Rolling, on neither pedal", "s per lap", m, r, m >= r + 0.3,
        "You roll on neither pedal for longer: brake later, or get back on the throttle sooner.", 2)
    m, r = get("full")
    add("full", "Full throttle", "% of the lap", m, r, m <= r - 2,
        "You're at full throttle for less of the lap: look at the corner exits.")
    return out


def sessions(index, track, car, driver):
    """The driver's sessions on this track in this car (the oldest first): clean laps, the best and
    the median one. One iRacing session may be several files; an offline one has no
    ID, so there its start tells them apart."""
    sess = {}
    for s in index:
        if not (same(s.get("track_path"), track) and same(s.get("car_path"), car) and same(s.get("driver"), driver) and clean(s)):
            continue
        k = (s.get("sub"), s.get("session_num")) if s.get("sub") else ("offline", s.get("start"))
        sess.setdefault(k, []).append(s)
    out = []
    for ls in sess.values():
        times = [s["lap_time"] for s in ls]
        near = [t for t in times if t <= min(times) * NEAR]
        out.append({"start": min(s.get("start") or 0 for s in ls), "type": ls[0].get("session_type"),
                    "laps": len(ls), "best": min(times), "median": round(statistics.median(near), 3)})
    return sorted(out, key=lambda s: s["start"])


def analyze(mine, ref=None, kind="driver", fuel=None):
    """mine: the driver's laps at pace (pick, loaded), the fastest first. ref: the other's, likewise; a
    lap file alone (kind "ghost"); None with kind "self": per corner their own best lap through it.
    fuel: {lap id: litres at the start of the lap}, as far as the hub knows. ValueError: can't be compared."""
    if not mine or (kind != "self" and not ref):
        raise ValueError("There are no clean laps to compare.")
    if kind == "self" and len(mine) < 2:
        raise ValueError("One clean lap so far: drive another one, or compare with someone else.")
    lead = mine[0]
    length = lead["track_len_m"]
    n = min(len(x["ch"]["t"]) for x in mine)
    grid = lambda ls: [_fit(x, n, length) for x in ls]
    M = grid(mine)
    R = M if kind == "self" else grid(ref)
    if kind == "ghost":                        # the same measure for both, so the speeds explain the time
        for c in M:
            c["v"] = _along(c)
    times_m, times_r = [x["lap_time"] for x in mine], [x["lap_time"] for x in (mine if kind == "self" else ref)]
    a, b = (R[0], M[0]) if times_r[0] < times_m[0] else (M[0], R[0])     # the corners: as Compare laps finds them
    zones = _corner_zones(*(brake_zones(c["v"], c["thr"], c["brk"]) for c in (a, b)))
    if not zones:
        raise ValueError("There's no corner on these laps where anyone brakes.")
    bounds = [0] + [(zones[k - 1]["apex"] + zones[k]["start"]) // 2 for k in range(1, len(zones))] + [n]
    nm, nr = min(TYPICAL, len(M)), min(TYPICAL, len(R))
    corners, ideal_m, ideal_r = [], 0.0, 0.0
    for k, z in enumerate(zones):
        w0, w1 = bounds[k], bounds[k + 1]
        top_end = zones[k + 1]["start"] if k + 1 < len(zones) else n
        fm = [_through(c, t, w0, w1, z, n, top_end) for c, t in zip(M, times_m)]
        fr = fm if kind == "self" else [_through(c, t, w0, w1, z, n, top_end) for c, t in zip(R, times_r)]
        best = min(range(len(fm)), key=lambda i: fm[i]["time"])
        ideal_m += fm[best]["time"]
        ideal_r += min(f["time"] for f in fr)
        m, r = _typical(fm[:nm]), _typical([fm[best]] if kind == "self" else fr[:nr])
        loss, entry, exit_ = m["time"] - r["time"], m["entry"] - r["entry"], m["exit"] - r["exit"]
        sm = _sd([f["time"] for f in fm[:nm]])
        sr = None if kind == "self" else _sd([f["time"] for f in fr[:nr]])
        noise = math.sqrt((sm or 0) ** 2 / nm + (sr or 0) ** 2 / nr)     # how much the difference itself wobbles
        points = [f["brake"] * STEP for f in fm[:nm] if f["brake"] is not None]
        d = lambda i: None if i is None else round(i * STEP)
        side = lambda f: {"time": round(f["time"], 3), "brake_d": d(f["brake"]), "brake_v": f["brake_v"] and round(f["brake_v"], 1),
                          "peak": round(f["peak"]), "apex_d": d(f["apex"]), "apex_v": round(f["apex_v"], 1),
                          "full_d": d(f["full"]), "exit_v": round(f["exit_v"], 1), "top_v": round(f["top_v"], 1)}
        corners.append({"n": k + 1, "from_d": d(w0), "to_d": round(min(w1 * STEP, length)), "apex_d": d(z["apex"]),
                        "loss": round(loss, 3), "entry": round(entry, 3), "exit": round(exit_, 3),
                        "sure": abs(loss) > max(MIN_LOSS, noise), "mine": side(m), "ref": side(r),
                        "spread": None if sm is None else round(sm, 3),
                        "brake_spread": round(_sd(points)) if len(points) > 1 else None,
                        "diffs": [_you(x) for x in _reasons(m, r, STEP)], "todo": _todo(m, r, entry, exit_) if loss >= MIN_LOSS else []})
    ranked = sorted(corners, key=lambda c: -c["loss"])
    worst = [c["n"] for c in ranked if c["sure"] and c["loss"] >= MIN_LOSS][:3]
    better = [c["n"] for c in reversed(ranked) if c["sure"] and c["loss"] <= -MIN_LOSS][:3]
    lap_s = statistics.fmean(times_m[:nm])
    share = lambda k: sum(max(0.0, c[k]) for c in corners) / lap_s * 100       # % of the lap
    spread = (statistics.median(times_m) - times_m[0]) / lap_s * 100
    grades = [{"key": "entry", "name": "Braking and into the corner", "grade": _grade(share("entry"), (0.1, 0.3, 0.6, 1.0)),
               "cost": round(sum(max(0.0, c["entry"]) for c in corners), 2)},
              {"key": "exit", "name": "Out of the corner", "grade": _grade(share("exit"), (0.1, 0.3, 0.6, 1.0)),
               "cost": round(sum(max(0.0, c["exit"]) for c in corners), 2)},
              {"key": "steady", "name": "The same lap every time",
               "grade": _grade(spread, (0.3, 0.6, 1.0, 1.5)) if len(M) >= 4 else None,
               "cost": round(statistics.median(times_m) - times_m[0], 2)}]
    traces = {}
    line = lambda cs, i, k="v": round(statistics.median(c[k][i] for c in cs), 1)
    for c in corners:
        if c["n"] in worst:
            w0, w1 = bounds[c["n"] - 1], min(bounds[c["n"]], n)
            other = R[:nr]
            if kind == "self":
                k = c["n"] - 1
                other = [min(zip(M, times_m), key=lambda x: _through(x[0], x[1], w0, bounds[k + 1], zones[k], n, w1)["time"])[0]]
            ix = range(w0, w1, 2)
            traces[c["n"]] = {"d": [round(i * STEP) for i in ix], "mine": [line(M[:nm], i) for i in ix],
                              "ref": [line(other, i) for i in ix],
                              **{k: {"mine": [line(M[:nm], i, k) for i in ix], "ref": [line(other, i, k) for i in ix]} for k in ("thr", "brk")}}
    lit = lambda ls: [fuel[x["id"]] for x in ls if fuel and fuel.get(x.get("id")) is not None]
    fm, fr = lit(mine[:nm]), lit(ref[:nr]) if ref else []
    known = lambda f, k: round(statistics.mean(f), 1) if len(f) == k else None       # only when known for all of them
    return {"version": COACH_V, "kind": kind, "len_m": round(length), "corners": corners, "worst": worst, "better": better,
            "main": _main(corners, worst, kind), "grades": grades, "traces": traces,
            "map": _outline(mine),
            "habits": _habits(M[:nm], R[:nr], zones) if kind != "self" else [],
            "mine": {"driver": lead["driver"], "laps": len(M), "typical_of": nm, "best": times_m[0], "typical": round(lap_s, 3),
                     "ideal": round(min(ideal_m, times_m[0]), 3), "fuel": known(fm, nm), "best_id": lead.get("id")},
            "ref": {"driver": None if kind == "self" else ref[0].get("driver"), "laps": 0 if kind == "self" else len(R),
                    "typical_of": 1 if kind == "self" else nr,
                    "best": round(min(ideal_m, times_m[0]), 3) if kind == "self" else times_r[0],
                    "typical": round(ideal_m if kind == "self" else statistics.fmean(times_r[:nr]), 3),
                    "ideal": round(min(ideal_r, times_r[0]), 3) if kind == "driver" else None,
                    "fuel": known(fr, nr) if kind == "driver" else None,
                    "best_id": ref[0].get("id") if kind == "driver" else None}}


def _outline(laps):
    """The track's shape for the page's small maps: the fastest lap with GPS, a point every MAP_M m from
    the line, in metres (x east, y north). None without GPS."""
    for x in laps:
        la, lo = x["ch"].get("lat"), x["ch"].get("lon")
        if la and lo:
            pts = _metres(la, lo, statistics.fmean(la), statistics.fmean(lo))[::round(MAP_M / STEP)]
            return {"step": MAP_M, "points": [[round(px, 1), round(py, 1)] for px, py in pts]}
    return None


def _main(corners, worst, kind):
    """The one thing to work on: the corner that costs most, with at most two things to do there."""
    if not worst:
        return None
    c = corners[worst[0] - 1]
    todo = c["todo"][:2]
    if not todo:
        todo = ["drive it as on your best lap through it" if kind == "self" else
                "take the other's line: braking, speed and throttle are about the same"]
    text = ", and ".join(todo)
    return {"corner": c["n"], "text": text[0].upper() + text[1:] + ".", "loss": c["loss"]}
