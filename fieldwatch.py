"""Opponents' pit stops: runs pitpredict's model (pitcore.Tracker) inside the agent, next to iRacing.

iRacing doesn't show other cars' fuel, so pitcore estimates it per car from the VRS fuel/lap,
how far the car has driven and how long it stood in its pit box. Stall times have to be timed
to the second, which only works on the PC itself (10 Hz), not from snapshots sent over the
network. So every agent runs its own tracker and sends the hub what it worked out:

  fev    every event the tracker logs (predictions, stops, cautions, ...), numbered per agent
         (``seq``) and never dropped: the hub stores them and builds the report from them
  field  every 2 s the current table (one row per car), only the newest one matters
  cars   every 10 s while the session is *not* tracked (practice, qualifying): its track and car
         models, so the team can fill in the fuel data on the dashboard before the race

The fuel data (fuel/lap per car at this track, tank sizes) comes from the hub, where it is
edited on the dashboard; ``set_config`` applies a new version during the session.
"""
from __future__ import annotations

from pitcore import (Config, EventLog, Tracker, is_practice_type, is_race_type, r3, read_session_meta,
                     read_snapshot)

FIELD_EVERY_S = 2.0
CARS_EVERY_S = 10.0
RECENT_STOPS = 15


def _get(ir, key, default=None):
    try:
        v = ir[key]
    except Exception:
        return default
    return default if v is None else v


class FieldWatcher:
    """pitpredict's App without files: one Tracker per tracked session, results as hub messages."""

    def __init__(self, name, agent_id, cfg=None, cfg_version=None, meta_every_s=5.0,
                 field_every_s=FIELD_EVERY_S):
        self.name = name
        self.agent_id = agent_id
        self.cfg = cfg if cfg is not None else Config({})
        self.cfg_version = cfg_version
        self.meta_every_s = meta_every_s
        self.field_every_s = field_every_s
        self.tracker = None
        self.session = None              # (sub, session_num) of the open tracker
        self.track = None                # the track of the current session (for the fuel data)
        self.track_path = None           # its path as the sim reports it (WeekendInfo.TrackName)
        self.player_idx = None           # the team car: DriverInfo.DriverCarIdx
        self.seq = 0
        self.out = []
        self.notices = []                # lines for the agent's console
        self._session_key = None
        self._last_session_num = None
        self._last_meta = -1e9
        self._last_field = -1e9
        self._last_cars = -1e9
        self._waiting_for = None
        self._unknown = None

    @property
    def practice(self):
        return bool(self.cfg.defaults.get("practice"))

    def set_config(self, data, version=None):
        """A new version of the fuel data (pitcore's format: defaults + cars)."""
        self.cfg = data if isinstance(data, Config) else Config(data)
        self.cfg_version = version
        if self.tracker:
            self.tracker.practice_enabled = self.practice
            self.tracker.update_config(self.cfg)

    # ---- main ---------------------------------------------------------------------
    def tick(self, ir, wall, driving):
        """One telemetry frame. ``driving``: this PC's user is in the team car (only then is
        FuelLevel the car's fuel; a crew PC reads 0.0, which must not count as a reading)."""
        snap = read_snapshot(ir)
        if snap is None:
            return self._flush()
        switched = self._last_session_num is not None and snap.session_num != self._last_session_num
        self._last_session_num = snap.session_num
        if switched or wall - self._last_meta >= (self.meta_every_s if self.tracker else 1.0):
            self._last_meta = wall
            meta = read_session_meta(ir, snap.session_num)
            if meta is None:
                return self._flush()
            self.track, self.track_path = meta.track, meta.track_path
            car = (_get(ir, "DriverInfo") or {}).get("DriverCarIdx")
            self.player_idx = int(car) if car is not None and int(car) >= 0 else None
            tracked = is_race_type(meta.session_type) or (self.practice and is_practice_type(meta.session_type))
            if not tracked:
                self._close("session_change")
                if self._waiting_for != meta.key:
                    self._waiting_for = meta.key
                    hint = "" if self.practice else " (practice is tracked when 'practice' is on in the fuel data)"
                    self.notices.append(f"field: {meta.session_type} (session {meta.session_num}) not tracked{hint}")
                if wall - self._last_cars >= CARS_EVERY_S:
                    self._last_cars = wall
                    self.out.append(self._stamp(lineup(meta, self.player_idx, self.cfg_version),
                                                (meta.subsession_id, meta.session_num)))
                return self._flush()
            self._open(meta)
            self.tracker.set_meta(meta, self.player_idx)
            unknown = sorted(self.tracker.unknown_cars)
            if unknown != self._unknown:
                self._unknown = unknown
                self.notices.append(f"field: no fuel data for {', '.join(unknown)} - fill it in on the dashboard "
                                    f"(Fuel data)" if unknown else "field: fuel data for every car model")
        if self.tracker is None:
            return self._flush()
        snap.player_idx = self.player_idx
        if not driving:
            snap.player_fuel = None
        self.tracker.tick(snap)
        if wall - self._last_field >= self.field_every_s:
            self._last_field = wall
            self._send_field(wall)
        return self._flush()

    def close(self, reason="end"):
        """End of the session (or the agent stops): the tracker logs its end, the table goes out once more."""
        self._close(reason)
        return self._flush()

    # ---- internals ------------------------------------------------------------------
    def _close(self, reason):
        if self.tracker:
            self.tracker.finish_session(reason)
            self._send_field(None)
            self._last_meta = -1e9           # read the session info again right away
            self._last_field = -1e9
        self.tracker = None
        self._session_key = None

    def _open(self, meta):
        if meta.key == self._session_key and self.tracker is not None:
            return
        self._close("session_change")
        self._session_key = meta.key
        self.session = (meta.subsession_id, meta.session_num)
        sess = self.session
        log = EventLog(sink=lambda ev, s=sess: self._event(ev, s))
        self.tracker = Tracker(self.cfg, log, practice=self.practice)
        self.notices.append(f"field: tracking {meta.track} {meta.session_type} (session {meta.session_num})")

    def _event(self, ev, sess):
        self.seq += 1
        self.out.append(self._stamp({"type": "fev", "seq": self.seq, "ev": ev}, sess))

    def _send_field(self, wall):
        if self.tracker and self.tracker.meta:
            self.out.append(self._stamp({"type": "field", "view": field_view(self.tracker),
                                         "cfg_version": self.cfg_version}, self.session))

    def _stamp(self, m, sess):
        m.update({"from": self.name, "agent_id": self.agent_id, "sub": sess[0], "session_num": sess[1],
                  "car": self.player_idx})
        return m

    def _flush(self):
        out, self.out = self.out, []
        return out


def lineup(meta, player_idx, cfg_version):
    """A session's cars for the fuel data editor (names, classes and colours as Tracker.set_meta has them)."""
    cars = []
    for idx, d in sorted(meta.drivers.items()):
        name = d.get("CarScreenName", "?")
        col = d.get("CarClassColor")
        cars.append({"car": idx, "car_name": name, "car_path": d.get("CarPath") or "",
                     "class": d.get("CarClassShortName") or name,
                     "class_color": f"#{int(col):06x}" if isinstance(col, int) else str(col or ""),
                     "player": idx == player_idx})
    return {"type": "cars", "track": meta.track, "track_path": meta.track_path,
            "session_type": meta.session_type, "cars": cars,
            "cfg_version": cfg_version}


# ---------------------------------------------------------------------------
# the table the dashboard shows (what pitpredict's live.html showed)
# ---------------------------------------------------------------------------
def sorted_cars(tr):
    s = tr.last_snapshot

    def key(c):
        pos = s.position[c.idx] if s and c.idx < len(s.position) else 0
        return (c.retired, pos <= 0, pos if pos > 0 else 0, -(c.progress or 0))
    return [c for c in sorted(tr.cars.values(), key=key) if c.progress is not None]


def car_state(c):
    p = c.last_pred or {}
    if c.retired:
        return "out"
    if c.phase in ("pit", "reset"):
        return "pit"
    if not c.fpl:
        return "no_fuel_data"
    if c.fuel_now is None:
        return "fuel_unknown"            # known after its next stop
    return p.get("status") or "waiting"  # stop | no_stop | waiting (no prediction yet)


def fill_source(tr):
    if tr.cfg.defaults.get("fill_rate_lps"):
        return "config"
    return "learned" if len(tr.fill_samples) >= 10 else "placeholder"


def field_view(tr):
    s = tr.last_snapshot

    def at(arr, i):
        return arr[i] if s and arr and i < len(arr) else None

    rows = []
    for c in sorted_cars(tr):
        p = c.last_pred or {}
        ev = c.stops[-1].get("eval", {}) if c.stops else {}
        rows.append({
            "car": c.idx, "number": c.number, "team": c.team, "driver": c.driver, "label": c.label,
            "model": c.car, "class": c.car_class, "color": c.class_color, "player": c.is_player,
            "pos": at(s.position if s else None, c.idx), "class_pos": at(s.class_position if s else None, c.idx),
            "progress": r3(c.progress), "fuel": r3(c.fuel_now),
            "fuel_real": r3(s.player_fuel) if c.is_player and s and s.player_fuel is not None else None,
            "fpl": c.fpl, "fpl_cfg": c.fpl_cfg, "tank": r3(c.tank), "tank_pct": c.max_fuel_pct,
            "tank_source": c.tank_source, "state": car_state(c),
            "point": p.get("point") if p.get("status") == "stop" else None,
            "overdue": p.get("overdue") if p.get("status") == "stop" else None,
            "wet": c.wet,
            "earliest": p.get("earliest"), "latest": p.get("latest"), "stops_needed": p.get("stops_needed"),
            "stops": len(c.stops),
            "eval": {k: ev.get(k) for k in ("10_laps", "5_laps", "1_laps") if ev.get(k)}})
    stops = []
    for st in reversed(tr.recent_stops[-RECENT_STOPS:]):
        c = tr.cars.get(st["car"])
        stops.append({"car": st["car"], "label": c.label if c else str(st["car"]), "lap": st["lap"],
                      "stall_s": st["stall_s"], "fuel_added": st.get("fuel_added_est"), "full": st.get("full"),
                      "kind": st.get("kind"), "caution": st.get("caution"), "penalty": bool(st.get("penalty")),
                      "eval": st.get("eval", {})})
    tremain = s.time_remain if s and s.time_remain is not None and 0 <= s.time_remain < 86400 else None
    return {"track": tr.meta.track, "session_type": tr.meta.session_type, "practice": tr.is_practice,
            "t": r3(s.t) if s else None, "time_remain": r3(tremain),
            "leader_finish": tr.leader_finish if not tr.is_practice else None,
            "fill_rate": round(tr.fill_rate(), 2), "fill_source": fill_source(tr), "caution": tr.caution,
            "race_started": tr.race_started, "joined_late": tr.joined_late, "race_over": tr.race_over,
            "warnings": list(tr.warnings), "unknown_cars": sorted(tr.unknown_cars),
            "declared_wet": tr.declared_wet, "wetness": tr.wetness,
            "wet_factor": tr.wet_factor() if tr.declared_wet else None,
            "wet_factor_from": tr.cfg.defaults.get("wet_fuel_factor_from"),
            "rows": rows, "stops": stops}
