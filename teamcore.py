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

from board import Board, lap_extras, rejoin

STALE_PRIV_S = 6.0        # private data older than this: the driving PC stopped sending
AGENT_OFFLINE_S = 10.0    # agent shown offline after this
LIVE_S = 10.0             # no snapshot from any agent for this long: the session is frozen
QUIET_END_S = 15 * 60     # frozen this long (and no race clock says it's still on): ended
FLAG_MARGIN_S = 10 * 60   # after the leader's flag by the race clock: our last lap and the cool-down
CHECKERED, COOL_DOWN = 5, 6                     # irsdk SessionState
PIT_FUEL_TICK = 0x10      # irsdk PitSvFlags.fuel_fill: fuel is ticked in iRacing's pit menu
# A driver swap blinks the car out of both PCs' world in its stall (Monza 2026-12-19): the outgoing
# PC ends the visit with no progress (out of its world), the incoming one starts it again 0.8 s later,
# 20-28 s after the first "in". An "in" this close to a stop's place is the same visit, ...
SAME_VISIT_LAPS = 0.15
GONE_REJOIN_S = 120.0     # ... this long after the car left a PC's world in the pits (a swap)
OUT_REJOIN_S = 3.0        # ... or this long after it left pit road (the flag flickering)
GREEN_WINDOW = 8          # a lap is green against the quick laps among the last this many
SAME_PACE = 1.07          # a lap that doesn't say wet or dry counts as dry this close to a quick dry one
WET_LAPS = 5              # our fuel per lap on wets: the mean of the last this many valid wet laps
FILL_LPS = 2.5            # our fill rate until one is measured (pitcore's fallback; Monza 2026-12-19: 92.7 L in 37 s)
STATE_RACING = 4
INC_NEAR = 4              # this close to a penalty or the limit (incident points: one contact) is "near"
CAME_OUT_S = 5.0          # where we came out of a stop: the board this long after the pit exit ...
CAME_OUT_MAX_S = 60.0     # ... and no later (a hub that missed it doesn't guess)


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
              "partial", "incidents", "t", "compound", "wet", "sec", "vmax", "smin", "smax")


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
        self.next_id = 0               # stop ids: never reused (merged visits leave gaps)
        self.agents = {}
        self.updated = 0.0
        self._race_saved = None        # (laps, session state) of the race context last written
        self.board = Board()           # every car: the Race tab's leaderboard
        self.fill = []                 # our fill rate (L/s): the fuel rising between readings in the stall
        self._fill_prev = None
        self.inc_team = None           # the team's incidents: the highest any reading said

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
        if m.get("board") and self.board.set_pos(m["board"], t, wall, m.get("agent_id") or m.get("from")):
            self._came_out(t)
        p = m.get("priv")
        if p and m.get("role") == "driver" and t >= self.priv_t - 0.25:
            self.priv, self.priv_t, self.priv_wall, self.priv_from = p, t, wall, m.get("from")
            self.priv_prog = (r or {}).get("our_prog")
            self._fill_sample(p, t, m.get("agent_id") or m.get("from"))
        self._count_incidents((p or {}).get("incidents_team") if m.get("role") == "driver" else None,
                              (r or {}).get("team_inc"))

    def _fill_sample(self, p, t, agent):
        """Our car's fill rate: the fuel rising between two readings of the same PC in the pit stall."""
        prev = self._fill_prev
        self._fill_prev = (agent, t, p.get("fuel"), bool(p.get("in_stall")))
        if not prev or prev[0] != agent or not prev[3] or not p.get("in_stall"):
            return
        dt, f0, f1 = t - prev[1], prev[2], p.get("fuel")
        if f0 is None or f1 is None or not 0.2 <= dt <= 3.0 or f1 - f0 < 0.05:
            return
        rate = (f1 - f0) / dt
        if 0.3 <= rate <= 20.0:
            self.fill.append(rate)
            del self.fill[:-200]

    def _count_incidents(self, *vals):
        """The team's incident count: the driving PC's (PlayerCarTeamIncidentCount, at once) or the
        session info's (TeamIncidentCount, any PC, a moment later). It only goes up in a session."""
        for v in vals:
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 10_000:
                self.inc_team = int(v) if self.inc_team is None else max(self.inc_team, int(v))

    # ------------------------------------------------------------------ stops
    def _pit(self, m, wall):
        """Pit road in/out, reported by every agent. Reports of the same moment are merged:
        fuel going in comes from the outgoing driver's PC (the first reading), fuel coming out
        from the incoming one (the last). A driver swap makes the car leave both PCs' world for a
        moment in its stall: the "out" that has no progress (out of a PC's world) is only the end
        of the visit until an "in" at the same place carries it on (_same_visit)."""
        t = float(m["t"])
        prog = m.get("progress")
        driving = m.get("role") == "driver"
        if m["phase"] == "in":
            st = next((x for x in self.stops if x.get("t_in") is not None and abs(x["t_in"] - t) < 20), None)
            if st is None:
                st = self._same_visit(t, prog)
            if st is None:
                st = {"id": self._new_id(), "t_in": t, "progress": prog,
                      "lap": lap_no(prog) if prog is not None else None,
                      "driver_in": m.get("driver"), "fuel_in": None, "fuel_out": None,
                      "t_out": None, "driver_out": None, "stall": {}}
                self.stops.append(st)
            elif t < st["t_in"]:                 # another PC saw it come in first: the earliest wins
                st["t_in"] = t
                if prog is not None:
                    st["progress"], st["lap"] = prog, lap_no(prog)
            elif t > st["t_in"] + 1:
                if st.get("t_out") is not None and t > st["t_out"]:
                    st["t_out"] = st["progress_out"] = None      # back after the blink: the visit goes on
                st["t_back"] = max(st.get("t_back") or t, t)
            if driving and m.get("fuel") is not None and (st.get("fuel_in_t") is None or t < st["fuel_in_t"]):
                st["fuel_in"], st["fuel_in_t"] = m["fuel"], t
                st["driver_in"] = m.get("driver") or st["driver_in"]
            if driving and st.get("advice") is None:
                # what the dashboard said as the car came in, and what the pit menu was set to
                pl = self.plan(self.stats(), wall)
                st["advice"] = {k: pl.get(k) for k in ("box_lap", "add_at_box", "add_at_box_kind", "add_now",
                                                       "finish", "fpl", "lap_time")}
                st["pit_menu"] = pl.get("pit_menu")
                rj = self.rejoin(pl, wall, coming_in=True)        # where we'd come out, to check afterwards
                if rj:
                    n = rj["now"]
                    st["rejoin"] = {"pos": n["pos"], "cpos": n["cpos"], "loss_s": n["loss_s"], "add_l": n.get("add_l"),
                                    "loss_stops": (rj.get("loss_from") or {}).get("stops"),   # 0: the setting
                                    **{k: self._near(n[k]) for k in ("ahead", "behind")}}
        else:
            weak = prog is None                 # out of this PC's world (a swap, the garage), not off pit road
            cands = [x for x in self.stops if (x.get("t_in") is None or x["t_in"] <= t + 1)
                     and (x.get("t_out") is None or t <= x["t_out"] + 20)]
            st = cands[-1] if cands else None
            if st is None:
                if weak:
                    return
                st = {"id": self._new_id(), "t_in": None, "progress": prog,   # agent started mid-stop
                      "lap": lap_no(prog) if prog is not None else None,
                      "driver_in": None, "fuel_in": None, "fuel_out": None, "t_out": None,
                      "driver_out": None, "stall": {}}
                self.stops.append(st)
            stale = weak and st.get("t_back") is not None and t < st["t_back"]     # a blink it came back from
            cur = st.get("t_out")
            cur_weak = cur is not None and st.get("progress_out") is None
            if not stale and (cur is None or (cur_weak and not weak) or (weak == cur_weak and t < cur)):
                st["t_out"], st["progress_out"] = t, prog
            if m.get("driver") and (not weak or not st.get("driver_out")):
                st["driver_out"] = m["driver"]
            if driving and m.get("fuel") is not None and (st.get("fuel_out_t") is None or t >= st["fuel_out_t"]):
                st["fuel_out"], st["fuel_out_t"] = m["fuel"], t
            if m.get("stall_s"):
                st["stall"][m.get("agent_id", "?")] = float(m["stall_s"])
            if len(self.fill) >= 3:             # kept with the stop: a restarted hub still knows it
                st["fill_lps"] = round(statistics.median(self.fill), 3)
        if m.get("penalty"):
            st["penalty"] = True                # a black flag served (agent: SessionFlags on the driving PC)
        self._derive(st)
        self.persist("stop", self._stop_rec(st))

    def _new_id(self):
        self.next_id += 1
        return self.next_id - 1

    def _same_visit(self, t, prog):
        """The stop an "in" at session time t carries on: the newest, if it is still open or just
        ended (a blink out of the world at a swap), at the same place."""
        if not self.stops:
            return None
        st = self.stops[-1]
        if st.get("t_in") is None or t < st["t_in"] - 1:
            return None
        if prog is not None and st.get("progress") is not None and abs(prog - st["progress"]) > SAME_VISIT_LAPS:
            return None
        if st.get("t_out") is None:
            return st
        gone = st.get("progress_out") is None
        return st if t - st["t_out"] <= (GONE_REJOIN_S if gone else OUT_REJOIN_S) else None

    @staticmethod
    def _near(x):
        """A car around us, as a stop keeps it: index, number and gap (s)."""
        return {"idx": x["idx"], "num": x.get("num"), "gap_s": x["gap_s"]} if x else None

    def _came_out(self, t):
        """Where we came out of our last stop, to check the prediction (`rejoin`) against: the board
        CAME_OUT_S after the pit exit, in a race that's running, the car back on the track. Position
        overall and in class, the class cars just ahead and behind with the gaps (board.rejoin with no
        loss: where we are). Once per stop, kept with it."""
        r = self.race or {}
        if (r.get("state") != STATE_RACING or r.get("on_pit_road")
                or not str(self.meta.get("session_type") or "").lower().startswith("race")):
            return
        st = next((x for x in reversed(self.stops) if x.get("t_out") is not None
                   and x.get("progress_out") is not None and x.get("came_out") is None
                   and CAME_OUT_S <= t - x["t_out"] <= CAME_OUT_MAX_S), None)
        if st is None or any(x.get("t_out") is None for x in self.stops):
            return
        try:
            us = int(str(self.key).split("_")[2])
        except (IndexError, ValueError):
            return
        rows = self.board.rows(self.meta.get("session_type"), us)
        me = next((x for x in rows if x["us"]), None)
        lap_t = self.stats()["lap_recent"] or (me or {}).get("lap_s")
        at = rejoin(rows, 0.0, lap_t) if me and lap_t else None
        if at is None:
            return
        st["came_out"] = {"pos": at["pos"], "cpos": at["cpos"], "t": round(t, 1),
                          **{k: self._near(at[k]) for k in ("ahead", "behind")}}
        self.persist("stop", self._stop_rec(st))

    def loaded(self):
        """After loading a saved session: the visits a swap split in two (saved by a hub from
        before this fix, as at Monza on 2026-12-19) become one stop again."""
        merged = []
        for st in sorted(self.stops, key=lambda x: (x.get("t_in") is None, x.get("t_in") or 0)):
            a = merged[-1] if merged else None
            if (a is not None and a.get("t_in") is not None and st.get("t_in") is not None
                    and a.get("t_out") is not None and st["t_in"] >= a["t_out"] - 1
                    and a.get("progress") is not None and st.get("progress") is not None
                    and abs(st["progress"] - a["progress"]) <= SAME_VISIT_LAPS
                    and st["t_in"] - a["t_out"] <= (GONE_REJOIN_S if a.get("progress_out") is None else OUT_REJOIN_S)):
                for agent, v in (st.get("stall") or {}).items():
                    a.setdefault("stall", {})[agent] = a["stall"].get(agent, 0.0) + float(v)
                a["t_out"], a["progress_out"] = st.get("t_out"), st.get("progress_out")
                a["driver_out"] = st.get("driver_out") or a.get("driver_out")
                if st.get("fuel_out") is not None:
                    a["fuel_out"] = st["fuel_out"]
                if a.get("fuel_in") is None:
                    a["fuel_in"] = st.get("fuel_in")
                for k in ("advice", "pit_menu", "rejoin", "came_out"):
                    if a.get(k) is None:
                        a[k] = st.get(k)
                a["penalty"] = bool(a.get("penalty") or st.get("penalty"))
                self._derive(a)
                continue
            merged.append(st)
        if len(merged) != len(self.stops):
            self.stops = merged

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
                                       "advice", "pit_menu", "rejoin", "came_out", "penalty", "fuel_in_t", "fuel_out_t",
                                       "t_back", "fill_lps")}

    # ------------------------------------------------------------------ laps
    def _lap(self, m):
        n = int(m["lap"])
        rec = {k: m.get(k) for k in LAP_FIELDS}
        rec.update(lap_extras(m))              # sectors and speeds: checked, as the board's
        v = rec.get("vmax")
        rec["vmax"] = round(float(v), 1) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 600 else None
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
            self._count_incidents((self.race or {}).get("team_inc"))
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
            if isinstance(sid, int):
                self.next_id = max(self.next_id, sid + 1)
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
        # against a representative quick lap among the last GREEN_WINDOW: when rain comes (or the
        # track dries), the new pace counts after a few laps. Against the whole race's, a dry first
        # hour would have kept every wet lap out, and fuel/lap and lap time at their dry values.
        green = set()
        for i, l in enumerate(cand):
            times = sorted(x["lap_time"] for x in cand[max(0, i - GREEN_WINDOW + 1):i + 1])
            if l["lap_time"] <= times[len(times) // 4] * 1.07:
                green.add(l["lap"])
        # valid: a green lap with a full fuel reading from the driving PC -> counts for fuel per lap
        cand = [l for l in laps if l["lap"] in green and not l.get("partial") and (l.get("fuel_used") or 0) > 0]
        good = set()
        if cand:
            med = statistics.median(l["fuel_used"] for l in cand)
            good = {l["lap"] for l in cand if 0.7 * med <= l["fuel_used"] <= 1.3 * med}
        stop_times = [s["t_in"] if s.get("t_in") is not None else s["t_out"] for s in self.stint_stops()]
        for l in laps:
            l["green"] = l["lap"] in green
            l["valid"] = l["lap"] in good
            l["stint"] = sum(1 for st in stop_times if l.get("t") is not None and st < l["t"])
        return laps

    def stint_stops(self):
        """The stops that end a stint, in time order: every stop but a penalty served without a
        driver swap (the stint goes on after it)."""
        out = [x for x in self.stops if (x.get("t_in") is not None or x.get("t_out") is not None)
               and not (x.get("penalty") and not x.get("swap"))]
        return sorted(out, key=lambda x: x["t_in"] if x.get("t_in") is not None else x["t_out"])

    def wet_fpl(self):
        """Our fuel per lap on wet tyres in a session declared wet: the mean of the last WET_LAPS
        valid laps, if the newest valid lap is such a lap (else None: dry, or too few yet)."""
        run = []
        for l in reversed([x for x in self.lap_list() if x["valid"]]):
            if not wet_lap(l):
                break
            run.append(l["fuel_used"])
            if len(run) == WET_LAPS:
                break
        return statistics.mean(run) if len(run) >= 3 else None

    def dry_fpl(self):
        """Our fuel per lap in the dry this session: the mean of the last WET_LAPS valid laps not
        declared wet (laps from agents that don't send it don't count), at least 3; else None."""
        run = [l["fuel_used"] for l in self.lap_list() if l["valid"] and l.get("wet") is False][-WET_LAPS:]
        return statistics.mean(run) if len(run) >= 3 else None

    @staticmethod
    def _avg(vals):
        return statistics.mean(vals) if vals else None

    @staticmethod
    def _best(laps):
        return min((l["lap_time"] for l in laps if (l.get("lap_time") or 0) > 0
                    and not l.get("pit") and not l.get("caution")), default=None)

    def _losses(self, lap_t):
        """What each of our stops cost against driving past (pit lane time minus the time that
        stretch takes at race pace), with the fuel it added: [(s, litres or None)]."""
        out = []
        for x in self.stops:
            if x.get("penalty"):
                continue                         # a hold, not what a stop costs
            pin, pout = x.get("progress"), x.get("progress_out")
            if x.get("lane_s") and pin is not None and pout is not None and lap_t:
                v = x["lane_s"] - (pout - pin) * lap_t
                if 5 < v < 300:
                    out.append((v, x.get("fuel_added")))
        return out

    def pit_loss(self, lap_t):
        """Seconds a stop costs compared with driving past: measured from our own stops, else the setting."""
        vals = [v for v, _ in self._losses(lap_t)]
        return statistics.median(vals) if vals else self.settings["pit_loss_s"]

    def fill_rate(self):
        """Our fill rate (L/s) and where it comes from: measured in the stall (this hub's readings, else
        what the stops kept), else FILL_LPS."""
        if len(self.fill) >= 3:
            return statistics.median(self.fill), "measured"
        kept = [x["fill_lps"] for x in self.stops if x.get("fill_lps")]
        if kept:
            return statistics.median(kept), "measured"
        return FILL_LPS, "default"

    def stop_loss(self, add, lap_t):
        """What a stop that adds `add` litres costs against driving past: each of our stops' loss,
        moved by the fuel it added against `add` at our fill rate (fuel takes the time in the stall,
        the rest (lane, swap, tyres) stays), the median; none of ours yet: the setting. With where
        it comes from (`stops`: how many of ours, `fill_lps`)."""
        rate, rate_from = self.fill_rate()
        vals = []
        for v, added in self._losses(lap_t):
            if add is not None and added is not None:
                v += (add - added) / rate
            vals.append(v)
        how = {"stops": len(vals), "fill_lps": round(rate, 2), "fill_from": rate_from}
        if vals:
            return max(5.0, statistics.median(vals)), how
        return float(self.settings["pit_loss_s"]), how

    def rejoin(self, plan, now_wall, coming_in=False):
        """Where we'd come out of a stop (board.rejoin): stopping now (at the next pit entry, with
        what the plan says to add now) and at the plan's box lap (with its fuel), the field moved
        on at its pace until then. Only in a race that's running and live, not while we're in the
        pits (`coming_in`: as the car comes in, kept with the stop). `plan`: None works it out."""
        r = self.race or {}
        if (not str(self.meta.get("session_type") or "").lower().startswith("race")
                or r.get("state") != STATE_RACING or self.board.pos is None
                or (not coming_in and (r.get("on_pit_road") or any(x.get("t_out") is None for x in self.stops)))
                or self.freshness(now_wall)["state"] != "live"):
            return None
        try:
            us = int(str(self.key).split("_")[2])
        except (IndexError, ValueError):
            return None
        if plan is None:
            plan = self.plan(self.stats(), now_wall)
        rows = self.board.rows(self.meta.get("session_type"), us)
        me = next((x for x in rows if x["us"]), None)
        lap_t = (plan or {}).get("lap_time") or (me or {}).get("lap_s")
        if not me or me.get("prog") is None or not lap_t:
            return None
        add_now = (plan or {}).get("add_now")
        loss, how = self.stop_loss(add_now, lap_t)
        now = rejoin(rows, loss, lap_t)
        if now is None:
            return None
        now["add_l"] = add_now
        out = {"lap_s": round(lap_t, 3), "loss_from": how, "now": now, "box": None,
               "classes": len({x.get("cls") for x in rows}), "cars": len(rows)}
        box, add = (plan or {}).get("box_lap"), (plan or {}).get("add_at_box")
        if box is not None and add is not None and box - me["prog"] >= 1.0:
            loss_b, _ = self.stop_loss(add, lap_t)
            b = rejoin(rows, loss_b, lap_t, ahead_s=(box - me["prog"]) * lap_t)
            if b:
                b.update(lap=box, add_l=add, kind=plan.get("add_at_box_kind"))
                out["box"] = b
        return out

    def review(self, st=None):
        """How the advice held up: for each stop what the dashboard said as the car came in (`advice`:
        the box lap and the fuel; `rejoin`: what the stop would cost and where we'd come out) against
        what happened (the lap it came in, the fuel in the tank then and added, the stop's cost, where
        it came out: `came_out`), and at the flag the fuel left against the plan's spare lap. A penalty
        is listed but not scored. `st`: stats(), if the caller has them. None without stops."""
        if not self.stops:
            return None
        st = st or self.stats()
        laps = st["laps"]
        rows = []
        for x in sorted(self.stops, key=lambda x: x["t_in"] if x.get("t_in") is not None else (x.get("t_out") or 0)):
            adv, pred, out = x.get("advice") or {}, x.get("rejoin"), x.get("came_out")
            lap, fuel_in = x.get("lap"), x.get("fuel_in")
            fpl = adv.get("fpl") or st["fpl_race"]
            lap_t = self._lap_t_before(laps, lap)
            loss = None
            if (not x.get("penalty") and x.get("lane_s") and x.get("progress") is not None
                    and x.get("progress_out") is not None and lap_t):
                v = x["lane_s"] - (x["progress_out"] - x["progress"]) * lap_t
                loss = round(v, 1) if 5 < v < 300 else None
            box = adv.get("box_lap")
            row = {"id": x.get("id"), "lap": lap, "penalty": bool(x.get("penalty")), "swap": bool(x.get("swap")),
                   "driver_in": x.get("driver_in"), "driver_out": x.get("driver_out"),
                   "fuel_in": fuel_in, "fuel_in_laps": round(fuel_in / fpl, 1) if fuel_in is not None and fpl else None,
                   "box_lap": box, "laps_early": box - lap if box is not None and lap is not None else None,
                   "advised_l": adv.get("add_at_box"), "advised_kind": adv.get("add_at_box_kind"),
                   "menu_l": (x.get("pit_menu") or {}).get("l"), "added_l": x.get("fuel_added"),
                   "loss": loss, "loss_pred": (pred or {}).get("loss_s"), "loss_stops": (pred or {}).get("loss_stops"),
                   "pred": pred, "out": out, "cpos_ok": None, "ahead_ok": None, "gap_err": None}
            if pred and out and not row["penalty"]:
                pa, oa = pred.get("ahead"), out.get("ahead")
                row["cpos_ok"] = pred.get("cpos") == out.get("cpos")
                row["ahead_ok"] = (pa or {}).get("idx") == (oa or {}).get("idx")
                if pa and oa and row["ahead_ok"]:
                    row["gap_err"] = round(pa["gap_s"] - oa["gap_s"], 1)
            rows.append(row)
        scored = [r for r in rows if not r["penalty"]]
        came = [r for r in scored if r["cpos_ok"] is not None]
        gaps = [abs(r["gap_err"]) for r in scored if r["gap_err"] is not None]
        lossed = [r for r in scored if r["loss"] is not None and r["loss_pred"] is not None]
        measured = [r for r in lossed if r["loss_stops"]]            # not the setting (before our first stop)
        boxed = [r for r in scored if r["laps_early"] is not None]
        summary = {"stops": len(scored), "penalties": len(rows) - len(scored),
                   "box_known": len(boxed), "on_box_lap": sum(1 for r in boxed if r["laps_early"] == 0),
                   "rejoin": len(came), "cpos_ok": sum(1 for r in came if r["cpos_ok"]),
                   "ahead_ok": sum(1 for r in came if r["ahead_ok"]),
                   "gap_err": round(statistics.median(gaps), 1) if gaps else None,
                   "loss": len(lossed), "loss_measured": len(measured),
                   "loss_err": round(statistics.median(abs(r["loss_pred"] - r["loss"]) for r in measured), 1)
                   if measured else None}
        return {"stops": rows, "summary": summary, "finish": self._finish_check(laps, scored, st)}

    @staticmethod
    def _lap_t_before(laps, lap):
        """Race pace just before lap `lap`: the median of the last 5 green laps before it (as the plan
        had it then)."""
        times = [l["lap_time"] for l in laps if l.get("green") and lap is not None and l["lap"] < lap][-5:]
        return statistics.median(times) if times else None

    def _finish_check(self, laps, scored, st):
        """At the flag (a race whose flag fell): the fuel left on the last lap against the spare the
        plan gave the last stop (`finish_margin_laps`), and the finish lap the plan expected then."""
        r = self.race or {}
        if (not str(self.meta.get("session_type") or "").lower().startswith("race")
                or (r.get("state") or 0) < CHECKERED or not laps):
            return None
        last = laps[-1]
        adv = next((x.get("advice") for x in reversed(self.stops) if x.get("advice") and not x.get("penalty")), None) or {}
        fpl = adv.get("fpl") or st["fpl_race"]
        fuel = last.get("fuel_end") if not last.get("partial") else None
        return {"lap": last["lap"], "fuel_l": round(fuel, 1) if fuel is not None else None,
                "fuel_laps": round(fuel / fpl, 1) if fuel is not None and fpl else None,
                "margin_laps": self.settings["finish_margin_laps"], "predicted_lap": adv.get("finish"),
                "last_stop": scored[-1]["lap"] if scored else None,
                "last_kind": scored[-1]["advised_kind"] if scored else None}

    def incidents(self):
        """The team's incidents against the session's limits (iRacing's settings, sent by agents since
        2026-12-24): a penalty at `warn` and every `warn_every` after it, disqualified at `limit`
        (IncidentWarningInitialLimit, IncidentWarningSubsequentLimit, IncidentLimit; what a warning
        costs is iRacing's: a drive-through in the series seen so far). `next`: the first of them
        still ahead. The driver's own count too, while known. None without a count or a limit."""
        m, p, r = self.meta, self.priv or {}, self.race or {}
        lim, warn, every = (m.get(k) for k in ("inc_limit", "inc_warn", "inc_warn_every"))
        team = self.inc_team
        if team is None and lim is None and warn is None:
            return None
        steps = []
        if warn:
            s = warn
            while (lim is None or s < lim) and len(steps) < 100:
                steps.append(s)
                if not every or (team is not None and s > team):
                    break
                s += every
        nxt = None
        if team is not None:
            pen = next((s for s in steps if s > team), None)
            if pen is not None and (lim is None or pen < lim):
                nxt = {"kind": "penalty", "at": pen, "left": pen - team}
            elif lim is not None and lim > team:
                nxt = {"kind": "limit", "at": lim, "left": lim - team}
        mine = p.get("incidents_me") if p else None
        if mine is None:
            mine = r.get("drv_inc")
        return {"team": team, "driver": mine if isinstance(mine, int) else None,
                "driver_name": m.get("current_driver"), "limit": lim, "warn": warn, "warn_every": every,
                "reached": [s for s in steps if team is not None and s <= team]
                           + (["limit"] if lim is not None and team is not None and team >= lim else []),
                "next": nxt, "near": bool(nxt and nxt["left"] <= INC_NEAR)}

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
        out["save"] = self._saving(stops, prog, fuel, fpl, usable, reserve, finish_for, lap_t)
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

    def _saving(self, stops, prog, fuel, fpl, usable, reserve, finish_for, lap_t):
        """One stop fewer by saving fuel from now on (with no stop left: the last one): the fuel per
        lap that does it (every stop left a full tank, the finish with the reserve, as stops_for),
        how much less that is, and what it gains: the stop's cost without its fuel (stop_loss of 0 L;
        the setting before our first stop) plus the fuel that no longer goes in. `pays_s`: the lap
        time a lap that saving may cost and still gain. Saving that drops no stop never pays: a
        litre less at the stop is only 1 / fill rate seconds. None without a stop to drop."""
        n = stops - 1
        if n < 0 or (n > 0 and not usable) or not lap_t:
            return None
        fin = finish_for(n)                    # a timed race: one stop fewer can be a lap more
        laps = fin - prog
        if laps <= 0:
            return None
        target = (fuel + n * (usable or 0.0)) / (laps + reserve)
        save = fpl - target
        if save <= 0:
            return None
        fixed, how = self.stop_loss(0.0, lap_t)
        gain = fixed + save * laps / self.fill_rate()[0]
        return {"stops": n, "fpl": round(target, 3), "save_l": round(save, 3), "pct": round(100 * save / fpl, 1),
                "laps": round(laps, 1), "finish": fin, "gain_s": round(gain, 0), "pays_s": round(gain / laps, 2),
                "loss_from": "measured" if how["stops"] else "setting"}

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

    def result(self, now_wall):
        """Where we ended a race that's over: our last position, overall and in class, of how many
        cars; `flag`: the agents saw the flag, else it's only the last one known. None for another
        session, one that still runs, or without a position."""
        r, f = self.race or {}, self.freshness(now_wall)
        if (not str(self.meta.get("session_type") or "").lower().startswith("race") or f["state"] != "ended"
                or not (r.get("pos") or 0) > 0):
            return None
        cars = self.board.lineup
        ours = (cars.get(int(self.key.split("_")[2])) or {}).get("class")
        same = sum(1 for c in cars.values() if c.get("class") == ours) if ours else None
        cpos = r.get("class_pos") if (r.get("class_pos") or 0) > 0 else None
        return {"pos": r["pos"], "cars": len(cars) if len(cars) >= r["pos"] else None,
                "cpos": cpos, "class_cars": same if same and cpos and same >= cpos else None,
                "flag": f["ended_by"] == "flag"}

    # ------------------------------------------------------------------ view
    def view(self, now_wall):
        st = self.stats()
        plan = self.plan(st, now_wall)
        agents = [{"name": a.get("name"), "role": a.get("role"), "ver": a.get("ver"),
                   "online": now_wall - a.get("last", 0) < AGENT_OFFLINE_S,
                   "age": round(now_wall - a.get("last", 0), 1)} for a in self.agents.values()]
        cur = self.meta.get("current_driver")
        stint_start = None
        ss = self.stint_stops()
        if ss and ss[-1].get("t_out") is not None:
            stint_start = ss[-1]["t_out"]
        stint = {"driver": cur, "since_t": stint_start,
                 "time_s": round(self.race_t - stint_start, 0) if stint_start and self.race_t > -1e8 else None}
        return {"key": self.key, "meta": self.meta, "race": self.race, "stint_idx": len(self.stint_stops()),
                "race_age": round(now_wall - self.race_wall, 1) if self.race else None,
                "priv": self.priv, "priv_age": round(now_wall - self.priv_wall, 1) if self.priv else None,
                "priv_from": self.priv_from, "plan": plan, "stint_now": stint,
                "rejoin": self.rejoin(plan, now_wall), "incidents": self.incidents(), "review": self.review(st),
                "stats": {k: v for k, v in st.items() if k != "laps"}, "laps": st["laps"],
                "stops": [self._stop_rec(x) for x in self.stops],
                "in_pits": any(x.get("t_out") is None for x in self.stops), "agents": agents,
                "fresh": self.freshness(now_wall), "updated": self.updated}


def wet_lap(lap):
    """Was this lap on rain tyres (True) or in a session not declared wet (False)? None: it doesn't say:
    slicks in a session declared wet (raining already, or drying), or an agent from before 20 December
    2026."""
    if lap.get("wet") is None:
        return None
    return False if not lap["wet"] else True if (lap.get("compound") or 0) >= 1 else None


def _mark_untimed(laps):
    """Laps on slicks in the rain say little about a driver: each lap in a session declared wet but not
    on rain tyres, slower than SAME_PACE x a quick dry one of these laps, is `untimed` (counted only)."""
    dry = sorted(l["lap_time"] for l in laps if l["green"] and not l.get("wet"))
    limit = dry[len(dry) // 4] * SAME_PACE if dry else math.inf
    for l in laps:
        l["untimed"] = bool(l.get("wet")) and not wet_lap(l) and (l.get("lap_time") or 0) > limit


def _weather(by_driver, part):
    """part(laps per driver) for the laps on slicks and those on rain tyres (wet_lap) apart: the dry
    ones' as they are, the wet ones' under `wet`. `cond`: "dry" with both, "wet" when every lap was on
    rain tyres (then they're the ones on top), None without such a lap."""
    dry, wet = {}, {}
    for d, laps in by_driver.items():
        for l in laps:
            (wet if wet_lap(l) else dry).setdefault(d, []).append(l)
    return {**part(dry or wet), "cond": None if not wet else "dry" if dry else "wet",
            "wet": part(wet) if dry and wet else None}


def driver_stats(cars, kind="race"):
    """The Driver stats page, over every team session on the hub (`kind` "race": race sessions only,
    "practice": every other session (practice, qualifying, testing), or "all"): per driver the totals (with `fastest_in`: sessions in which they set the team's
    fastest lap); per race each driver's laps, fastest and average lap; per track
    (and car) everyone's best and average side by side, where the time goes (track_compare:
    sectors, top speed, consistency) and the sessions it rolls up, newest first. Averages use green
    laps (lap_list). Per race and per track the laps on rain tyres are apart (_weather), so rain
    doesn't make anyone look slower."""
    races, totals, track_laps, track_sectors, track_paths, track_sessions = [], {}, {}, {}, {}, {}
    sessions = []
    for c in cars:
        stype = str(c.meta.get("session_type") or "")
        is_race = stype.lower().startswith("race")
        if (kind == "race" and not is_race) or (kind == "practice" and is_race):
            continue
        laps = c.lap_list()
        if not laps:
            continue
        track, model = c.meta.get("track") or "?", c.meta.get("car_name") or "?"
        try:
            ours = c.board.laps.get(int(str(c.key).split("_")[2]), {})
        except (IndexError, ValueError):
            ours = {}
        by = {}
        for l in laps:                         # laps from agents before the team lap had them: the board's
            o = ours.get(l["lap"]) or {}
            for k in ("vmax", "sec", "smin", "smax"):
                if l.get(k) is None and o.get(k) is not None:
                    l[k] = o[k]
            by.setdefault(l.get("driver") or "?", []).append(l)
            track_laps.setdefault((track, model), {}).setdefault(l.get("driver") or "?", []).append(l)
        if c.meta.get("sectors"):
            track_sectors.setdefault((track, model), c.meta["sectors"])
        if c.meta.get("track_path"):
            track_paths.setdefault((track, model), c.meta["track_path"])
        stint_drivers = [s["driver"] for s in c.stats()["stints"]]
        bests = {d: TeamCar._best(dl) for d, dl in by.items()}
        fastest = min((b for b in bests.values() if b), default=None)
        for d, dl in by.items():
            t = totals.setdefault(d, {"driver": d, "races": 0, "laps": 0, "time_s": 0.0, "stints": 0, "incidents": 0,
                                      "fastest_in": 0})
            t["races"] += 1
            t["laps"] += len(dl)
            t["time_s"] += sum(l["lap_time"] for l in dl if (l.get("lap_time") or 0) > 0)
            t["stints"] += stint_drivers.count(d)
            t["incidents"] += sum(l.get("incidents") or 0 for l in dl)
            if fastest is not None and bests[d] == fastest:           # the team's fastest lap of the session
                t["fastest_in"] += 1
        sessions.append((c, track, model, stype, by))
    for by in track_laps.values():             # against the dry laps of every session there
        _mark_untimed([l for dl in by.values() for l in dl])
    for c, track, model, stype, by in sessions:
        races.append({"key": c.key, "track": track, "car": model, "session_type": stype,
                      "when": c.race_wall or c.updated, "laps": sum(len(dl) for dl in by.values()),
                      **_weather(by, _session_part)})
        track_sessions.setdefault((track, model), []).append(races[-1])
    for t in totals.values():
        t["time_s"] = round(t["time_s"], 1)
        t["inc_per_100"] = round(100.0 * t["incidents"] / t["laps"], 1) if t["laps"] else None
    out_tracks = []
    for (track, model), by in track_laps.items():
        starts = track_sectors.get((track, model))
        there = sorted(track_sessions.get((track, model), []), key=lambda r: -(r["when"] or 0))
        out_tracks.append({"track": track, "track_path": track_paths.get((track, model)), "car": model,
                           **_weather(by, lambda part: _track_part(part, starts)), "sessions": there,
                           "first": min((r["when"] for r in there if r["when"]), default=None),
                           "last": max((r["when"] for r in there if r["when"]), default=None),
                           "laps": sum(len(dl) for dl in by.values())})
    if kind == "practice":                 # the track practised last first: the next race's
        out_tracks.sort(key=lambda x: -(x["last"] or 0))
    else:
        out_tracks.sort(key=lambda x: -x["laps"])
    races.sort(key=lambda r: -(r["when"] or 0))
    return {"kind": kind, "drivers": sorted(totals.values(), key=lambda t: -t["laps"]),
            "races": races, "tracks": out_tracks}


def _timed(laps):
    return [l for l in laps if not l.get("untimed")]


def _session_part(by_driver):
    """One session's laps in one weather: each driver's laps, best and average."""
    rows = []
    for d, dl in by_driver.items():
        timed = _timed(dl)
        green = [l["lap_time"] for l in timed if l["green"]]
        rows.append({"driver": d, "laps": len(dl), "best": TeamCar._best(timed),
                     "avg": round(statistics.mean(green), 3) if green else None, "green_laps": len(green)})
    rows.sort(key=lambda r: -r["laps"])
    return {"drivers": rows, "fastest": min((r["best"] for r in rows if r["best"]), default=None)}


def _track_part(by_driver, starts):
    """One track's laps in one weather, over all its sessions: everyone's best and average with the gaps,
    every green lap's time, and track_compare's numbers."""
    rows = []
    for d, dl in by_driver.items():
        timed = _timed(dl)
        times = [l["lap_time"] for l in timed if l["green"]]
        rows.append({"driver": d, "laps": len(dl), "best": TeamCar._best(timed),
                     "avg": round(statistics.mean(times), 3) if times else None,
                     "times": [round(x, 3) for x in times]})
    fb = min((r["best"] for r in rows if r["best"]), default=None)
    fa = min((r["avg"] for r in rows if r["avg"]), default=None)
    cmp = track_compare({d: _timed(dl) for d, dl in by_driver.items()}, starts)
    for r in rows:
        r["gap_best"] = round(r["best"] - fb, 3) if r["best"] and fb else None
        r["gap_avg"] = round(r["avg"] - fa, 3) if r["avg"] and fa else None
        r.update(cmp["drivers"].get(r["driver"], {}))
    rows.sort(key=lambda r: (r["best"] is None, r["best"] or 0))
    return {"drivers": rows, "fastest": fb, **{k: v for k, v in cmp.items() if k != "drivers"}}


def track_compare(by_driver, starts=None):
    """Where the time goes on one track in one car, per driver over all their laps there: the best
    time in each of iRacing's sectors (from laps without pit lane or caution, so a slow sector
    elsewhere in the lap doesn't hide a good one), the lap those add up to (`ideal`), the average
    per sector over green laps, the top speed (best and median of laps without pit lane), each
    sector's lowest and highest speed (median over green laps; only from the driving PC, so only
    for laps since the agent sends them) and how much the green laps spread (`sd`, s). Sectors
    only from laps with the usual number of them (an agent's sectors are the session's)."""
    counts = {}
    for dl in by_driver.values():
        for l in dl:
            if l.get("sec"):
                counts[len(l["sec"])] = counts.get(len(l["sec"]), 0) + 1
    n = max(counts, key=counts.get) if counts else 0

    def per_sector(laps, key, fn, nd):
        vals = [l[key] for l in laps if isinstance(l.get(key), list) and len(l[key]) == n]
        return [round(fn(v[i] for v in vals), nd) for i in range(n)] if vals else None

    out = {}
    for d, dl in by_driver.items():
        clean = [l for l in dl if not l.get("pit") and not l.get("caution") and (l.get("lap_time") or 0) > 0]
        green = [l for l in clean if l.get("green")]
        times = [l["lap_time"] for l in green]
        speeds = [l["vmax"] for l in clean if (l.get("vmax") or 0) > 0]
        best = per_sector(clean, "sec", min, 3) if n else None
        ideal = min([sum(best)] + [l["lap_time"] for l in clean]) if best else None   # a few ms over: its best lap
        out[d] = {"sec_best": best, "ideal": round(ideal, 3) if ideal else None,
                  "sec_avg": per_sector(green, "sec", lambda v: statistics.mean(list(v)), 3) if n else None,
                  "sec_laps": sum(1 for l in clean if len(l.get("sec") or []) == n) if n else 0,
                  "smin": per_sector(green, "smin", lambda v: statistics.median(list(v)), 1) if n else None,
                  "smax": per_sector(green, "smax", lambda v: statistics.median(list(v)), 1) if n else None,
                  "vmax": max(speeds) if speeds else None,
                  "vmax_med": round(statistics.median(speeds), 1) if speeds else None,
                  "sd": round(statistics.stdev(times), 3) if len(times) >= 3 else None}
    rows = [r for r in out.values() if r["sec_best"]]
    return {"sectors": n or None, "sector_starts": starts if starts and len(starts) == n else None,
            "sec_fastest": [min(r["sec_best"][i] for r in rows) for i in range(n)] if rows else None,
            "drivers": out}
