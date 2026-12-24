"""The race as everyone sees it, for the dashboard's Race tab: the leaderboard (positions, gaps, lap
times, averages, top speed, pit stops) from what the agents send about every car, where we'd come
out of a stop (rejoin), and the track outlines the agents draw from the driving car's speed and
heading. Only the standard library."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import statistics

GREEN_FACTOR = 1.07        # a green lap: no pit lane, caution or lap 1, and <= 1.07x a quick lap (as teamcore)
OLAP_FIELDS = ("idx", "lap", "time", "driver", "pit", "stall", "caution", "vmax", "full", "sec", "smin", "smax")
MAX_SECTORS = 30
MAX_POINTS = 5000
BOARD_KEEP_S = 3.0          # the positions come from one agent while its board is this fresh (set_pos)

# makes of more than one word ("Aston Martin Vantage GT3 EVO" -> Aston Martin); else the first word
TWO_WORD_MAKES = {"aston martin": "Aston Martin", "alfa romeo": "Alfa Romeo", "global mazda": "Mazda",
                  "skip barber": "Skip Barber", "super formula": "Super Formula", "formula vee": "Formula Vee",
                  "street stock": "Street Stock", "late model": "Late Model", "rolls royce": "Rolls-Royce"}


def car_make(name):
    """The make in a car's name as the sim reports it: "Ferrari 296 GT3" -> "Ferrari"."""
    if not name:
        return None
    words = str(name).replace("[Legacy]", "").split()
    if len(words) >= 2 and " ".join(words[:2]).lower() in TWO_WORD_MAKES:
        return TWO_WORD_MAKES[" ".join(words[:2]).lower()]
    return words[0] if words else None


# A make's logo on iRacing's public image server (no login): <slug>-logo.png. Only slugs checked
# to exist (2026-12-17, every make in iracing_catalog.json), so a page never shows a broken image.
LOGO_BASE = "https://images-static.iracing.com/img/logos/partners/"
LOGOS = {"acura", "astonmartin", "audi", "bmw", "cadillac", "chevrolet", "classicteamlotus", "dallara", "ferrari",
         "ford", "formulavee", "holden", "honda", "hpd", "hyundai", "kia", "lamborghini", "legends", "ligier", "mazda",
         "mclaren", "mercedes", "nascar", "nissan", "pontiac", "porsche", "radical", "rayracing", "renault",
         "rileytechnologies", "ruf", "scca", "skipbarber", "subaru", "toyota", "volkswagen", "williams"}
LOGO_ALIASES = {"mercedesamg": "mercedes", "mercedesbenz": "mercedes", "vw": "volkswagen", "lotus": "classicteamlotus",
                "ray": "rayracing", "riley": "rileytechnologies"}


def car_logo(make):
    """The URL of a make's logo, or None."""
    slug = re.sub(r"[^a-z0-9]", "", str(make or "").lower())
    slug = LOGO_ALIASES.get(slug, slug)
    return f"{LOGO_BASE}{slug}-logo.png" if slug in LOGOS else None


def _ok(v):
    return v is not None and v > 0


def num_list(v, lo, hi, nd=3):
    """A lap's sector times or speeds as an agent sent them: a list of numbers within lo..hi
    (at most MAX_SECTORS), rounded; None if it isn't one."""
    if not isinstance(v, list) or not 2 <= len(v) <= MAX_SECTORS:
        return None
    out = []
    for x in v:
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not lo <= x <= hi:
            return None
        out.append(round(float(x), nd))
    return out


def lap_extras(m):
    """The sector times (s) and each sector's lowest and highest speed (km/h, the driving PC's
    own car) of a lap message, checked; the speeds only with as many sectors as the times."""
    sec = num_list(m.get("sec"), 0.05, 3600.0)
    smin, smax = num_list(m.get("smin"), 0.0, 600.0, 1), num_list(m.get("smax"), 0.0, 600.0, 1)
    if not sec or not smin or not smax or not len(sec) == len(smin) == len(smax):
        smin = smax = None
    return {"sec": sec, "smin": smin, "smax": smax}


class Board:
    """One session: the line-up (who drives which car), the newest positions from one agent at a
    time (set_pos, so two PCs don't flap) and every car's laps (`olap`, one record per car and lap,
    merged from all agents)."""

    def __init__(self):
        self.lineup = {}            # idx -> {num, driver, team, car, car_path, class, color}
        self.lineup_sig = None
        self.pos = None             # the newest positions as an agent sent them (arrays by "idx")
        self.pos_t = -1e9
        self.pos_wall = 0.0
        self.pos_from = None        # the agent whose board this is (set_pos)
        self.laps = {}              # idx -> {lap: olap record}
        self.seen = {}              # idx -> drivers seen in that car, in order

    # ---- input ----------------------------------------------------------------
    def set_lineup(self, cars):
        """True if the line-up changed (then it's worth saving)."""
        if not isinstance(cars, list):
            return False
        sig = json.dumps(cars, sort_keys=True)
        if sig == self.lineup_sig:
            return False
        self.lineup_sig = sig
        self.lineup = {int(c["idx"]): c for c in cars if isinstance(c, dict) and c.get("idx") is not None}
        for idx, c in self.lineup.items():
            self._saw(idx, c.get("driver"))
        return True

    def set_pos(self, b, t, wall, source=None):
        """The newest positions, from one agent at a time: kept while its board is fresh (< BOARD_KEEP_S
        on the hub's clock). Each PC's sim places the other cars a little differently, and the two
        PCs' session times differ a little: taking both, the dots went back and forth (Monza
        2026-12-19)."""
        if not isinstance(b, dict) or not isinstance(b.get("idx"), list):
            return False
        if source != self.pos_from and self.pos_from is not None and wall - self.pos_wall < BOARD_KEEP_S:
            return False
        if source == self.pos_from and t < self.pos_t - 0.25:
            return False
        self.pos, self.pos_t, self.pos_wall, self.pos_from = b, t, wall, source
        return True

    def add_lap(self, m):
        """Merge one agent's record of a car's lap; returns the merged record if it changed."""
        try:
            idx, lap = int(m["idx"]), int(m["lap"])
        except (KeyError, TypeError, ValueError):
            return None
        new = {k: m.get(k) for k in OLAP_FIELDS}
        new["idx"], new["lap"] = idx, lap
        for k in ("pit", "stall", "caution", "full"):
            new[k] = bool(new[k])
        new.update(lap_extras(m))
        laps = self.laps.setdefault(idx, {})
        old = laps.get(lap)
        if old is None:
            rec = new
        else:
            rec = dict(old)
            if not _ok(rec.get("time")) and _ok(new.get("time")):
                rec["time"] = new["time"]
            if new.get("full") and not old.get("full"):          # saw the whole lap: its flags win
                for k in ("pit", "stall", "caution", "vmax", "full"):
                    rec[k] = new.get(k)
            elif new.get("full") == old.get("full"):
                for k in ("pit", "stall", "caution"):
                    rec[k] = bool(old.get(k) or new.get(k))
                if _ok(new.get("vmax")) and (not _ok(old.get("vmax")) or new["vmax"] > old["vmax"]):
                    rec["vmax"] = new["vmax"]
            if new.get("sec") and not old.get("sec"):
                rec["sec"] = new["sec"]
            if new.get("smin") and not old.get("smin"):          # the driving PC's: the car's own speed
                rec["smin"], rec["smax"] = new["smin"], new["smax"]
            rec["driver"] = old.get("driver") or new.get("driver")
            if rec == old:
                return None
        laps[lap] = rec
        self._saw(idx, rec.get("driver"))
        return rec

    def load_lap(self, rec):
        try:
            idx, lap = int(rec["idx"]), int(rec["lap"])
        except (KeyError, TypeError, ValueError):
            return
        self.laps.setdefault(idx, {})[lap] = rec           # later records of the same lap win
        self._saw(idx, rec.get("driver"))

    def _saw(self, idx, driver):
        if driver and driver not in self.seen.setdefault(idx, []):
            self.seen[idx].append(driver)

    # ---- output ---------------------------------------------------------------
    def car_stats(self, idx):
        laps = [self.laps[idx][k] for k in sorted(self.laps.get(idx, {}))]
        timed = [l for l in laps if _ok(l.get("time"))]
        cand = [l for l in timed if l["lap"] > 1 and not l.get("pit") and not l.get("caution")]
        green = []
        if cand:
            ref = sorted(l["time"] for l in cand)[len(cand) // 4]
            green = [l["time"] for l in cand if l["time"] <= ref * GREEN_FACTOR]
        stops, prev = 0, None
        for l in laps:                                     # a stop: laps in the stall in a row
            if l.get("stall"):
                if prev is None or l["lap"] != prev + 1:
                    stops += 1
                prev = l["lap"]
        speeds = [l["vmax"] for l in laps if _ok(l.get("vmax")) and not l.get("pit")]
        return {"best_olap": min((l["time"] for l in timed), default=None),
                "avg": round(statistics.mean(green), 3) if green else None,
                "avg5": round(statistics.mean(green[-5:]), 3) if green else None,
                "green_laps": len(green), "vmax": max(speeds) if speeds else None, "stops": stops}

    def rows(self, session_type, us=None):
        """The leaderboard: one row per car, in order (a race: position; else: best lap), with gaps
        to the leader and the car ahead, overall and in the car's class."""
        b = self.pos or {}
        idxs = b.get("idx") or list(self.lineup)
        race = str(session_type or "").lower().startswith("race")

        def col(k, i):
            arr = b.get(k)
            return arr[i] if isinstance(arr, list) and i < len(arr) else None

        rows = []
        for i, idx in enumerate(idxs):
            lu = self.lineup.get(idx, {})
            st = self.car_stats(idx)
            lc, pct = col("lc", i), col("pct", i)
            prog = lc + pct if lc is not None and lc >= 0 and pct is not None and pct >= 0 else None
            best = col("best", i)
            best = best if _ok(best) else st["best_olap"]
            last = col("last", i)
            row = {"idx": idx, "us": idx == us, "num": lu.get("num"), "team": lu.get("team"),
                   "driver": lu.get("driver"), "drivers": list(self.seen.get(idx, [])),
                   "car": lu.get("car"), "make": car_make(lu.get("car")), "logo": car_logo(car_make(lu.get("car"))),
                   "cls": lu.get("class"),
                   "color": lu.get("color"),
                   "pos": col("pos", i) or None, "cpos": col("cpos", i) or None,
                   "laps": lc if lc is not None and lc >= 0 else None,
                   "prog": round(prog, 4) if prog is not None else None,
                   "on_pit": bool(col("pit", i)), "in_stall": bool(col("stall", i)),
                   "last": last if _ok(last) else None, "best": best, "f2": col("f2", i),
                   **{k: st[k] for k in ("avg", "avg5", "vmax", "stops", "green_laps")}}
            row["lap_s"] = row["avg"] or row["best"] or row["last"]
            rows.append(row)
        if race:
            rows.sort(key=lambda r: (r["pos"] or 999, -(r["prog"] or -1)))
        else:
            rows.sort(key=lambda r: (r["pos"] or 999, r["best"] or 1e9))
        self._gaps(rows, race, "gap", "int")
        by_class = {}
        for r in rows:
            by_class.setdefault(r["cls"], []).append(r)
        for cls_rows in by_class.values():
            self._gaps(cls_rows, race, "cgap", "cint")
        return rows

    @staticmethod
    def _gap(r, ref, race):
        """r behind ref: {"s": seconds} or {"laps": n}; None if it can't be told."""
        if r is ref:
            return None
        if not race:
            return {"s": round(r["best"] - ref["best"], 3)} if _ok(r["best"]) and _ok(ref["best"]) else None
        if r["prog"] is None or ref["prog"] is None:
            return None
        dl = ref["prog"] - r["prog"]
        if dl >= 1:
            return {"laps": int(math.floor(dl))}
        f2r, f2ref = r.get("f2"), ref.get("f2")
        if f2r is not None and f2ref is not None and f2r >= 0 and f2ref >= 0 and f2r >= f2ref:
            return {"s": round(f2r - f2ref, 3)}
        lap = r["lap_s"] or ref["lap_s"]
        return {"s": round(max(0.0, dl) * lap, 3)} if lap else None

    def _gaps(self, rows, race, gap_key, int_key):
        lead = rows[0] if rows else None
        for i, r in enumerate(rows):
            r[gap_key] = self._gap(r, lead, race)
            r[int_key] = self._gap(r, rows[i - 1], race) if i else None

    def state(self):
        return {"pos": self.pos, "t": self.pos_t}

    def load_state(self, rec):
        if isinstance(rec, dict) and isinstance(rec.get("pos"), dict):
            self.pos, self.pos_t = rec["pos"], float(rec.get("t") or 0)


TRAFFIC_S = 2.0             # a car this close on the road where we come out of the pits: traffic


def rejoin(rows, loss_s, lap_s, ahead_s=0.0):
    """Where our car (the row with "us") comes out of a stop that costs `loss_s` against driving past,
    made `ahead_s` from now: every car moved on at its pace until then (the last 5 green laps; their
    own stops aren't foreseen), ours at `lap_s`, and then our place had we stopped (the ghost) `loss_s`
    behind. Position overall and in our class before and after, the cars of our class just ahead and
    behind in race order, and every car within TRAFFIC_S of us on the road (`gap_s` > 0: ahead).
    None without our car's progress."""
    me = next((r for r in rows if r.get("us")), None)
    if not me or me.get("prog") is None or not lap_s:
        return None
    others = [r for r in rows if not r.get("us") and r.get("prog") is not None]
    at = {r["idx"]: r["prog"] + ahead_s / (r.get("avg5") or r.get("lap_s") or lap_s) for r in others}
    p_us = me["prog"] + ahead_s / lap_s
    ghost = p_us - loss_s / lap_s
    mine = [r for r in others if r.get("cls") == me.get("cls")]

    def place(p, rs):
        return 1 + sum(1 for r in rs if at[r["idx"]] > p)

    def car(r, gap):
        return {"idx": r["idx"], "num": r.get("num"), "team": r.get("team"), "driver": r.get("driver"),
                "cls": r.get("cls"), "gap_s": round(gap, 1), "pit": bool(r.get("on_pit") or r.get("in_stall"))}

    up = [r for r in mine if at[r["idx"]] > ghost]
    down = [r for r in mine if at[r["idx"]] <= ghost]
    ahead = min(up, key=lambda r: at[r["idx"]], default=None)
    behind = max(down, key=lambda r: at[r["idx"]], default=None)
    after_all = min((r for r in others if at[r["idx"]] > ghost), key=lambda r: at[r["idx"]], default=None)
    traffic = []
    for r in others:
        road = ((at[r["idx"]] - ghost + 0.5) % 1.0 - 0.5) * lap_s      # on the road, whatever the laps
        if abs(road) <= TRAFFIC_S:
            traffic.append(car(r, road))
    traffic.sort(key=lambda x: -x["gap_s"])
    return {"pos": place(ghost, others), "cpos": place(ghost, mine),
            "pos_now": place(p_us, others), "cpos_now": place(p_us, mine),
            "ahead": car(ahead, (at[ahead["idx"]] - ghost) * lap_s) if ahead else None,
            "behind": car(behind, (ghost - at[behind["idx"]]) * lap_s) if behind else None,
            "after": {"cls": ahead["idx"] if ahead else None, "all": after_all["idx"] if after_all else None},
            "traffic": traffic, "ghost": round(ghost, 4), "loss_s": round(loss_s, 1)}


class TrackMaps:
    """Track outlines by the track's path (WeekendInfo.TrackName), drawn by an agent on its driver's
    first clean lap; the one that closed best is kept. Saved in <data>/track_maps.json."""

    FILE = "track_maps.json"

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, self.FILE)
        self.maps = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.maps = {k: v for k, v in data.items() if isinstance(v, dict) and v.get("points")}
        except (OSError, ValueError):
            pass

    @staticmethod
    def key(path, name=None):
        k = (path or name or "").strip().lower()
        return k or None

    @staticmethod
    def _points(pts):
        if not isinstance(pts, list) or not 50 <= len(pts) <= MAX_POINTS:
            return None
        out = []
        for p in pts:
            if (not isinstance(p, (list, tuple)) or len(p) != 2
                    or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in p)):
                return None
            out.append([round(float(p[0]), 1), round(float(p[1]), 1)])
        return out

    def offer(self, m):
        """An agent's outline; kept if it's the first for its track or closed better. True if kept."""
        key = self.key(m.get("track_path"), m.get("track"))
        pts = self._points(m.get("points"))
        try:
            len_m, closure = float(m.get("len_m")), float(m.get("closure_m"))
        except (TypeError, ValueError):
            return False
        if not key or pts is None or not len_m > 0 or not closure >= 0:
            return False
        score, north = closure / len_m, bool(m.get("north"))
        old = self.maps.get(key)
        # a north-up outline (from an agent that reads YawNorth) beats one that isn't, else the best closed
        if old and (bool(old.get("north")), -old.get("score", 1.0)) >= (north, -score):
            return False
        body = json.dumps(pts, separators=(",", ":"))
        self.maps[key] = {"track": m.get("track"), "track_path": m.get("track_path"), "len_m": round(len_m, 1),
                          "closure_m": round(closure, 1), "score": score, "north": north, "by": m.get("from"),
                          "version": hashlib.sha256(body.encode()).hexdigest()[:12], "points": pts}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.maps, f, separators=(",", ":"))
        os.replace(tmp, self.path)
        return True

    def get(self, path, name=None):
        for k in (self.key(path), self.key(None, name)):
            if k and k in self.maps:
                return self.maps[k]
        return None


# ---- iRacing's own track maps --------------------------------------------------------------------
# Public files on iRacing's CDN (no login; it allows any origin, so the page loads them itself and
# can read their pixels): tracks_<venue>/<TrackID>-<path with dashes>/<layer>.svg, the venue being
# the start of the path (for all of the 313 maps in iRacing's 2022 list, with ART_VENUES).
ART_BASE = "https://members-assets.iracing.com/public/track-maps/"
ART_VENUES = {"nurburgring nordschleifetourist": "nurburgring_nordschleife", "nurburgring gpnochicane": "nurburgring_gp",
              "nurburgring gpshort": "nurburgring_gp", "nurburgring sprintchicane": "nurburgring_gp",
              "nurburgring sprintshort": "nurburgring_gp", "nurburgring mullenbachschleife": "nurburgring_gp",
              "nurburgring combinedshortb": "nurburgring_combined", "nurburgring combinedshorta": "nurburgring_combined",
              "nurburgring combinedlong": "nurburgring_combined"}


def art_folders(track_id, path):
    """The folders where iRacing's map of a track can be, likeliest first (URLs ending in /); [] if
    the ID or path is missing. The page tries them in turn (a missing file answers 403)."""
    toks = str(path or "").strip().lower().split()
    try:
        tid = int(track_id)
    except (TypeError, ValueError):
        return []
    if not toks or tid <= 0:
        return []
    rest = f"{tid}-" + "-".join(toks).replace("_", "-")
    out = []
    for v in [ART_VENUES.get(" ".join(toks))] + ["_".join(toks[:k]) for k in range(1, len(toks) + 1)]:
        url = f"{ART_BASE}tracks_{v}/{rest}/" if v else None
        if url and url not in out:
            out.append(url)
    return out
