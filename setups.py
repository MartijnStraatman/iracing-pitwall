"""The Setup pages (experimental): which setup each lap was driven on, and what differs between two. Hub
side, standard library only.

An agent's lap has its "rig" (ibtcar.py): the garage as iRacing writes it ("Chassis/LeftFront/Camber":
"-4.0 deg"; every car has its own options and names for them), the setup's name, and what the driver had on
the wheel that lap, and how the car behaved (handling.py). Laps with the same garage are one setup, whatever it's called and whoever drove it
(setup_id): what you can't set (temperatures, wear, what follows from the rest) and what's for a run (the
fuel) doesn't count, and neither does what's on the wheel, which is shown apart.
"""
from __future__ import annotations

import hashlib
import math
import re
import statistics

KNOWN_V = 2                    # the "rig" this hub keeps whole (ibtcar.RIG_V), and the version it's stored as
RIG_V = 9                      # a newer agent's is taken too, up to here; that agent sends it again once the hub knows more
MAX_VALUES, MAX_KEY, MAX_TEXT = 200, 180, 60        # ibtcar's
WHEEL = {"bias": ("Brake bias", 0, 100), "abs": ("ABS", -1, 100), "tc": ("Traction control", -1, 100)}
NUMBERS = {"air": (-50, 80), "track_temp": (-50, 120), "fuel": (0, 500)}
# how the car behaved (version 2): the channels (low, high, decimals) and the numbers of the whole lap
DRIVING = {"st": (-1800, 1800, 1), "yr": (-1000, 1000, 2), "sl": (-180, 180, 2)}
LENGTHS = ((5, 200), (0, 5))
HEIGHTS = {"front": (-200, 500), "rear": (-200, 500), "low": (-200, 500), "low_d": (-10, 30000)}
WHEELS = ("LF", "RF", "LR", "RR")
MAX_POINTS = 20000             # laps.validate's

# iRacing's names, by the end of them or the section they're in
MEASURED = re.compile(r"^(UpdateCount|Last\w+|TreadRemaining)$")            # from the last run, not a setting
FOLLOWS = re.compile(r"^(CornerWeight|F\w?[Ww]t[Dd]ist|CrossWeight|\w*SplitterHeight)$")      # from the springs, heights and fuel
ON_WHEEL = re.compile(r"^(BrakePressureBias|(Abs|Tc|ThrottleShape|TractionControl)\w*)$")
LOOKS = re.compile(r"^(\w*Led\w*|Dash\w*|DisplayPage)$")                      # the lights and the dash
CALC = re.compile(r"^Aero\w*Calc")                                          # the garage's calculator


# ---- a lap's "rig", as an agent sends it -------------------------------------------------------------
def _num(v, what, lo, hi, digits=2):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"rig: {what} out of range")
    return round(float(v), digits)


def _ch(rig):
    ch = rig["ch"]
    if {len(ch[k]) for k in DRIVING} != {len(ch["st"])} or not 50 <= len(ch["st"]) <= MAX_POINTS:
        raise ValueError("rig: channels of another length")
    return {k: [_num(x, k, lo, hi, dec) for x in ch[k]] for k, (lo, hi, dec) in DRIVING.items()}


def _geo(rig):
    k, b = rig["geo"]
    return [_num(x, "geo", lo, hi, 3) for x, (lo, hi) in zip((k, b), LENGTHS)]


def _heights(rig):
    h = rig["heights"]
    if ("low" in h) != ("low_d" in h):
        raise ValueError("rig: the lowest point without its place")
    return {k: _num(h[k], k, lo, hi, 1) for k, (lo, hi) in HEIGHTS.items() if k in h or k in ("front", "rear")}


def _tyres(rig):
    out = {}
    for w in WHEELS:
        outside, middle, inside = rig["tyres"][w]["t"]
        out[w] = {"p": _num(rig["tyres"][w]["p"], "pressure", 0, 1000, 1), "t": [_num(x, "temperature", -50, 500, 1) for x in (outside, middle, inside)]}
    return out


PARTS = {"ch": _ch, "geo": _geo, "heights": _heights, "abs_share": lambda rig: _num(rig["abs_share"], "abs_share", 0, 100, 1), "tyres": _tyres}


def _driven(rig):
    """How the car behaved on the lap (ibtcar.py since version 2): each part the file had. One that's wrong is left out: the
    setup and the other parts are worth keeping."""
    out = {"wet": True} if rig.get("wet") is True else {}
    for k, check in PARTS.items():
        if rig.get(k) is not None:
            try:
                out[k] = check(rig)
            except (ValueError, TypeError, KeyError, AttributeError):
                pass
    return out


def validate(rig):
    """A lap's "rig" as it's stored; ValueError says what's wrong."""
    if not isinstance(rig, dict) or not isinstance(rig.get("setup"), dict):
        raise ValueError("rig: no setup")
    v, values, dc = rig.get("v"), rig["setup"], rig.get("dc") or {}
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= RIG_V:
        raise ValueError("rig: unknown version")
    if not 0 < len(values) <= MAX_VALUES or not all(
            isinstance(k, str) and isinstance(x, str) and 0 < len(k) <= MAX_KEY and len(x) <= MAX_TEXT for k, x in values.items()):
        raise ValueError("rig: not a setup")
    if rig.get("name") is not None and not isinstance(rig["name"], str) or not isinstance(dc, dict):
        raise ValueError("rig: not a setup")
    out = {"v": min(v, KNOWN_V), "setup": dict(values), "name": (rig.get("name") or "").strip()[:MAX_TEXT] or None,
           "modified": rig.get("modified") is True,
           "dc": {k: _num(dc[k], k, lo, hi) for k, (_, lo, hi) in WHEEL.items() if dc.get(k) is not None}}
    for k, (lo, hi) in NUMBERS.items():
        out[k] = None if rig.get(k) is None else _num(rig[k], k, lo, hi)
    return {**out, **_driven(rig)}


def summary(rig):
    """What the laps' index keeps of it: "drive": its driving data is there, "geo" the car's lengths by its file, "press" how hot
    the tyres were (the pressure of the four, kPa)."""
    out = {"setup_id": setup_id(rig["setup"]), "setup_name": rig["name"], "setup_modified": rig["modified"], "rig_v": rig["v"],
           **{k: rig.get(k) for k in ("dc", *NUMBERS)}}
    if rig.get("ch"):
        out["drive"] = True
    if rig.get("geo"):
        out["geo"] = rig["geo"]
    if rig.get("tyres"):
        out["press"] = round(statistics.fmean(rig["tyres"][w]["p"] for w in WHEELS), 1)
    if rig.get("wet"):
        out["wet"] = True
    return out


# ---- what makes a setup ------------------------------------------------------------------------------
def kind(key, heights=False):
    """"set" (an option in the garage), "follows" (from the others), "wheel", or None: not worth showing.
    heights: this car's ride heights follow from its spring perches."""
    *path, leaf = key.split("/")
    if CALC.match(path[-1] if path else "") or MEASURED.match(leaf) or LOOKS.match(leaf) or leaf == "FuelLevel":
        return None
    if ON_WHEEL.match(leaf):
        return "wheel"
    if FOLLOWS.match(leaf) or (heights and leaf == "RideHeight"):
        return "follows"
    return "set"


def _perches(values):
    return any("PerchOffset" in k for k in values)


def setup_id(values):
    """The same for the same garage."""
    h = _perches(values)
    own = sorted((k, v) for k, v in values.items() if kind(k, h) == "set")
    return hashlib.sha1(repr(own).encode()).hexdigest()[:12]


WORDS = {"arb": "ARB", "rarb": "Rear ARB", "farb": "Front ARB", "rh": "ride height", "ls": "low speed", "hs": "high speed", "comp": "compression",
         "rbd": "rebound", "cyl": "cylinder", "diff": "diff", "toein": "toe-in", "omi": "", "imo": ""}


def words(name):
    """iRacing's name in words: "LsCompDamping" -> "Low speed compression damping"."""
    if re.match(r"F\w?[Ww]t[Dd]ist$", name):
        return "Weight on the front"
    parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name.replace("ToeIn", "Toein")) or [name]
    text = " ".join(w for w in (WORDS.get(p.lower(), p.lower()) for p in parts) if w)
    return text[:1].upper() + text[1:]


def label(key):
    """(where, what) of an option: ("Left front", "Camber")."""
    *path, leaf = key.split("/")
    where, what = words(path[-1]) if path else "", words(leaf)
    if what.startswith("ARB") and where.split(" ")[0] in ("Front", "Rear"):
        what = where.split(" ")[0] + " " + what                       # which of the two
    return where, what


SIDES = re.compile(r"Left(?=Front|Rear)")


def options(a, b=None):
    """The garage of one setup, or of two beside each other: [{"where", "what", "kind", "a", "b"}] in
    iRacing's order. Left and right are one row when they're the same (on both setups)."""
    b = a if b is None else b
    keys = list(a) + [k for k in b if k not in a]
    h, out, done = _perches(a) or _perches(b), [], set()
    for k in keys:
        what = kind(k, h)
        if what is None or k in done:
            continue
        where, name = label(k)
        twin = SIDES.sub("Right", k)
        if twin != k and (a.get(k), b.get(k)) == (a.get(twin), b.get(twin)) and (twin in a or twin in b):
            done.add(twin)
            where = re.sub(r"^Left (\w)", lambda m: m.group(1).upper(), where) + ", both sides"
        out.append({"where": where, "what": name, "kind": what, "a": a.get(k), "b": b.get(k)})
    return out


def diff(a, b):
    """{"changed": the options that differ, "follows": what differs because of them, "same": how many
    options are the same}."""
    rows = options(a, b)
    return {"changed": [r for r in rows if r["kind"] == "set" and r["a"] != r["b"]],
            "follows": [r for r in rows if r["kind"] == "follows" and r["a"] != r["b"]],
            "same": sum(r["kind"] == "set" and r["a"] == r["b"] for r in rows)}


# ---- the page ------------------------------------------------------------------------------------------
def _range(vals):
    vals = [v for v in vals if v is not None]
    return [min(vals), max(vals)] if vals else None


def _typical(ls, near):
    """The median of a driver's laps at pace: at most `near` times their best."""
    best = min(s["lap_time"] for s in ls)
    return round(statistics.median(s["lap_time"] for s in ls if s["lap_time"] <= best * near), 3)


def groups(laps, near=1.03):
    """The setups of these laps (the index's, of one track and car), the last one driven first: [{"id", "label", "names", "modified", "laps", "best", "last", "lap" (one with it),
    "drivers": [{"name", "laps", "best", "typical"}], "fuel", "track_temp", "air", "wheel"}], and how many
    laps have no setup."""
    by, unknown = {}, 0
    for s in laps:
        if s.get("setup_id"):
            by.setdefault(s["setup_id"], []).append(s)
        else:
            unknown += 1
    out = []
    for sid, ls in by.items():
        when = lambda s: ((s.get("start") or 0) + (s.get("t_start") or 0), s["id"])
        ls.sort(key=when)
        who, names = {}, {}
        for s in ls:
            who.setdefault(s["driver"].lower(), []).append(s)
            if s.get("setup_name"):
                names[s["setup_name"]] = names.get(s["setup_name"], 0) + 1
        out.append({"id": sid, "names": sorted(names, key=lambda n: (-names[n], n)), "modified": bool(ls[-1].get("setup_modified")),
                    "laps": len(ls), "best": min(s["lap_time"] for s in ls), "first": ls[0].get("start") or 0, "last": ls[-1].get("start") or 0,
                    "lap": ls[-1]["id"], "fuel": _range(s.get("fuel") for s in ls), "track_temp": _range(s.get("track_temp") for s in ls),
                    "air": _range(s.get("air") for s in ls),
                    "wheel": {k: _range((s.get("dc") or {}).get(k) for s in ls) for k in WHEEL},
                    "drivers": sorted(({"name": x[0]["driver"], "laps": len(x), "best": min(s["lap_time"] for s in x), "typical": _typical(x, near)}
                                       for x in who.values()), key=lambda d: d["best"])})
    # one name for several setups (it was changed): numbered as they were first driven
    seen = {}
    for g in sorted(out, key=lambda g: (g["first"], g["id"])):
        n = g["names"][0] if g["names"] else "Setup without a name"
        seen[n] = seen.get(n, 0) + 1
        g["label"] = n + (f" ({seen[n]})" if seen[n] > 1 else "")
    return sorted(out, key=lambda g: (-g["last"], g["id"])), unknown


def compare(ga, gb, a, b):
    """Two setups (groups' entries) with their garages a and b: diff(), and what was on the wheel."""
    wheel = [{"what": WHEEL[k][0], "a": ga["wheel"][k], "b": gb["wheel"][k]} for k in WHEEL if ga["wheel"][k] or gb["wheel"][k]]
    return {**diff(a, b), "wheel": wheel}
