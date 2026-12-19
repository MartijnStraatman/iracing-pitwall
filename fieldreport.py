"""The pit-prediction report as data: what pitpredict's report.html showed, for the dashboard's
Report tab to draw (and redraw while the race goes on). Stdlib only.

Every prediction (one per lap per car) is scored against that car's next real stop
(pitcore.evaluate). The headline numbers are for fuel stops; final stops are judged by the
window, short stops and incidents can't be predicted from fuel, stops under caution are left out.
"""
from __future__ import annotations

import math
import statistics

from pitcore import HORIZON_BUCKETS, STOP_KINDS, bucket_of, evaluate, summarize

KIND_NOTE = {
    "fuel": "refuelling stop - what the fuel model predicts",
    "final": "fuel to the finish - timing is strategy, judge the window",
    "early": "stopped with lots of fuel left - strategy or damage",
    "short": "splash / quick fix / stop-and-go - not predictable from fuel",
    "incident": "opening laps or long repair - not predictable",
    "penalty": "served a black flag - not predictable from fuel",
}


def _r(x, n=2):
    return None if x is None else round(float(x), n)


def _stats(errs):
    if not errs:
        return {"n": 0}
    return {"n": len(errs), "mae": statistics.mean(abs(e) for e in errs), "bias": statistics.mean(errs),
            "exact_lap": sum(abs(e) < 0.5 for e in errs) / len(errs),
            "within_1": sum(abs(e) < 1.5 for e in errs) / len(errs)}


def _caution_spans(cautions, end):
    spans, start = [], None
    for c in cautions:
        if c["on"] and start is None:
            start = c["t"]
        elif not c["on"] and start is not None:
            spans.append((start, c["t"]))
            start = None
    if start is not None:
        spans.append((start, end["t"] if end and end.get("t") is not None else start + 60))
    return spans


def _progress_at(cp, t):
    """A car's progress at session time t, from its predictions (one per lap)."""
    best = None
    for p in cp:
        if p["t"] <= t:
            best = p["progress"]
        else:
            return best if best is not None else p["progress"]
    return best


def _scored(rows):
    """Fuel stops under green: what the headline numbers are about."""
    return [r for r in rows if r["err"] is not None and not r["stop_caution"] and r.get("kind", "fuel") == "fuel"]


def report_data(events, team_fuel=None):
    """events: one tracker's events (pitcore's event log). team_fuel: {lap: the team car's real
    fuel at the line at the end of that lap}, from the hub's team laps (every driver's PC)."""
    meta = next((e for e in events if e.get("type") == "meta"), {})
    cars = {c["car"]: dict(c) for c in meta.get("cars", [])}
    for e in events:                     # fuel data that arrived during the session (dashboard)
        if e.get("type") == "config_change" and e.get("car") in cars:
            cars[e["car"]].update(fpl=e.get("fpl"), tank=e.get("tank"))
    rows = evaluate(events)
    summ = summarize(rows)
    stops = sorted((e for e in events if e.get("type") == "stop"), key=lambda s: s["t"] or 0)
    preds = [e for e in events if e.get("type") == "pred"]
    cautions = [e for e in events if e.get("type") == "caution"]
    end = next((e for e in reversed(events) if e.get("type") == "end"), None)

    def label(ci):
        c = cars.get(ci, {})
        who = c.get("team") or c.get("driver") or ""
        return f"#{c.get('number', ci)} {who}".strip()

    fuel_rows = _scored(rows)
    # on wet tyres in a session declared wet (fuel/lap x wet_fuel_factor) vs the rest; fuel and
    # final stops (the rain race in the simulator: every wet stop was the last)
    cond = [r for r in rows if r["err"] is not None and not r["stop_caution"] and r.get("kind", "fuel") in ("fuel", "final")]
    conditions = None
    if any(r.get("wet") for r in cond):
        conditions = [{"name": name, **_stats([r["err"] for r in cond if bool(r.get("wet")) == wet])}
                      for name, wet in (("dry", False), ("wet", True))]
    horizon = [{"name": name, **_stats([r["err"] for r in fuel_rows if bucket_of(r["horizon"]) == name])}
               for _, _, name in HORIZON_BUCKETS]
    kinds = [{"kind": k, "label": lab, "note": KIND_NOTE[k], "stops": sum(1 for x in stops if x.get("kind") == k),
              **summarize(rows, (k,))} for k, lab in STOP_KINDS.items()]

    # per-car fuel learning vs plain VRS: the same predictions, scored both ways
    ab = [r for r in fuel_rows if r.get("err_vrs") is not None]
    learning = None
    if ab:
        learning = {"used": _stats([r["err"] for r in ab]), "vrs": _stats([r["err_vrs"] for r in ab]),
                    "changed": sum(1 for r in ab if abs(r["err"] - r["err_vrs"]) > 1e-6), "n": len(ab)}

    by_car = {}
    for r in rows:
        by_car.setdefault(r["car"], []).append(r)
    order = sorted(cars, key=lambda k: (cars[k].get("class", ""), str(cars[k].get("number"))))
    car_rows = []
    for ci in order:
        c, cs = cars[ci], [s for s in stops if s["car"] == ci]
        g = _scored(by_car.get(ci, []))
        sm = summarize(by_car.get(ci, []))
        notes = []
        if c.get("fpl") is None:
            notes.append("no fuel data")
        if sm["unexpected_stops"]:
            notes.append(f"{sm['unexpected_stops']}× predicted no stop, but stopped")
        if sm["missed"]:
            notes.append(f"{sm['missed']}× stop predicted, ran longer")
        car_rows.append({"car": ci, "label": label(ci), "model": c.get("car_name"), "class": c.get("class"),
                         "color": c.get("class_color"), "player": bool(c.get("player")), "fpl": c.get("fpl"),
                         "tank": c.get("tank"), "tank_pct": c.get("max_fuel_pct"), "tank_source": c.get("tank_source"),
                         "stops": len(cs), "caution_stops": sum(bool(s.get("caution")) for s in cs),
                         "scored": len(g), "mae": sm.get("mae") if g else None, "bias": sm.get("bias") if g else None,
                         "worst": max(g, key=lambda r: abs(r["err"]))["err"] if g else None, "notes": notes})

    stop_rows = [{"t": s["t"], "car": s["car"], "label": label(s["car"]), "lap": s["lap"],
                  "stall_s": s.get("stall_s"), "lane_s": s.get("lane_s"), "fuel_before": s.get("fuel_before_est"),
                  "fuel_added": s.get("fuel_added_est"), "full": s.get("full"),
                  "fuel_after_true": s.get("fuel_after_true"), "kind": s.get("kind"), "caution": s.get("caution"),
                  "penalty": bool(s.get("penalty")), "eval": s.get("eval", {})} for s in stops]

    # per car: how its prediction moved (x = lap it was made on, y = lap it predicted)
    spans = _caution_spans(cautions, end)
    history = []
    for ci in order:
        cp = [p for p in preds if p["car"] == ci]
        if not cp:
            continue
        cs = [s for s in stops if s["car"] == ci]
        g = _scored(by_car.get(ci, []))
        shade = []
        for a, b in spans:
            pa, pb = _progress_at(cp, a), _progress_at(cp, b)
            if pa is not None and pb is not None:
                shade.append([_r(pa), _r(pb)])
        history.append({
            "car": ci, "label": label(ci), "model": cars[ci].get("car_name"), "player": bool(cars[ci].get("player")),
            "preds": [[_r(p["progress"]), _r(p["point"]), _r(p.get("earliest")), _r(p["latest"]), p.get("stint", 0)]
                      for p in cp if p.get("status") == "stop"],
            "stops": [[_r(s["progress"]), s["lap"], bool(s.get("caution"))] for s in cs],
            "cautions": shade, "n": len(g),
            "mae": statistics.mean(abs(r["err"]) for r in g) if g else None})

    # the fuel model on our own car: estimated vs real. Real comes from the tracker's own PC while
    # it drove (fuel_true), else from the team car's laps on the hub (whoever drove).
    fuel_check = None
    player = next((c for c in cars.values() if c.get("player")), None)
    if player:
        pts = []
        for p in preds:
            if p["car"] != player["car"] or p.get("fuel_est") is None:
                continue
            real, src = p.get("fuel_true"), "pc"
            if not real and team_fuel and p.get("reason") == "lap" and p["progress"] - math.floor(p["progress"]) < 0.05:
                real, src = team_fuel.get(int(math.floor(p["progress"]))), "team"
            if real:
                pts.append([_r(p["progress"]), p["lap"], _r(p["fuel_est"]), _r(real), src])
        if pts:
            diffs = [x[2] - x[3] for x in pts]
            fuel_check = {"points": pts, "n": len(pts), "mean": statistics.mean(diffs),
                          "worst": max(diffs, key=abs), "from_team_laps": sum(1 for x in pts if x[4] == "team")}

    return {"track": meta.get("track"), "session_type": meta.get("session_type"),
            "subsession_id": meta.get("subsession_id"), "config": meta.get("config", {}),
            "counts": {"cars": len(cars), "stops": len(stops), "preds": len(preds)},
            "summary": summ, "final": summarize(rows, ("final",)), "kinds": kinds, "learning": learning,
            "conditions": conditions,
            "horizon": horizon, "cars": car_rows, "stops": stop_rows, "history": history,
            "fuel_check": fuel_check, "race_over": end is not None or any(e.get("type") == "checkered" for e in events),
            "warnings": [e["msg"] for e in events if e.get("type") == "warning"]}
