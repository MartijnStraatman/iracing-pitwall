"""Stint plan: who drives which laps of a timed race, when, and the fuel at each stop, worked out
before the race (the dashboard's Stint plan page). Hub side, stdlib.

A plan (PlanStore, <data>/plans.json) holds what people chose; everything they left empty is None and
is filled in each time it's shown, so a practice session after the plan was made still improves it:
  numbers()   each driver's lap time and fuel per lap at the track, from the team's own laps
  schedule()  the stints: as few stops as the fuel allows, the driving time shared out fairly
  follow()    during the race, for a plan with `live` on: what's left of it from where the car is now
Times are the hub's epoch seconds; fuel follows teamcore's plan: `reserve` laps left at each stop,
`margin` laps more in the last fill, every other stop fills the tank."""
from __future__ import annotations

import json
import math
import os
import secrets
import statistics
import threading
import time

from teamcore import FILL_LPS

WET_LAP = 1.17            # a wet lap against a dry one while we have no wet laps there (Monza, December 2026)
WET_FUEL = 0.95           # ... and its fuel (pitcore's wet_fuel_factor)
FORMATION_LAPS = 1.25     # fuel burned before the green flag, in laps (pitcore's default)
SAME_PACE = 1.07          # a lap from an agent that didn't say wet or dry counts as dry this close to a quick one
SKIP_PCT = 15.0           # saving more than this to skip a stop isn't worth mentioning
MAX_PLANS, MAX_DRIVERS, MAX_STINTS = 50, 12, 120
CONDITIONS = ("dry", "wet")
LIVE_AROUND = 3 * 3600.0  # a race this long before a plan's start or after its end can still be that plan's


# ---- what the team's own laps say ------------------------------------------------------------
def numbers(cars, same):
    """{"drivers": {name: {"dry": {lap, fpl, laps}, "wet": {...}}}, "stops", "stops_here"} from the hub's
    sessions (TeamCar). same(meta): is it the plan's track and car. stops: what ours cost in races
    [(seconds, litres added, fill rate)], at this track if there are any, else elsewhere."""
    dry, wet, unknown, here, away = {}, {}, {}, [], []
    for c in cars:
        laps = c.lap_list()
        if same(c.meta):
            for l in laps:
                if l["green"] and l.get("driver"):
                    kind = unknown if l.get("wet") is None else wet if l["wet"] and (l.get("compound") or 0) >= 1 else dry
                    kind.setdefault(l["driver"], []).append(l)
        if str(c.meta.get("session_type") or "").lower().startswith("race"):
            lap_t = c.stats()["lap_recent"]
            rate = c.fill_rate()[0]
            (here if same(c.meta) else away).extend((v, added, rate) for v, added in c._losses(lap_t) if added is not None)
    # laps from before the agents sent the weather: dry when they're about as quick as the quick ones
    times = sorted(l["lap_time"] for ls in (list(dry.values()) or list(unknown.values())) for l in ls)
    if times:
        quick = times[len(times) // 4]
        for d, ls in unknown.items():
            dry.setdefault(d, []).extend(l for l in ls if l["lap_time"] <= quick * SAME_PACE)
    out = {}
    for cond, by in (("dry", dry), ("wet", wet)):
        for d, ls in by.items():
            fuel = [l["fuel_used"] for l in ls if l["valid"]]
            if ls:
                out.setdefault(d, {})[cond] = {"lap": round(statistics.mean(l["lap_time"] for l in ls), 3), "laps": len(ls),
                                               "fpl": round(statistics.mean(fuel), 3) if fuel else None}
    return {"drivers": out, "stops": here or away, "stops_here": bool(here)}


def fill_in(doc, nums, fuel_data=None, tank=None, formation=None, pit_loss=55.0):
    """The numbers schedule() works with, each with where it comes from: what the plan says ("you"),
    else the driver's own laps, else the team's average, else the fuel data (`fuel_data`: L per lap)."""
    def val(v, *others):
        if v is not None:
            return {"v": v, "from": "you"}
        return next(({"v": x, "from": src} for x, src in others if x is not None), {"v": None, "from": None})
    base = {"tank": val(doc["tank"], (tank, "fuel data"), (100.0, "default")),
            "formation": val(doc["formation"], (formation, "fuel data"), (FORMATION_LAPS, "default"))}
    full = base["tank"]["v"]
    seen = [max(5.0, v + (full - added) / rate) for v, added, rate in nums["stops"]]
    base["pit_loss"] = val(doc["pit_loss"], (round(statistics.median(seen), 0) if seen else None,
                                            f"your {'races here' if nums['stops_here'] else 'other races'}"),
                           (pit_loss, "default"))
    low = {k.lower(): v for k, v in nums["drivers"].items()}
    team = {}
    for cond in CONDITIONS:
        for key in ("lap", "fpl"):
            vals = [d[cond][key] for d in nums["drivers"].values() if cond in d and d[cond][key] is not None]
            team[cond, key] = statistics.mean(vals) if vals else None
    out = {"base": base, "drivers": {}}
    for d in doc["drivers"]:
        own, res = low.get(d["name"].lower()) or {}, {}
        for key, dec, wetter in (("lap", 3, WET_LAP), ("fpl", 3, WET_FUEL)):
            o = own.get("dry") or {}
            x = val(d["dry"][key], (o.get(key), f"{o.get('laps')} laps"), (team["dry", key], "team average"),
                    (fuel_data if key == "fpl" else None, "fuel data"))
            res.setdefault("dry", {})[key] = {**x, "v": None if x["v"] is None else round(x["v"], dec)}
            o, dry_v = own.get("wet") or {}, res["dry"][key]["v"]
            x = val(d["wet"][key], (o.get(key), f"{o.get('laps')} wet laps"), (team["wet", key], "team average"),
                    (dry_v * wetter if dry_v is not None else None, "estimated from dry"))
            res.setdefault("wet", {})[key] = {**x, "v": None if x["v"] is None else round(x["v"], dec)}
        out["drivers"][d["name"]] = res
    return out


# ---- the stints ------------------------------------------------------------------------------
def schedule(doc, nums, cond="dry", now=None):
    """The race stint by stint. nums: fill_in's. What the plan sets for a stint (its driver, its laps)
    stays, the rest is worked out. The race ends at our first crossing after the clock runs out, as the
    agent counts it for the leader; `margin` covers a lap more. now: the race so far (follow()); the
    first stint is then the rest of the one being driven."""
    base = {k: v["v"] for k, v in nums["base"].items()}
    tank, full_loss, reserve, margin = base["tank"], base["pit_loss"], doc["reserve"], doc["margin"]
    names = [d["name"] for d in doc["drivers"]]
    if not names:
        return {"missing": ["Add at least one driver."]}
    lap = {n: nums["drivers"][n][cond]["lap"]["v"] for n in names}
    fpl = {n: nums["drivers"][n][cond]["fpl"]["v"] for n in names}
    missing = [f"{n}: enter {' and '.join(x)}." for n in names
               for x in [[t for t, v in (("a lap time", lap[n]), ("fuel per lap", fpl[n])) if not v]] if x]
    if missing:
        return {"missing": missing}
    length, start, given = doc["minutes"] * 60.0, doc["start"], doc["stints"][cond]
    if now:
        length, start, given = now["length"], now["start"], now["pins"]
    number, before = (now["number"], now["before"]) if now else (0, [])
    avail = {d["name"]: (d["from"], d["to"]) for d in doc["drivers"]}
    pins = [{"driver": g["driver"] if g["driver"] in lap else None, "laps": g["laps"],
             "prefer": [n for n in g.get("prefer") or () if n in lap]} for g in given]
    if now:
        pins[0]["driver"] = now["driver"]                # also someone who isn't in the plan
        avail.setdefault(now["driver"], (None, None))

    def tank_laps(n, first):                             # laps on a full tank with the reserve left
        return max(1, math.floor((tank - (base["formation"] * fpl[n] if first else 0.0)) / fpl[n] - reserve + 1e-9))

    def loss(add):                                       # a stop's fuel takes the time in the stall, the rest stays
        return max(5.0, full_loss - (tank - add) / FILL_LPS)

    def away(n, t0, t1):                                 # seconds of [t0, t1] the driver can't be there
        a, b = avail[n]
        return (max(0.0, min(t1, a - start) - t0) if a is not None else 0.0) + (max(0.0, t1 - max(t0, b - start)) if b is not None else 0.0)

    def run(even):
        """even: how many stints to spread the laps over (None: as long as the tank lasts)."""
        t, done, out, issues, spent = 0.0, 0, [], [], {n: 0.0 for n in names}      # t: with a full tank's stop
        if now:
            t, done = now["t"], now["lap"]
            spent.update({n: 0.0 for n in (now["driver"],)}, **now["spent"])
        ahead = {n: sum(1 for p in pins[1:] if p["driver"] == n) for n in names}
        for i in range(MAX_STINTS):
            pin = pins[i] if i < len(pins) else {"driver": None, "laps": None, "prefer": []}
            if i and pin["driver"]:
                ahead[pin["driver"]] -= 1
            last = before + [s["driver"] for s in out]
            here = now if now and i == 0 else None       # the stint being driven: from the car, not the plan

            def rank(n):
                k = min(tank_laps(n, i == 0), max(1, math.ceil((length - t) / lap[n])))
                row = 0
                while row < len(last) and last[-1 - row] == n:
                    row += 1
                over = doc["max_row"] is not None and row >= doc["max_row"]
                b = avail[n][1]
                return (away(n, t, t + k * lap[n]) > 60, over, round(spent[n] + ahead[n] * tank_laps(n, False) * lap[n], -2),
                        b if b is not None else math.inf, bool(last) and last[-1] == n, names.index(n))
            who = pin["driver"] or next((n for n in pin["prefer"] if not any(rank(n)[:2])), None) or min(names, key=rank)
            la, fu = (here["lap_s"], here["fpl"]) if here else (lap[who], fpl[who])
            most, left = here["most"] if here else tank_laps(who, i == 0), max(1, math.ceil((length - t) / la - 1e-9))
            if here and here["left"]:                    # the car's own fuel plan: it can finish on this tank ...
                most = left = here["left"]
            elif here and here["left"] == 0:             # ... or it can't
                left = max(left, most + 1)
            want = most
            if even and i < even:                        # what's left, over the stints left
                rest = pins[i + 1:even]
                fixed = sum(p["laps"] or 0 for p in rest)
                free = even - i - sum(1 for p in rest if p["laps"])
                stops = (even - 1 - i) * full_loss
                driven = here["driven"] if here else 0
                want = min(most, max(1, math.ceil(((length - t - stops) / la - fixed + driven) / free) - driven))
            k = min(pin["laps"] or want, left)
            if here:
                k = min(k, most)
            if out:                                      # the fill before: the last one only to the flag and the margin,
                a, add = out[-1], None                   # which is a shorter stop (and maybe a lap more)
                if k >= left:
                    n = left
                    while n <= max(most, k) and add is None:
                        fill = min(tank - a["left"], max(0.0, (n + margin) * fu - a["left"]))
                        t2 = a["t1"] + loss(fill)
                        need = max(1, math.ceil((length - t2) / la - 1e-9))
                        if need <= n:
                            t, k, left, add = t2, need, need, fill
                        n = max(need, n + 1)
                add = tank - a["left"] if add is None else add
                a["add"], a["stop_s"] = round(add, 1), round(loss(add), 0)
            t1, used = t + k * la, (base["formation"] if i == 0 and not now else 0.0) * fu + k * fu
            final = k >= left
            s = {"driver": who, "driver_set": bool(pin["driver"]), "laps_set": pin["laps"] is not None, "laps": k, "most": most,
                 "first": done + 1, "last": done + k, "t0": round(t, 1), "t1": round(t1, 1), "used": round(used, 1), "add": None}
            if k > most:
                issues.append({"stint": i, "text": f"Stint {number + i + 1}: {k} laps don't fit in the tank, {most} do."})
            gone = away(who, t, t1)
            if gone > 60:
                issues.append({"stint": i, "text": f"Stint {number + i + 1}: {who} isn't available for {round(gone / 60)} of its {round((t1 - t) / 60)} minutes."})
            out.append(s)
            spent[who] += t1 - t
            done += k
            if final:
                break
            s["left"] = max(0.0, (here["fuel"] if here else tank) - used)
            t = t1 + loss(tank - s["left"])
        else:
            issues.append({"stint": None, "text": f"More than {MAX_STINTS} stints: check the numbers."})
        return out, issues, spent

    out, issues, spent = run(None)
    if doc["split"] == "even" and len(out) > 1:
        even, i2, s2 = run(len(out))
        if len(even) <= len(out):
            out, issues, spent = even, i2, s2
    if doc["max_row"]:
        row, was = 0, None
        for i, who in enumerate(before + [s["driver"] for s in out], -len(before)):
            row, was = row + 1 if who == was else 1, who
            if i >= 0 and row > doc["max_row"]:
                s = out[i]
                issues.append({"stint": i, "text": f"Stint {number + i + 1}: {s['driver']} drives {row} stints in a row, the most is {doc['max_row']}."})
    drivers = []
    for n in names:
        laps = sum(s["laps"] for s in out if s["driver"] == n) + (now["laps"].get(n, 0) if now else 0)
        drivers.append({"name": n, "laps": laps, "stints": sum(1 for s in out if s["driver"] == n) + before.count(n), "time_s": round(spent[n], 0)})
        if doc["min_laps"] and laps < doc["min_laps"]:
            issues.append({"stint": None, "text": f"{n} drives {laps} laps, the least is {doc['min_laps']}."})
        elif not laps:
            issues.append({"stint": None, "text": f"{n} doesn't drive."})
    for s in out:
        if "left" in s:
            s["left"] = round(s["left"], 1)
        s["from"], s["to"] = round(start + s.pop("t0")), round(start + s.pop("t1"))
    return {"stints": out, "drivers": drivers, "issues": issues, "laps": out[-1]["last"], "stops": len(out) - 1,
            "finish": out[-1]["to"], "skip": None if now else _skip(out, lap, fpl, base, reserve, length, loss)}


def _skip(out, lap, fpl, base, reserve, length, loss):
    """One stop fewer: the fuel per lap that does it when everyone keeps to it all race (whole laps on
    each tank, the reserve left). None when there's no stop or it takes too much."""
    n, total = len(out) - 1, sum(s["laps"] for s in out)
    if n < 1:
        return None
    avg = sum(s["laps"] * lap[s["driver"]] for s in out) / total
    now = sum(s["laps"] * fpl[s["driver"]] for s in out) / total
    laps = math.ceil((length - (n - 1) * loss(base["tank"])) / avg - 1e-9)

    def reach(f):                                        # the laps n tanks last
        return math.floor(base["tank"] / f - base["formation"] - reserve + 1e-9) + (n - 1) * math.floor(base["tank"] / f - reserve + 1e-9)
    need = math.floor(now * 100) / 100
    while need > now * (1 - SKIP_PCT / 100) and reach(need) < laps:
        need = round(need - 0.01, 2)
    return {"stops": n - 1, "fpl": need, "now": round(now, 2), "pct": round(100 * (now - need) / now, 1)} if reach(need) >= laps else None


# ---- during the race ---------------------------------------------------------------------------
def on_wets(car):
    r = car.race or {}
    return bool(r.get("declared_wet")) and (r.get("compound") or 0) >= 1


def place(stops, order):
    """Which stint of the plan (`order`: its drivers) the car is in after these stops. One stop, one stint
    further, but a driver who stays in where the plan has a swap (damage, a splash, a caution) keeps their
    place: the driver whose turn it was is still next."""
    at = 0
    for x in stops:
        nxt = order[at + 1] if at + 1 < len(order) else None
        if x.get("driver_out") and not x.get("swap") and nxt and not same_name(nxt, x["driver_out"]):
            continue
        at += 1
    return at


def follow(doc, nums, order, car, st, fuel_plan, prefer=None):
    """What's left of the plan from where the car is: the stint being driven (its end is the Car page's box
    lap, `fuel_plan` = TeamCar.plan(), or earlier when the plan says so) and the ones after it. order: the
    drivers as the plan had them before the race; prefer: {stint: driver} picked the last time, so an
    automatic choice doesn't change every lap. None before there's anything to go by."""
    r, cond = car.race or {}, "wet" if on_wets(car) else "dry"
    names = {d["name"].casefold(): d["name"] for d in doc["drivers"]}
    plan_name = lambda n: names.get(" ".join(str(n or "").split()).casefold(), n)
    driver, stops = plan_name(car.meta.get("current_driver")), car.stint_stops()
    if not driver or not names:
        return {"missing": ["Add at least one driver."]} if not names else None
    idx, at = len(stops), place(stops, order)
    racing = (r.get("state") or 0) >= 4
    prog = max(0.0, r.get("our_prog") or 0.0) if racing else 0.0
    lap, since = int(prog), 0
    if stops:
        p = stops[-1].get("progress_out")
        since = min(lap, round(p) if p is not None else stops[-1].get("lap") or lap)
    own = (nums["drivers"].get(driver) or {}).get(cond) or {}
    known = [x[cond] for x in nums["drivers"].values()]
    pick = lambda v, key: v or (own.get(key) or {}).get("v") or next((x[key]["v"] for x in known if x[key]["v"]), None)
    lap_s, fpl = pick(fuel_plan.get("lap_time"), "lap"), pick(fuel_plan.get("fpl"), "fpl")
    if not lap_s or not fpl:
        return {"missing": [f"{driver}: enter a lap time and fuel per lap."]}
    tank, box = nums["base"]["tank"]["v"], fuel_plan.get("box_lap")
    fuel, left = fuel_plan.get("fuel"), None
    if fuel_plan.get("status") in ("box", "stop", "to_finish") and fuel is not None and racing:
        fuel += (prog - lap) * fpl                       # as the lap started
        if fuel_plan["status"] == "to_finish":
            left = max(1, math.ceil(fuel_plan["finish"]) - lap)
        elif fuel_plan.get("stops_needed"):
            left = 0
    else:                                                # no fuel plan yet (the first laps, a swap just now): a full tank
        first = nums["base"]["formation"]["v"] * fpl if not idx else 0.0
        fuel = tank - first - (lap - since) * fpl
        box = since + max(1, math.floor((tank - first) / fpl - doc["reserve"] + 1e-9))
    t = max(0.0, car.race_t - (r.get("green_t") or 0.0)) if racing else 0.0
    rest = r.get("time_remain") if r.get("finish_kind") == "time" else r.get("finish_in_s")
    if not racing or rest is None:
        rest = max(0.0, doc["minutes"] * 60.0 - t)
    start = car.race_wall - t if racing else doc["start"]
    pins = doc["stints"][cond] or [{"driver": g["driver"], "laps": None} for g in doc["stints"]["dry"]]
    pin = lambda i: pins[i] if i < len(pins) else {"driver": None, "laps": None}
    fixed = pin(at)["laps"] if place(stops[:-1], order) < at or not idx else None      # not after an extra stop
    togo = fixed - (lap - since) if fixed else None      # over the plan's laps already: until the box lap
    ahead = [{"driver": None, "laps": togo if togo and togo > 0 else None}]
    drove = [plan_name(x.get("driver_in")) for x in stops]
    on_plan = all(same_name(a, order[place(stops[:i], order)] if place(stops[:i], order) < len(order) else None)
                  for i, a in enumerate(drove + [driver]))
    for i in range(1, MAX_STINTS - at):
        g, planned = pin(at + i), order[at + i] if at + i < len(order) else None
        old = (prefer or {}).get(idx + i)
        ahead.append({**g, "prefer": [n for n in ((planned, old) if on_plan else (old, planned)) if n]})
    spent, laps = {}, {}
    for l in st["laps"]:
        n = plan_name(l.get("driver"))
        if n and l["lap"] <= lap:
            laps[n] = laps.get(n, 0) + 1
            spent[n] = spent.get(n, 0.0) + max(0.0, l.get("lap_time") or 0.0)
    into = (prog - lap) * lap_s                          # since the line
    out = schedule(doc, nums, cond, {
        "t": t - into, "lap": lap, "length": t + rest, "start": start, "driver": driver, "number": idx, "pins": ahead,
        "before": [n for n in drove if n], "spent": spent, "laps": laps, "driven": lap - since, "lap_s": lap_s, "fpl": fpl,
        "fuel": fuel, "most": max(1, (box if box is not None else lap + 1) - lap), "left": left})
    if "missing" in out:
        return out
    rows = [{"n": idx + i + 1, **{k: s.get(k) for k in ("driver", "driver_set", "first", "last", "laps", "from", "to", "add")}}
            for i, s in enumerate(out["stints"])]
    rows[0]["first"], rows[0]["laps"] = since + 1, rows[0]["last"] - since
    nxt = None
    if len(rows) > 1:
        nxt = {"n": idx + 2, "driver": rows[1]["driver"], "lap": rows[0]["last"], "swap": rows[1]["driver"] != driver,
               "in_s": round(max(0.0, rows[0]["to"] - start - t))}
    return {"cond": cond, "at": at, "driver": driver, "in_plan": driver in names.values(), "stints": rows, "next": nxt,
            "issues": [x["text"] for x in out["issues"]], "drivers": out["drivers"], "finish": out["finish"]}


def same_name(a, b):
    return bool(a and b) and " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


# ---- the plans people made ---------------------------------------------------------------------
def _num(v, what, lo, hi, whole=False):
    if v is None or v == "":
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"{what}: a number from {lo:g} to {hi:g}")
    if whole and v != int(v):
        raise ValueError(f"{what}: a whole number")
    return int(v) if whole else float(v)


def _text(v, what, n=80, need=True):
    v = " ".join(str(v).split())[:n] if isinstance(v, str) else ""
    if need and not v:
        raise ValueError(f"{what} is missing")
    return v


def validate(doc):
    """A plan as it's stored: known fields only. ValueError says what's wrong."""
    if not isinstance(doc, dict):
        raise ValueError("a plan is an object")
    start, minutes = _num(doc.get("start"), "Start", 1e9, 1e11), _num(doc.get("minutes"), "Race length (minutes)", 10, 2880)
    if start is None or minutes is None:
        raise ValueError("The start and the race length are needed.")
    out = {"name": _text(doc.get("name"), "The name", need=False), "track": _text(doc.get("track"), "The track"),
           "track_name": _text(doc.get("track_name"), "", need=False), "car": _text(doc.get("car"), "The car"),
           "car_name": _text(doc.get("car_name"), "", need=False), "start": start, "minutes": minutes,
           "tank": _num(doc.get("tank"), "Tank", 5, 500), "pit_loss": _num(doc.get("pit_loss"), "What a stop costs", 5, 600),
           "formation": _num(doc.get("formation"), "Formation lap", 0, 5),
           "max_row": _num(doc.get("max_row"), "Stints in a row", 1, 50, True), "min_laps": _num(doc.get("min_laps"), "Laps per driver", 1, 5000, True),
           "split": "even" if doc.get("split") == "even" else "full", "live": doc.get("live") is True, "drivers": [], "stints": {}}
    for key, default, what in (("reserve", 0.3, "Reserve"), ("margin", 1.0, "Spare laps")):
        v = _num(doc.get(key), what, 0, 10)
        out[key] = default if v is None else v
    drivers = doc.get("drivers") or []
    if not isinstance(drivers, list) or len(drivers) > MAX_DRIVERS:
        raise ValueError(f"At most {MAX_DRIVERS} drivers")
    for d in drivers:
        if not isinstance(d, dict):
            raise ValueError("a driver is an object")
        name = _text(d.get("name"), "A driver's name", 60)
        if name.lower() in [x["name"].lower() for x in out["drivers"]]:
            raise ValueError(f"{name} is in the plan already.")
        row = {"name": name, "from": _num(d.get("from"), f"{name}: from", 1e9, 1e11), "to": _num(d.get("to"), f"{name}: until", 1e9, 1e11)}
        for cond in CONDITIONS:
            x = d.get(cond) if isinstance(d.get(cond), dict) else {}
            row[cond] = {"lap": _num(x.get("lap"), f"{name}: lap time (seconds)", 10, 1200), "fpl": _num(x.get("fpl"), f"{name}: fuel per lap", 0.1, 50)}
        out["drivers"].append(row)
    given = doc.get("stints") if isinstance(doc.get("stints"), dict) else {}
    for cond in CONDITIONS:
        rows = given.get(cond) or []
        if not isinstance(rows, list) or len(rows) > MAX_STINTS:
            raise ValueError(f"At most {MAX_STINTS} stints")
        clean = []
        for s in rows:
            s = s if isinstance(s, dict) else {}
            clean.append({"driver": _text(s.get("driver"), "", 60, need=False) or None, "laps": _num(s.get("laps"), "Laps", 1, 2000, True)})
        while clean and clean[-1] == {"driver": None, "laps": None}:
            clean.pop()
        out["stints"][cond] = clean
    return out


class PlanStore:
    """<data>/plans.json: {id: {doc, version, updated, by}}. Every change is one put on top of the version
    it was made on, as the fuel data's."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "plans.json")
        self.lock = threading.Lock()
        self.plans = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                for pid, p in json.load(f).items():
                    self.plans[pid] = {**p, "doc": validate(p["doc"])}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            print(f"plans.json can't be read ({e}): kept as plans.json.bad", flush=True)
            os.replace(self.path, self.path + ".bad")

    def _write(self, plans):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(plans, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.path)
        self.plans = plans

    def list(self):
        """Every plan's headline, the next race first, then the past ones, newest first."""
        now = time.time()
        with self.lock:
            rows = [{"id": k, **{f: p["doc"][f] for f in ("name", "track", "track_name", "car_name", "start", "minutes")}} for k, p in self.plans.items()]
        over = lambda r: r["start"] + r["minutes"] * 60 < now
        return sorted((r for r in rows if not over(r)), key=lambda r: r["start"]) + sorted((r for r in rows if over(r)), key=lambda r: -r["start"])

    def get(self, pid):
        with self.lock:
            p = self.plans.get(pid)
            return json.loads(json.dumps({"id": pid, **p})) if p else None

    def put(self, doc, pid=None, base=None, by=None):
        """A new plan (no pid) or a change to one: (id, version). LookupError: someone saved in between
        (KeyError: it's gone); OverflowError: too many plans."""
        clean = validate(doc)
        with self.lock:
            if pid is None:
                if len(self.plans) >= MAX_PLANS:
                    raise OverflowError(f"There are {MAX_PLANS} plans already: delete an old one.")
                pid, version = secrets.token_hex(4), 1
            else:
                if pid not in self.plans:
                    raise KeyError("this plan was deleted")
                version = self.plans[pid]["version"] + 1
                if base != self.plans[pid]["version"]:
                    raise LookupError("the plan was changed in the meantime")
            self._write({**self.plans, pid: {"doc": clean, "version": version, "updated": time.time(), "by": by}})
            return pid, version

    def set_live(self, pid, on, by=None):
        """Follow this plan in the race, or not. On: any other plan for the same race goes off."""
        with self.lock:
            if pid not in self.plans:
                raise KeyError("this plan was deleted")
            me, plans = self.plans[pid]["doc"], dict(self.plans)
            for k, p in self.plans.items():
                d = p["doc"]
                want = on if k == pid else d["live"] and not (on and (d["track"], d["car"]) == (me["track"], me["car"])
                                                              and abs(d["start"] - me["start"]) < 2 * LIVE_AROUND)
                if want != d["live"]:
                    plans[k] = {**p, "doc": {**d, "live": want}, "version": p["version"] + 1, "updated": time.time(), "by": by}
            self._write(plans)

    def around(self, now):
        """The plans whose race is about now, the ones to follow first, then the nearest start."""
        with self.lock:
            rows = [(k, p) for k, p in self.plans.items()
                    if p["doc"]["start"] - LIVE_AROUND <= now <= p["doc"]["start"] + p["doc"]["minutes"] * 60 + LIVE_AROUND]
        return sorted(rows, key=lambda x: (not x[1]["doc"]["live"], abs(x[1]["doc"]["start"] - now), -x[1]["updated"]))

    def delete(self, pid):
        with self.lock:
            if pid not in self.plans:
                return False
            self._write({k: v for k, v in self.plans.items() if k != pid})
            return True
