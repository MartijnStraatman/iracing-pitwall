"""Team car state - merges what every teammate's agent sends into one picture of the team car.

Only the PC of the driver who is in the car can read the car's fuel. Every other PC sees the
car only from the outside (position, lap times, pit road). So each agent sends:
  snap  ~2x per second: race context everyone can see, plus - only from the driving PC - the
        private car data (fuel, tank, incidents, repairs, pit service)
  lap   after every completed lap: lap time, driver, and (from the driving PC) fuel used
  olap  every car's laps (lap time, pit lane, stall, top speed), for the Race tab's leaderboard;
        snapshots also carry every car's position (board) and who drives which car (lineup)
The hub keeps one TeamCar per (subsession, session, car) and derives from the merged stream:
  laps, stints, pit stops (also across a driver swap: fuel in from the outgoing driver's PC,
  fuel out from the incoming driver's PC), per-driver stats, and the fuel plan.
"""
from __future__ import annotations

import math
import statistics

from board import Board

STALE_PRIV_S = 6.0        # private data older than this: the driving PC stopped sending
AGENT_OFFLINE_S = 10.0    # agent shown offline after this
LIVE_S = 10.0             # no snapshot from any agent for this long: the session is frozen
QUIET_END_S = 15 * 60     # frozen this long (and no race clock says it's still on): ended
FLAG_MARGIN_S = 10 * 60   # after the leader's flag by the race clock: our last lap and the cool-down
CHECKERED, COOL_DOWN = 5, 6                     # irsdk SessionState
PIT_FUEL_TICK = 0x10      # irsdk PitSvFlags.fuel_fill: fuel is ticked in iRacing's pit menu


def pit_menu(p, add, fills, slack=3.0):
    """The fuel set in iRacing's pit menu (by the crew chief or the driver; only the driving PC can
    read it) against the plan's next stop. ok; low: less than planned; high: more than `slack`
    litres over what the finish needs (the plan has its spare lap already), a longer stop (not
    when the plan fills the tank: what doesn't fit doesn't go in); off: fuel isn't ticked, the
    stop adds nothing; None: no stop planned (practice), just the reading."""
    menu = p.get("pit_sv_fuel") if p else None
    if menu is None:
        return None
    flags = p.get("pit_sv_flags")
    fuel_on = None if flags is None else bool(int(flags) & PIT_FUEL_TICK)   # None: agent from before
    if fuel_on is False:
        check = "off"
    elif add is None:
        check = None
    elif menu < add - 1:
        check = "low"
    elif not fills and menu > add + slack:
        check = "high"
    else:
        check = "ok"
    return {"l": round(menu, 1), "fuel_on": fuel_on, "check": check}


LAP_FIELDS = ("lap", "driver", "lap_time", "fuel_start", "fuel_end", "fuel_used", "pit", "caution",
              "partial", "incidents", "t")


def car_key(m):
    return f"{m.get('sub', 0)}_{m.get('session_num', 0)}_{m.get('car', 0)}"


def lap_no(progress):
    """Progress 23.97 (23 laps completed) -> driving lap 24."""
    return int(math.floor(progress)) + 1


class TeamCar:
    def __init__(self, key, settings=None, persist=None):
        self.key = key
        self.settings = {"reserve_laps": 0.3, "finish_margin_laps": 1.0, "pit_loss_s": 55.0, **(settings or {})}
        self.persist = persist or (lambda kind, rec: None)
        self.meta = {}
        self.race, self.race_t, self.race_wall = None, -1e9, 0.0
        self.priv, self.priv_t, self.priv_wall, self.priv_from = None, -1e9, 0.0, None
        self.priv_prog = None          # our lap progress at the last private reading
        self.laps = {}
        self.stops = []
        self.agents = {}
        self.updated = 0.0
        self._race_saved = None        # (laps, session state) of the race context last written
        self.board = Board()           # every car: the Race tab's leaderboard

    # ------------------------------------------------------------------ ingest
    def ingest(self, m, wall):
        self.updated = wall
        a = self.agents.setdefault(m.get("agent_id", m.get("from", "?")), {})
        a.update(name=m.get("from"), role=m.get("role"), last=wall, ver=m.get("ver"))   # ver: agent.CODE_VERSION
        if m.get("meta"):
            if not self.meta:
                self.persist("meta", m["meta"])
            self.meta.update(m["meta"])
        if m["type"] == "snap":
            self._snap(m, wall)
        elif m["type"] == "lap":
            self._lap(m)
        elif m["type"] == "pit":
            self._pit(m, wall)
        elif m["type"] == "olap":
            rec = self.board.add_lap(m)
            if rec:
                self.persist("olap", rec)
        self._save_race()

    def _save_race(self):
        """Write the race context once per lap and when the session state changes (green, flag,
        cool-down), so a restarted hub still knows the race clock, the flag and the last position."""
        if not self.race:
            return
        mark = (len(self.laps), self.race.get("state"))
        if mark != self._race_saved:
            self._race_saved = mark
            self.persist("race", {"race": self.race, "t": self.race_t, "wall": self.race_wall})
            if self.board.pos:
                self.persist("board", self.board.state())

    def _snap(self, m, wall):
        t = float(m.get("t", 0.0))
        r = m.get("race")
        # race context: everyone sees it; keep the newest (by session time) so two PCs don't flap
        if r and t >= self.race_t - 0.25:
            self.race, self.race_t, self.race_wall = r, t, wall
        if m.get("lineup") and self.board.set_lineup(m["lineup"]):
            self.persist("lineup", m["lineup"])
        if m.get("board"):
            self.board.set_pos(m["board"], t, wall)
        p = m.get("priv")
        if p and m.get("role") == "driver" and t >= self.priv_t - 0.25:
            self.priv, self.priv_t, self.priv_wall, self.priv_from = p, t, wall, m.get("from")
            self.priv_prog = (r or {}).get("our_prog")

    # ------------------------------------------------------------------ stops
    def _pit(self, m, wall):
        """Pit road in/out, reported by every agent. Reports of the same moment are merged:
        fuel going in comes from the outgoing driver's PC, fuel coming out from the incoming one."""
        t = float(m["t"])
        driving = m.get("role") == "driver"
        if m["phase"] == "in":
            st = next((x for x in self.stops if x.get("t_in") is not None and abs(x["t_in"] - t) < 20), None)
            if st is None:
                st = {"id": len(self.stops), "t_in": t, "progress": m.get("progress"),
                      "lap": lap_no(m["progress"]) if m.get("progress") is not None else None,
                      "driver_in": m.get("driver"), "fuel_in": None, "fuel_out": None,
                      "t_out": None, "driver_out": None, "stall": {}}
                self.stops.append(st)
            if driving and m.get("fuel") is not None:
                st["fuel_in"] = m["fuel"]
                st["driver_in"] = m.get("driver") or st["driver_in"]
            if driving and st.get("advice") is None:
                # what the dashboard said as the car came in, and what the pit menu was set to
                pl = self.plan(self.stats(), wall)
                st["advice"] = {k: pl.get(k) for k in ("box_lap", "add_at_box", "add_at_box_kind", "add_now")}
                st["pit_menu"] = pl.get("pit_menu")
        else:
            cands = [x for x in self.stops if (x.get("t_in") is None or x["t_in"] <= t + 1)
                     and (x.get("t_out") is None or abs(x["t_out"] - t) < 20)]
            st = cands[-1] if cands else None
            if st is None:                      # agent started while the car was already in the pits
                st = {"id": len(self.stops), "t_in": None, "progress": m.get("progress"),
                      "lap": lap_no(m["progress"]) if m.get("progress") is not None else None,
                      "driver_in": None, "fuel_in": None, "fuel_out": None, "t_out": None,
                      "driver_out": None, "stall": {}}
                self.stops.append(st)
            if st.get("t_out") is None or t < st["t_out"]:
                st["t_out"] = t
                st["progress_out"] = m.get("progress")
            st["driver_out"] = m.get("driver") or st["driver_out"]
            if driving and m.get("fuel") is not None:
                st["fuel_out"] = m["fuel"]
            if m.get("stall_s"):
                st["stall"][m.get("agent_id", "?")] = float(m["stall_s"])
        self._derive(st)
        self.persist("stop", self._stop_rec(st))

    @staticmethod
    def _derive(st):
        fin, fout = st.get("fuel_in"), st.get("fuel_out")
        st["fuel_added"] = round(max(0.0, fout - fin), 2) if fin is not None and fout is not None else None
        st["lane_s"] = round(st["t_out"] - st["t_in"], 1) if st.get("t_out") and st.get("t_in") else None
        st["stall_s"] = round(sum(st.get("stall", {}).values()), 1) or None
        st["swap"] = bool(st.get("driver_in") and st.get("driver_out") and st["driver_in"] != st["driver_out"])

    @staticmethod
    def _stop_rec(st):
        return {k: st.get(k) for k in ("id", "t_in", "t_out", "lap", "progress", "progress_out", "lane_s", "stall_s", "stall",
                                       "driver_in", "driver_out", "swap", "fuel_in", "fuel_out", "fuel_added",
                                       "advice", "pit_menu")}

    # ------------------------------------------------------------------ laps
    def _lap(self, m):
        n = int(m["lap"])
        rec = {k: m.get(k) for k in LAP_FIELDS}
        old = self.laps.get(n)
        if old:
            # one record per lap; keep whatever each PC knew (fuel only comes from the driver's PC)
            for k in LAP_FIELDS:
                if rec.get(k) is None:
                    rec[k] = old.get(k)
            if old.get("fuel_used") is not None and m.get("fuel_used") is None:
                for k in ("fuel_start", "fuel_end", "fuel_used", "partial"):
                    rec[k] = old.get(k)
            rec["pit"] = bool(old.get("pit")) or bool(m.get("pit"))
            rec["caution"] = bool(old.get("caution")) or bool(m.get("caution"))
        self.laps[n] = rec
        self.persist("lap", rec)

    def load(self, kind, rec):
        if kind == "meta":
            self.meta.update(rec)
        elif kind == "race":
            self.race, self.race_t, self.race_wall = rec["race"], float(rec["t"]), float(rec["wall"])
        elif kind == "lap":
            self.laps[int(rec["lap"])] = rec
        elif kind == "olap":
            self.board.load_lap(rec)
        elif kind == "lineup":
            self.board.set_lineup(rec)
        elif kind == "board":
            self.board.load_state(rec)
        elif kind == "stop":
            rec.setdefault("stall", {})
            sid = rec.get("id")
            for i, x in enumerate(self.stops):     # later records of the same stop win
                if x.get("id") == sid:
                    self.stops[i] = rec
                    break
            else:
                self.stops.append(rec)

    # ------------------------------------------------------------------ stats
    def lap_list(self):
        laps = [dict(self.laps[k]) for k in sorted(self.laps)]
        # green: a normal racing lap (no pit, caution, spin or traffic jam); its time is comparable
        cand = [l for l in laps if l["lap"] > 1 and not l.get("pit") and not l.get("caution")
                and (l.get("lap_time") or 0) > 0]
        green = set()
        if cand:
            times = sorted(l["lap_time"] for l in cand)
            ref = times[len(times) // 4]                       # a representative quick lap
            green = {l["lap"] for l in cand if l["lap_time"] <= ref * 1.07}
        # valid: a green lap with a full fuel reading from the driving PC -> counts for fuel per lap
        cand = [l for l in laps if l["lap"] in green and not l.get("partial") and (l.get("fuel_used") or 0) > 0]
        good = set()
        if cand:
            med = statistics.median(l["fuel_used"] for l in cand)
            good = {l["lap"] for l in cand if 0.7 * med <= l["fuel_used"] <= 1.3 * med}
        stop_times = sorted(s["t_in"] if s.get("t_in") is not None else s["t_out"] for s in self.stops
                            if s.get("t_in") is not None or s.get("t_out") is not None)
        for l in laps:
            l["green"] = l["lap"] in green
            l["valid"] = l["lap"] in good
            l["stint"] = sum(1 for st in stop_times if l.get("t") is not None and st < l["t"])
        return laps

    @staticmethod
    def _avg(vals):
        return statistics.mean(vals) if vals else None

    @staticmethod
    def _best(laps):
        return min((l["lap_time"] for l in laps if (l.get("lap_time") or 0) > 0
                    and not l.get("pit") and not l.get("caution")), default=None)

    def pit_loss(self, lap_t):
        """Seconds a stop costs compared with driving past: measured from our own stops
        (pit lane time minus the time that stretch takes at race pace), else the setting."""
        vals = []
        for x in self.stops:
            pin, pout = x.get("progress"), x.get("progress_out")
            if x.get("lane_s") and pin is not None and pout is not None and lap_t:
                vals.append(x["lane_s"] - (pout - pin) * lap_t)
        vals = [v for v in vals if 5 < v < 300]
        return statistics.median(vals) if vals else self.settings["pit_loss_s"]

    def stats(self):
        laps = self.lap_list()
        valid = [l for l in laps if l["valid"]]
        recent = valid[-5:]
        recent_t = [l["lap_time"] for l in laps if l["green"]][-5:]
        out = {"fpl_recent": self._avg([l["fuel_used"] for l in recent]),
               "lap_recent": statistics.median(recent_t) if recent_t else None,
               "fpl_race": self._avg([l["fuel_used"] for l in valid])}
        # stints
        stints = []
        for idx in sorted({l["stint"] for l in laps}):
            sl = [l for l in laps if l["stint"] == idx]
            sv = [l for l in sl if l["valid"]]
            sg = [l for l in sl if l["green"]]
            drivers = [l["driver"] for l in sl if l.get("driver")]
            driver = max(set(drivers), key=drivers.count) if drivers else None
            stints.append({"stint": idx + 1, "driver": driver, "first_lap": sl[0]["lap"], "last_lap": sl[-1]["lap"],
                           "laps": len(sl), "valid_laps": len(sv),
                           "lap_avg": self._avg([l["lap_time"] for l in sg]),
                           "lap_best": self._best(sl),
                           "fpl": self._avg([l["fuel_used"] for l in sv]),
                           "incidents": sum(l.get("incidents") or 0 for l in sl)})
        # drivers
        drivers = {}
        for l in laps:
            d = l.get("driver") or "?"
            drivers.setdefault(d, []).append(l)
        dstats = []
        for d, dl in drivers.items():
            dv = [l for l in dl if l["valid"]]
            dg = [l for l in dl if l["green"]]
            dstats.append({"driver": d, "laps": len(dl), "valid_laps": len(dv),
                           "lap_avg": self._avg([l["lap_time"] for l in dg]),
                           "lap_best": self._best(dl),
                           "fpl": self._avg([l["fuel_used"] for l in dv]),
                           "incidents": sum(l.get("incidents") or 0 for l in dl)})
        out.update(stints=stints, drivers=dstats, laps=laps)
        return out

    # ------------------------------------------------------------------ plan
    def plan(self, st, now_wall):
        s, r, p = self.settings, self.race or {}, self.priv
        fpl = st["fpl_recent"] or s.get("fpl_fallback")
        out = {"fpl": fpl, "fpl_source": "last 5 green laps" if st["fpl_recent"] else
               ("config" if fpl else None), "lap_time": st["lap_recent"], "finish": r.get("finish")}
        fresh = p is not None and now_wall - self.priv_wall < STALE_PRIV_S
        prog = r.get("our_prog")
        fuel = p.get("fuel") if p else None
        usable = p.get("usable") if p else None
        if not fresh:
            # the driving PC went quiet: carry on from its last reading, as long as the car hasn't
            # been in the pits since (then we can't know what went in)
            pitted = any(x.get("t_out") is None or x["t_out"] > self.priv_t for x in self.stops)
            if (fuel is not None and fpl and prog is not None and self.priv_prog is not None
                    and not pitted and prog >= self.priv_prog):
                fuel = max(0.0, fuel - (prog - self.priv_prog) * fpl)
                out.update(estimated=True, est_laps=round(prog - self.priv_prog, 1))
            else:
                out["status"] = "no_fuel_data"
                return out
        out.update(fuel=round(fuel, 2) if fuel is not None else None, usable=usable,
                   margin_setting=s["finish_margin_laps"])
        if fresh:                       # the reading on its own; compared with the next stop below
            out["pit_menu"] = pit_menu(p, None, False)
        if not fpl or prog is None or fuel is None:
            out["status"] = "need_laps"
            return out
        reserve, margin = s["reserve_laps"], s["finish_margin_laps"]
        laps_left = fuel / fpl
        box = math.floor(prog + laps_left - reserve)             # box at the end of this lap
        out.update(laps_left=round(laps_left, 2), box_lap=box, box_in_laps=round(box - prog, 2))
        if st["lap_recent"]:
            out["box_in_s"] = round((box - prog) * st["lap_recent"], 0)
        finish_raw = r.get("finish")
        if finish_raw is None:                                   # practice / no race end known
            out["status"] = "box" if box - prog < 1 else "fuel"
            return out
        # In a timed race the flag falls at (about) the same moment whatever we do, so every stop
        # we still make costs us laps: take the pit loss off the finish lap the agent estimated.
        lap_t = st["lap_recent"] or r.get("avg_lap")
        loss = self.pit_loss(lap_t)
        fin_s = r.get("finish_in_s")

        def stops_for(fin):
            tf = max(0.0, (fin - prog) * fpl)
            if fuel - reserve * fpl >= tf:
                return 0
            return max(1, math.ceil((tf + reserve * fpl - fuel) / usable)) if usable else 1

        def finish_for(n):
            if not n or r.get("finish_kind") != "time" or not fin_s or not lap_t:
                return finish_raw
            lost = math.ceil(prog + fin_s / lap_t) - math.ceil(prog + (fin_s - n * loss) / lap_t)
            return max(math.ceil(prog), finish_raw - max(0, lost))

        stops = stops_for(finish_raw)
        finish = finish_for(stops)
        fewer = stops_for(finish)
        if fewer < stops and stops_for(finish_for(fewer)) == fewer:
            stops, finish = fewer, finish_for(fewer)
        out.update(finish=finish, finish_raw=finish_raw, pit_loss_s=round(loss, 1))
        to_finish = max(0.0, (finish - prog) * fpl)
        out["fuel_to_finish"] = round(to_finish, 1)
        if stops == 0:
            out.update(status="to_finish", margin_laps=round((fuel - to_finish) / fpl, 2), stops_needed=0)
            return out
        out["stops_needed"] = stops
        earliest = None
        if usable:
            earliest = max(math.ceil(prog), math.ceil(finish - stops * usable / fpl + reserve))
            earliest = min(earliest, box)
        out.update(window=[earliest, box])
        arrive = fuel - (box - prog) * fpl                       # fuel left when boxing at the latest
        cap = (usable - arrive) if usable else None
        if stops == 1:
            add = (finish - box + margin) * fpl - arrive
            out["add_at_box"] = round(min(cap, add) if cap is not None else add, 1)
            out["add_at_box_kind"] = "to finish"
        else:
            out["add_at_box"] = round(cap, 1) if cap is not None else None
            out["add_at_box_kind"] = "fill up"
        if fresh and out["add_at_box"] is not None:
            fills = cap is not None and out["add_at_box"] >= round(cap, 1)
            out["pit_menu"] = pit_menu(p, out["add_at_box"], fills, max(3.0, fpl))   # a lap more is fine
        # what if we stop right now (caution, damage, driver swap)
        now_need = to_finish + margin * fpl - fuel
        if usable:
            add_now = min(usable - fuel, now_need)
            after = max(0, math.ceil((to_finish + reserve * fpl - (fuel + add_now)) / usable)) if add_now < now_need else 0
            out.update(add_now=round(max(0.0, add_now), 1), stops_after_now=after)
        out["status"] = "box" if box - prog < 1 else "stop"
        return out

    # ------------------------------------------------------------------ freshness
    def freshness(self, now_wall):
        """How far the dashboard can trust what the hub has for this car:
          live    a snapshot from some agent in the last LIVE_S seconds
          frozen  none since, but the session may still be running (agents, hub or network down):
                  the dashboard keeps the last values, marked with their age
          ended   the flag fell (and the agents stopped sending, or it's the cool-down), the race
                  clock has run out since the last snapshot, or nothing for QUIET_END_S
        `since` is the hub's wall time of the newest data, `age` the seconds since then."""
        r = self.race or {}
        last = self.race_wall if self.race else self.updated
        age = max(0.0, now_wall - last)
        state = r.get("state") or 0
        fin = r.get("finish_in_s")
        is_race = str(self.meta.get("session_type") or "").lower().startswith("race")
        if state >= COOL_DOWN:
            fresh, by = "ended", "flag"
        elif self.race and age <= LIVE_S:
            fresh, by = "live", None
        elif state >= CHECKERED:
            fresh, by = "ended", "flag"
        elif is_race and fin is not None:
            fresh, by = ("ended", "clock") if age > fin + FLAG_MARGIN_S else ("frozen", None)
        else:
            fresh, by = ("ended", "quiet") if age > QUIET_END_S else ("frozen", None)
        return {"state": fresh, "ended_by": by, "age": round(age, 1), "since": round(last, 1),
                "fuel_fresh": self.priv is not None and now_wall - self.priv_wall < STALE_PRIV_S}

    # ------------------------------------------------------------------ view
    def view(self, now_wall):
        st = self.stats()
        plan = self.plan(st, now_wall)
        agents = [{"name": a.get("name"), "role": a.get("role"), "ver": a.get("ver"),
                   "online": now_wall - a.get("last", 0) < AGENT_OFFLINE_S,
                   "age": round(now_wall - a.get("last", 0), 1)} for a in self.agents.values()]
        cur = self.meta.get("current_driver")
        stint_start = None
        if self.stops and self.stops[-1].get("t_out") is not None:
            stint_start = self.stops[-1]["t_out"]
        stint = {"driver": cur, "since_t": stint_start,
                 "time_s": round(self.race_t - stint_start, 0) if stint_start and self.race_t > -1e8 else None}
        return {"key": self.key, "meta": self.meta, "race": self.race,
                "race_age": round(now_wall - self.race_wall, 1) if self.race else None,
                "priv": self.priv, "priv_age": round(now_wall - self.priv_wall, 1) if self.priv else None,
                "priv_from": self.priv_from, "plan": plan, "stint_now": stint,
                "stats": {k: v for k, v in st.items() if k != "laps"}, "laps": st["laps"],
                "stops": [self._stop_rec(x) for x in self.stops],
                "in_pits": any(x.get("t_out") is None for x in self.stops), "agents": agents,
                "fresh": self.freshness(now_wall), "updated": self.updated}


def driver_stats(cars, kind="race"):
    """The Drivers tab, over every team session on the hub (`kind` "race": race sessions only, or
    "all"): per driver the totals (with `fastest_in`: sessions in which they set the team's
    fastest lap); per race each driver's laps, fastest and average lap; per track
    (and car) everyone's best and average side by side. Averages use green laps (lap_list)."""
    races, totals, tracks = [], {}, {}
    for c in cars:
        stype = str(c.meta.get("session_type") or "")
        if kind == "race" and not stype.lower().startswith("race"):
            continue
        laps = c.lap_list()
        if not laps:
            continue
        track, model = c.meta.get("track") or "?", c.meta.get("car_name") or "?"
        by = {}
        for l in laps:
            by.setdefault(l.get("driver") or "?", []).append(l)
        stint_drivers = [s["driver"] for s in c.stats()["stints"]]
        rows = []
        for d, dl in by.items():
            green = [l["lap_time"] for l in dl if l["green"]]
            best = TeamCar._best(dl)
            rows.append({"driver": d, "laps": len(dl), "best": best,
                         "avg": round(statistics.mean(green), 3) if green else None, "green_laps": len(green)})
            t = totals.setdefault(d, {"driver": d, "races": 0, "laps": 0, "time_s": 0.0, "stints": 0, "incidents": 0,
                                      "fastest_in": 0})
            t["races"] += 1
            t["laps"] += len(dl)
            t["time_s"] += sum(l["lap_time"] for l in dl if (l.get("lap_time") or 0) > 0)
            t["stints"] += stint_drivers.count(d)
            t["incidents"] += sum(l.get("incidents") or 0 for l in dl)
            tr = tracks.setdefault((track, model), {}).setdefault(d, {"driver": d, "best": None, "laps": 0, "times": []})
            tr["laps"] += len(dl)
            tr["times"] += green
            if best and (tr["best"] is None or best < tr["best"]):
                tr["best"] = best
        rows.sort(key=lambda r: -r["laps"])
        fastest = min((r["best"] for r in rows if r["best"]), default=None)
        for r in rows:
            if fastest is not None and r["best"] == fastest:          # the team's fastest lap of the session
                totals[r["driver"]]["fastest_in"] += 1
        races.append({"key": c.key, "track": track, "car": model, "session_type": stype,
                      "when": c.race_wall or c.updated, "laps": len(laps), "drivers": rows, "fastest": fastest})
    for t in totals.values():
        t["time_s"] = round(t["time_s"], 1)
        t["inc_per_100"] = round(100.0 * t["incidents"] / t["laps"], 1) if t["laps"] else None
    out_tracks = []
    for (track, model), ds in tracks.items():
        rows = []
        for d in ds.values():
            rows.append({"driver": d["driver"], "laps": d["laps"], "best": d["best"],
                         "avg": round(statistics.mean(d["times"]), 3) if d["times"] else None,
                         "times": [round(x, 3) for x in d["times"]]})
        fb = min((r["best"] for r in rows if r["best"]), default=None)
        fa = min((r["avg"] for r in rows if r["avg"]), default=None)
        for r in rows:
            r["gap_best"] = round(r["best"] - fb, 3) if r["best"] and fb else None
            r["gap_avg"] = round(r["avg"] - fa, 3) if r["avg"] and fa else None
        rows.sort(key=lambda r: (r["best"] is None, r["best"] or 0))
        out_tracks.append({"track": track, "car": model, "drivers": rows, "fastest": fb,
                           "laps": sum(r["laps"] for r in rows)})
    out_tracks.sort(key=lambda x: -x["laps"])
    races.sort(key=lambda r: -(r["when"] or 0))
    return {"kind": kind, "drivers": sorted(totals.values(), key=lambda t: -t["laps"]),
            "races": races, "tracks": out_tracks}
