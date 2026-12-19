"""Core logic for the iRacing opponent pit-stop predictor.

Nothing in here imports pyirsdk directly: it only uses the ``ir['VarName']``
interface, so the same code is driven by the real sim (pit_predictor.py) and by
the fake race in simulate.py.

Model in one paragraph
----------------------
iRacing does not expose opponents' fuel, so every car's fuel is *estimated*:
  * stint starts with a known amount (full tank at the green flag, or whatever
    we estimate went in at the last stop),
  * fuel is burned per lap-distance travelled using the VRS fuel/lap from the
    config (scaled down under caution),
  * at a stop, fuel added = (stationary time - overhead) x fill rate, capped at
    tank capacity. The fill rate is learned from YOUR OWN stops if you don't
    set it in the config.
The predicted stop is the last time the car passes its pit box before the
estimated fuel drops below the reserve. The earliest sensible stop is
the first pass after which a full tank (plus any further stops) still reaches
the finish. Every prediction is logged, and when the car actually stops,
every prediction made during that stint is scored.

Rain: the VRS numbers are dry. In a session declared wet, a car on wet tyres
burns wet_fuel_factor x its VRS fuel/lap (0.95 by default; measured on your own
car where it can be: teamdash's hub sends it). What a car's stints teach is
measured against that base, and starts again when it changes tyres between
wets and slicks. A stop served for a black flag (CarIdxSessionFlags) is a
penalty: nothing is learned from it and it isn't scored.
"""
from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass, field

# ---- iRacing enums (irsdk_TrkLoc / irsdk_Flags / irsdk_SessionState) -------
SURF_NOT_IN_WORLD = -1
SURF_OFF_TRACK = 0
SURF_IN_PIT_STALL = 1
SURF_APPROACHING_PITS = 2
SURF_ON_TRACK = 3

FLAG_CAUTION = 0x4000
FLAG_CAUTION_WAVING = 0x8000
FLAG_BLACK = 0x010000              # per car (CarIdxSessionFlags): a penalty to serve in the pits
PENALTY_SEEN_S = 120.0             # a black flag this recent at pit entry: the visit serves it

STATE_RACING = 4
STATE_CHECKERED = 5
STATE_COOLDOWN = 6

LAPS_UNLIMITED = 32767
TIME_UNLIMITED_ABOVE = 86400 * 2   # iRacing reports ~604800 s for "no time limit"

STATIONARY_MPS = 0.5               # below this speed a car in its stall counts as stopped

DEFAULTS = {
    "reserve_laps": 0.2,           # fuel margin (in laps) teams keep when they pit
    "fill_rate_lps": None,         # litres/s. None = learn from your own stops
    "fallback_fill_rate_lps": 2.5, # used until a rate has been learned. CHECK THIS for your car.
    "stall_overhead_s": 1.0,       # stationary time that isn't refuelling
    "min_stop_s": 2.0,             # shorter stationary time = drive-through / stop & go
    "caution_fuel_factor": 0.6,    # fuel burn under caution relative to green
    "start_fuel": "full",          # "full" or litres at the green flag
    "formation_fuel_l": 0.0,       # fuel burned before the green flag, in litres (overrides the next)
    "formation_fuel_laps": 1.25,   # ...or in racing laps' worth of fuel (rolling start + pace lap).
                                   # Measured in a real 3h Misano race: ~3-4 L, i.e. ~1.25 laps
    "short_stop_s": 15.0,          # stationary less than this = penalty / splash / repair (not a fuel stop)
    "long_stop_s": 100.0,          # stationary more than this = incident / damage repair
    "final_stop_guess": "middle",  # last stop of the race: "middle" of the window or "latest" possible
    "early_fuel_frac": 0.25,       # stopped with more than this part of the tank left = early stop
                                   # (strategy / damage). In a real race fuel stops arrived with 0-18%
    "tire_change_s": 25.0,         # 4-tyre change time. Longer stops are refuel-limited,
                                   # which lets us measure the car's real fuel/lap
    "learn_weight": 0.5,           # how much one measured stint moves the fuel/lap
    "learn_clamp": 0.12,           # never move fuel/lap more than +-12% from the VRS value
    "learn_threshold": 0.03,       # use a car's measured fuel/lap only when it is >3% off VRS
    "wet_fuel_factor": 0.95,       # fuel/lap on wet tyres in a session declared wet, x the (dry) VRS value.
                                   # Wet Monza 2026-12-19: the field ~0.88 while it rained, ~1.0 drying
}
LEARN_UP_MAX = 0.25                # a car "using" this much more than its base is a misread stop, not fuel
LEARN_UP_LAPS = 2.0                # learn upwards from a stint only if it came in with <= this many laps left


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def parse_num(v, default=None):
    """'7.00 km' -> 7.0, '1.000 %' -> 1.0, 3 -> 3.0"""
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().split()[0])
    except (ValueError, IndexError):
        return default


def norm_pct(v):
    """iRacing reports fuel limits as 0.98, '0.980 %' or 98 -> always a fraction (0.98)."""
    p = parse_num(v)
    if p is None:
        return None
    return p / 100.0 if p > 1.0001 else p


def black_flag(flags, i):
    """Car i has a black flag (a penalty to serve). Flags are unsigned bits (pyirsdk reads them
    so): anything else (a missing car, a sim that doesn't send them) is none."""
    try:
        f = flags[i]
    except (IndexError, TypeError):
        return False
    return isinstance(f, int) and f > 0 and bool(f & FLAG_BLACK)


def snap_down(x, pct):
    """Last time at or before progress x that the car is at lap fraction pct."""
    if pct is None:
        return x
    return math.floor(x - pct) + pct


def snap_up(x, pct):
    if pct is None:
        return x
    return math.ceil(x - pct) + pct


def lap_label(progress):
    """Progress 23.97 (23 laps done, 97% into the next) -> lap 24."""
    return int(math.floor(progress)) + 1


def r3(x):
    return None if x is None else round(float(x), 3)


def is_race_type(t):
    return (t or "").lower().startswith("race")


def is_practice_type(t):
    t = (t or "").lower()
    return "practice" in t or "warmup" in t or "warm up" in t


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
class Config:
    def __init__(self, data=None):
        data = data or {}
        self.defaults = {**DEFAULTS, **(data.get("defaults") or {})}
        self.cars = data.get("cars") or {}

    @classmethod
    def load(cls, path):
        import yaml
        with open(path, encoding="utf-8") as f:
            return cls(yaml.safe_load(f) or {})

    def lookup(self, *names):
        """Find the config block for a car: exact name, then case-insensitive."""
        for n in names:
            if n and n in self.cars:
                return self.cars[n], n
        low = {k.lower(): k for k in self.cars}
        for n in names:
            if n and n.lower() in low:
                k = low[n.lower()]
                return self.cars[k], k
        return None, None

    def get(self, key, car_cfg=None):
        if car_cfg and car_cfg.get(key) is not None:
            return car_cfg[key]
        return self.defaults.get(key)


# ---------------------------------------------------------------------------
# telemetry snapshot (one poll of the sim)
# ---------------------------------------------------------------------------
@dataclass
class Snapshot:
    t: float
    session_num: int
    session_state: int
    session_flags: int
    time_remain: float | None
    laps_remain: int | None
    lap_completed: list
    lap_dist_pct: list
    surface: list
    on_pit_road: list
    position: list
    class_position: list
    tire_compound: list
    player_idx: int | None
    player_fuel: float | None
    car_flags: list = field(default_factory=list)   # CarIdxSessionFlags (black: a penalty); [] if not sent
    declared_wet: bool | None = None                 # WeatherDeclaredWet: wet tyres allowed
    track_wetness: int | None = None                 # TrackWetness: 1 dry .. 7 extremely wet (0 unknown)


def _get(ir, key, default=None):
    try:
        v = ir[key]
    except Exception:
        return default
    return default if v is None else v


def read_snapshot(ir) -> Snapshot | None:
    t = _get(ir, "SessionTime")
    lc = _get(ir, "CarIdxLapCompleted")
    if t is None or lc is None:
        return None
    n = len(lc)
    return Snapshot(
        t=float(t),
        session_num=int(_get(ir, "SessionNum", 0)),
        session_state=int(_get(ir, "SessionState", 0)),
        session_flags=int(_get(ir, "SessionFlags", 0)),
        time_remain=_get(ir, "SessionTimeRemain"),
        laps_remain=_get(ir, "SessionLapsRemainEx"),
        lap_completed=list(lc),
        lap_dist_pct=list(_get(ir, "CarIdxLapDistPct", [-1] * n)),
        surface=list(_get(ir, "CarIdxTrackSurface", [SURF_NOT_IN_WORLD] * n)),
        on_pit_road=list(_get(ir, "CarIdxOnPitRoad", [False] * n)),
        position=list(_get(ir, "CarIdxPosition", [0] * n)),
        class_position=list(_get(ir, "CarIdxClassPosition", [0] * n)),
        tire_compound=list(_get(ir, "CarIdxTireCompound", [-1] * n)),
        player_idx=_get(ir, "PlayerCarIdx"),
        player_fuel=_get(ir, "FuelLevel"),
        car_flags=list(_get(ir, "CarIdxSessionFlags", [])),
        declared_wet=None if _get(ir, "WeatherDeclaredWet") is None else bool(_get(ir, "WeatherDeclaredWet")),
        track_wetness=None if _get(ir, "TrackWetness") is None else int(_get(ir, "TrackWetness")),
    )


@dataclass
class SessionMeta:
    track: str
    track_len_m: float
    session_num: int
    session_type: str
    drivers: dict          # car_idx -> driver dict from DriverInfo
    subsession_id: int = 0 # unique per event: a new event never reuses old data
    player_fuel_max_l: float | None = None   # your car's physical tank (DriverCarFuelMaxLtr)
    player_max_fuel_pct: float | None = None # your car's fuel limit this event (DriverCarMaxFuelPct)
    track_path: str | None = None            # teamdash: WeekendInfo.TrackName ("spa 2024 up")

    @property
    def key(self):
        return (self.subsession_id, self.track, self.session_num)


def read_session_meta(ir, session_num) -> SessionMeta | None:
    wi = _get(ir, "WeekendInfo")
    di = _get(ir, "DriverInfo")
    si = _get(ir, "SessionInfo")
    if not wi or not di:
        return None
    stype = "?"
    for s in (si or {}).get("Sessions", []) or []:
        if s.get("SessionNum") == session_num:
            stype = s.get("SessionType", "?")
    track = wi.get("TrackDisplayName", "?")
    cfg = wi.get("TrackConfigName")
    if cfg:
        track = f"{track} - {cfg}"
    drivers = {}
    for d in di.get("Drivers", []) or []:
        if d.get("CarIsPaceCar") or d.get("IsSpectator"):
            continue
        drivers[int(d["CarIdx"])] = d
    return SessionMeta(track, parse_num(wi.get("TrackLength"), 5.0) * 1000.0,
                       session_num, stype, drivers, int(wi.get("SubSessionID") or 0),
                       parse_num(di.get("DriverCarFuelMaxLtr")), norm_pct(di.get("DriverCarMaxFuelPct")),
                       wi.get("TrackName"))


# ---------------------------------------------------------------------------
# per-car state
# ---------------------------------------------------------------------------
@dataclass
class CarState:
    idx: int
    number: str = ""
    driver: str = ""
    team: str = ""
    car: str = ""
    car_path: str = ""              # teamdash: CarPath, the fuel data's key
    car_class: str = ""
    class_color: str = ""
    is_player: bool = False
    cfg_key: str | None = None
    fpl: float | None = None        # litres per green lap (VRS, adjusted by learning)
    fpl_cfg: float | None = None    # the VRS value from the config
    fpl_base: float | None = None   # what learning starts from: VRS, x wet_fuel_factor on wets in the wet
    learned: bool = False           # fpl was learned from this car's stints (else it is fpl_base)
    wet: bool = False               # on wet tyres in a session declared wet
    compound: int = -1              # CarIdxTireCompound now
    black_t: float | None = None    # session time a black flag was last seen on this car
    penalty: bool = False           # this pit visit serves a black flag
    tank_raw: float | None = None   # physical tank size (L)
    max_fuel_pct: float | None = None  # BoP fuel limit for this event (fraction)
    tank_source: str = ""           # config | iracing (your own car model) | override (usable_l)
    tank: float | None = None       # usable capacity incl. BoP max-fuel %
    fill_rate: float | None = None
    # dynamic -------------------------------------------------------------
    progress: float | None = None   # laps completed + fraction
    last_lc: int = -10
    last_cross_t: float | None = None
    lap_times: list = field(default_factory=list)   # (seconds, valid)
    lap_had_pit: bool = False
    lap_had_caution: bool = False
    fuel_base: float | None = None  # estimated fuel at stint start
    fuel_used: float = 0.0
    stint_full: bool = False        # this stint started from a (presumed) full tank
    fuel_used_vrs: float = 0.0      # shadow: fuel used this stint at the plain VRS rate
    phase: str = "track"            # track | pit
    pit_entry_t: float = 0.0
    stall_time: float = 0.0
    stop_prog: float | None = None
    stop_t: float | None = None
    fuel_at_stop: float | None = None
    caution_in_pit: bool = False
    compound_in: int = -1
    pit_pct: float | None = None
    stops: list = field(default_factory=list)
    pending: list = field(default_factory=list)      # predictions this stint
    last_pred: dict | None = None
    retired: bool = False
    last_seen_t: float | None = None

    @property
    def fuel_now(self):
        if self.fuel_base is None:
            return None
        return self.fuel_base - self.fuel_used

    def avg_lap(self):
        """Median of the last 5 green laps within 7% of the quickest of the last 8: when rain
        comes, the wet laps count after a few laps (the best of the whole race never let them)."""
        valid = [lt for lt, ok in self.lap_times if ok][-8:]
        if not valid:
            return None
        best = min(valid)
        recent = [lt for lt in valid if lt < best * 1.07][-5:]
        return statistics.median(recent) if recent else best

    @property
    def label(self):
        who = self.team or self.driver
        return f"#{self.number} {who}".strip()


# ---------------------------------------------------------------------------
# event log
# ---------------------------------------------------------------------------
class EventLog:
    """Every event the tracker logs: kept in memory, optionally appended to a file, and
    optionally handed to ``sink`` (teamdash: the agent's queue to the hub)."""

    def __init__(self, path=None, sink=None):
        self.path = path
        self.sink = sink
        self.f = open(path, "a", encoding="utf-8") if path else None
        self.events = []

    def write(self, ev):
        self.events.append(ev)
        if self.f:
            self.f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.f.flush()
        if self.sink:
            self.sink(ev)

    def close(self):
        if self.f:
            self.f.close()


# ---------------------------------------------------------------------------
# tracker
# ---------------------------------------------------------------------------
class Tracker:
    def __init__(self, cfg: Config, log: EventLog, practice=False):
        self.cfg = cfg
        self.log = log
        self.practice_enabled = practice
        self.reset()

    def reset(self):
        self.cars: dict[int, CarState] = {}
        self.meta: SessionMeta | None = None
        self.prev_t = None
        self.race_started = False
        self.green_t = None
        self.joined_late = False
        self.race_over = False
        self.caution = False
        self.global_pit_pcts = []
        self.fill_samples = []
        self.prev_player_fuel = None
        self.leader_finish = None
        self.time_to_finish = None
        self.leader_idx = None
        self.recent_stops = []
        self.last_snapshot = None
        self.unknown_cars = set()
        self.warnings = []
        self.declared_wet = None         # WeatherDeclaredWet as last seen (None: the sim doesn't send it)
        self.wetness = None

    # ---- session info ---------------------------------------------------
    def set_meta(self, meta: SessionMeta, player_idx=None):
        if self.meta and meta.key != self.meta.key:
            # safety net: the App normally starts a fresh Tracker per session
            self.finish_session("session_change")
            self.reset()
        first = self.meta is None
        self.meta = meta
        for idx, d in meta.drivers.items():
            car = self.cars.get(idx)
            if car is None:
                car = self.cars[idx] = CarState(idx=idx)
            car.number = str(d.get("CarNumber", idx))
            car.driver = d.get("UserName", "")          # changes on driver swaps
            car.team = d.get("TeamName", "") if d.get("TeamName") != car.driver else ""
            car.car = d.get("CarScreenName", "?")
            car.car_path = d.get("CarPath") or ""
            car.car_class = d.get("CarClassShortName") or car.car
            col = d.get("CarClassColor")
            car.class_color = f"#{int(col):06x}" if isinstance(col, int) else str(col or "")
            car.is_player = (idx == player_idx)
            if car.cfg_key is None:
                ccfg, key = self.cfg.lookup(d.get("CarScreenName"), d.get("CarPath"),
                                            d.get("CarScreenNameShort"))
                if ccfg is None:
                    self.unknown_cars.add(car.car)
                else:
                    car.cfg_key = key
                    car.fpl = car.fpl_cfg = car.fpl_base = parse_num(ccfg.get("fuel_per_lap"))
                    car.fill_rate = parse_num(ccfg.get("fill_rate_lps"))
                    self._set_tank(car, d, ccfg, meta, player_idx)
                    self._conditions(car)
        if first:
            self.log.write({"type": "meta", "track": meta.track, "track_path": meta.track_path,
                            "track_len_m": meta.track_len_m,
                            "session_num": meta.session_num, "session_type": meta.session_type,
                            "subsession_id": meta.subsession_id,
                            "config": self.cfg.defaults,
                            "unknown_cars": sorted(self.unknown_cars),
                            "cars": [self._car_meta(c) for c in self.cars.values()]})

    def update_config(self, cfg: Config):
        """A new config during the session (teamdash: edited on the dashboard).

        Cars that had no config get their fuel/lap and tank now; if the green flag has passed,
        their fuel is unknown until their next stop (as for a race joined late). Cars whose
        fuel/lap changed start again from the new number (what they learned is dropped).
        Changed defaults (reserve, fill rate, ...) apply from the next prediction."""
        self.cfg = cfg
        if self.meta is None:
            return
        player_idx = next((c.idx for c in self.cars.values() if c.is_player), None)
        for idx, car in self.cars.items():
            d = self.meta.drivers.get(idx)
            if d is None:
                continue
            ccfg, key = cfg.lookup(d.get("CarScreenName"), d.get("CarPath"), d.get("CarScreenNameShort"))
            if ccfg is None:
                continue                          # dropped from the config: keep what it had
            fpl = parse_num(ccfg.get("fuel_per_lap"))
            before = (car.cfg_key, car.fpl_cfg, car.tank, car.fill_rate)
            if car.cfg_key is None or fpl != car.fpl_cfg:
                car.fpl = car.fpl_cfg = car.fpl_base = fpl
                car.learned = False
            car.cfg_key = key
            car.fill_rate = parse_num(ccfg.get("fill_rate_lps"))
            self._set_tank(car, d, ccfg, self.meta, player_idx)
            self._conditions(car)                      # a new wet_fuel_factor (teamdash: measured on our car)
            assumed = self._assume_start_fuel(car)
            if (car.cfg_key, car.fpl_cfg, car.tank, car.fill_rate) != before:
                self.log.write({"type": "config_change", "t": r3(self.prev_t), "car": idx,
                                "new": before[0] is None, "fpl": car.fpl, "tank": r3(car.tank),
                                "fill_rate": car.fill_rate, "assumed_start_fuel": assumed})
        self.unknown_cars = {c.car for c in self.cars.values() if c.cfg_key is None}

    def _assume_start_fuel(self, car: CarState):
        """Fuel data that arrives after the green flag, for a car that hasn't stopped yet: start it
        as the green flag would have (full tank or start_fuel, minus the formation lap), less what
        it has burned since at the green-flag rate. Only when this tracker saw the start."""
        if (not self.race_started or self.joined_late or car.stops or car.fuel_base is not None
                or not car.tank or not car.fpl or car.progress is None or car.phase == "reset"):
            return None
        start = self.cfg.defaults.get("start_fuel", "full")
        base = car.tank if str(start).lower() == "full" else min(car.tank, float(start))
        form = float(self.cfg.defaults.get("formation_fuel_l") or 0)
        if not form:
            form = float(self.cfg.defaults.get("formation_fuel_laps") or 0) * car.fpl
        car.fuel_base = base - form
        car.fuel_used = car.fuel_used_vrs = max(0.0, car.progress) * car.fpl
        car.stint_full = str(start).lower() == "full"
        return r3(car.fuel_now)

    def wet_factor(self):
        """Fuel/lap on wet tyres in the wet, relative to the (dry) VRS value."""
        try:
            f = float(self.cfg.defaults.get("wet_fuel_factor") or 1.0)
        except (TypeError, ValueError):
            return 1.0
        return f if 0.3 <= f <= 2.0 else 1.0

    def _conditions(self, car: CarState):
        """A car's base fuel/lap for the conditions it runs in: VRS, x wet_fuel_factor on wet tyres in
        a session declared wet. A change between wets and slicks drops what it learned (that held for
        the other tyres); a new factor moves the fuel/lap of a car that hasn't learned one."""
        if car.fpl_cfg is None:
            return
        wet = bool(self.declared_wet) and car.compound >= 1
        base = round(car.fpl_cfg * self.wet_factor(), 4) if wet else car.fpl_cfg
        if wet == car.wet and base == car.fpl_base:
            return
        old = car.fpl
        if wet != car.wet:
            car.learned = False
        car.wet, car.fpl_base = wet, base
        if not car.learned:
            car.fpl = base
        if car.fpl != old and self.prev_t is not None:
            self.log.write({"type": "fpl_wet", "t": r3(self.prev_t), "car": car.idx, "wet": wet,
                            "from": old, "to": car.fpl})

    def _set_tank(self, car, d, ccfg, meta, player_idx):
        """Usable fuel = physical tank x this event's BoP fuel limit.
        Priority: usable_l from the config (e.g. the series' published BoP table)
                  > for your own car: exactly what iRacing reports for it
                  > tank_l from the config x the limit iRacing sends for that car."""
        pct = norm_pct(d.get("CarClassMaxFuelPct"))
        tank = parse_num(ccfg.get("tank_l"))
        source = "config"
        same_model_as_player = (meta.player_fuel_max_l and player_idx in meta.drivers and
                                meta.drivers[player_idx].get("CarScreenName") == d.get("CarScreenName"))
        if same_model_as_player:
            if tank and abs(tank - meta.player_fuel_max_l) > 1.0:
                self._warn(f"{car.car}: config says tank_l {tank:.0f} L, iRacing says "
                           f"{meta.player_fuel_max_l:.0f} L - using iRacing's value")
            tank, source = meta.player_fuel_max_l, "iracing"
        if car.is_player and meta.player_max_fuel_pct is not None:
            if pct is not None and abs(pct - meta.player_max_fuel_pct) > 0.005:
                self._warn(f"the fuel limit iRacing sends for your car's class ({pct:.0%}) differs from "
                           f"your car's own limit ({meta.player_max_fuel_pct:.0%}) - opponents' limits may "
                           f"be inaccurate; set usable_l per car in the config if you know them")
            pct = meta.player_max_fuel_pct
        car.tank_raw, car.max_fuel_pct = tank, (pct if pct is not None else 1.0)
        car.tank = tank * car.max_fuel_pct if tank else None
        usable = parse_num(ccfg.get("usable_l"))
        if usable:
            car.tank, source = usable, "override"
        car.tank_source = source

    def _warn(self, msg):
        if msg not in self.warnings:
            self.warnings.append(msg)
            self.log.write({"type": "warning", "msg": msg})

    def _car_meta(self, c):
        return {"car": c.idx, "number": c.number, "driver": c.driver, "team": c.team,
                "car_name": c.car, "car_path": c.car_path, "class": c.car_class, "class_color": c.class_color,
                "player": c.is_player, "fpl": c.fpl, "tank": r3(c.tank), "cfg_key": c.cfg_key,
                "tank_raw": r3(c.tank_raw), "max_fuel_pct": c.max_fuel_pct,
                "tank_source": c.tank_source}

    @property
    def is_race(self):
        return self.meta is not None and is_race_type(self.meta.session_type)

    @property
    def is_practice(self):
        return self.meta is not None and is_practice_type(self.meta.session_type)

    @property
    def active(self):
        return self.is_race or (self.is_practice and self.practice_enabled)

    # ---- fill rate --------------------------------------------------------
    def fill_rate(self, car=None):
        if car and car.fill_rate:
            return car.fill_rate
        if self.cfg.defaults.get("fill_rate_lps"):
            return float(self.cfg.defaults["fill_rate_lps"])
        if len(self.fill_samples) >= 10:
            return statistics.median(self.fill_samples)
        return float(self.cfg.defaults["fallback_fill_rate_lps"])

    # ---- main tick --------------------------------------------------------
    def tick(self, s: Snapshot):
        if self.meta is None or not self.active:
            return
        if self.prev_t is not None and s.t <= self.prev_t:
            if s.t < self.prev_t - 1.0:   # replay scrubbed backwards
                self.log.write({"type": "time_jump", "t": r3(s.t), "from": r3(self.prev_t)})
                self.prev_t = s.t
            return                       # no new telemetry frame
        dt = 0.0 if self.prev_t is None else s.t - self.prev_t
        self.prev_t = s.t
        self.last_snapshot = s

        caution = bool(s.session_flags & (FLAG_CAUTION | FLAG_CAUTION_WAVING))
        if caution != self.caution and self.race_started:
            self.log.write({"type": "caution", "t": r3(s.t), "on": caution})
        self.caution = caution
        if (s.declared_wet, s.track_wetness) != (self.declared_wet, self.wetness):
            if s.declared_wet is not None or s.track_wetness is not None:
                self.log.write({"type": "conditions", "t": r3(s.t), "declared_wet": s.declared_wet,
                                "wetness": s.track_wetness})
            wet_changed = s.declared_wet != self.declared_wet
            self.declared_wet, self.wetness = s.declared_wet, s.track_wetness
            if wet_changed:
                for car in self.cars.values():
                    self._conditions(car)

        if not self.race_started and s.session_state >= STATE_RACING:
            self.race_started = True
            # joined a race that is already running? then nobody's fuel is known
            # until they stop - never assume a full tank mid-race
            laps = [s.lap_completed[c.idx] for c in self.cars.values()
                    if c.idx < len(s.lap_completed) and s.lap_completed[c.idx] is not None]
            # in practice nobody's fuel is known: every run starts with what the driver chose
            self.joined_late = (bool(laps) and max(laps) >= 1) or self.is_practice
            self.log.write({"type": "green", "t": r3(s.t), "joined_late": self.joined_late,
                            "mode": "practice" if self.is_practice else "race"})
            for car in self.cars.values():
                if self.joined_late:
                    car.fuel_base = None
                    own = self._own_fuel(car, s)
                    if own is not None:
                        car.fuel_base, car.fuel_used, car.fuel_used_vrs = own, 0.0, 0.0
                    continue
                if car.tank:
                    start = self.cfg.defaults.get("start_fuel", "full")
                    base = car.tank if str(start).lower() == "full" else min(car.tank, float(start))
                    form = float(self.cfg.defaults.get("formation_fuel_l") or 0)
                    if not form and car.fpl:
                        form = float(self.cfg.defaults.get("formation_fuel_laps") or 0) * car.fpl
                    car.fuel_base = base - form
                    car.fuel_used = car.fuel_used_vrs = 0.0
                    car.stint_full = str(start).lower() == "full"
            self.green_t = s.t

        if s.session_state >= STATE_CHECKERED and not self.race_over and self.race_started:
            self.race_over = True
            self.log.write({"type": "checkered", "t": r3(s.t)})

        self._learn_fill_rate(s, dt)
        for car in self.cars.values():
            self._update_car(car, s, dt, caution)
        if self.race_started:
            self._update_finish(s)

    @staticmethod
    def _own_fuel(car, s):
        """Your car's fuel as the sim reads it; None outside the car (in the garage it reads 0)."""
        if (not car.is_player or s.player_fuel is None or not s.player_fuel > 0
                or car.idx >= len(s.surface) or s.surface[car.idx] == SURF_NOT_IN_WORLD):
            return None
        return float(s.player_fuel)

    def _learn_fill_rate(self, s, dt):
        pi = s.player_idx
        if pi is None or s.player_fuel is None or pi >= len(s.surface):
            return
        f = float(s.player_fuel)
        if (self.prev_player_fuel is not None and dt > 0
                and s.surface[pi] == SURF_IN_PIT_STALL):
            rate = (f - self.prev_player_fuel) / dt
            if 0.2 < rate < 20:
                self.fill_samples.append(rate)
        self.prev_player_fuel = f

    def _update_car(self, car: CarState, s: Snapshot, dt, caution):
        i = car.idx
        if i >= len(s.lap_completed):
            return
        surf, lc, pct = s.surface[i], s.lap_completed[i], s.lap_dist_pct[i]
        if surf == SURF_NOT_IN_WORLD or lc is None or lc < 0 or pct is None or pct < 0:
            if (self.race_started and not car.retired and car.last_seen_t is not None
                    and s.t - car.last_seen_t > 60):
                car.retired = True
                self.log.write({"type": "out", "t": r3(s.t), "car": car.idx, "progress": r3(car.progress)})
            return
        reappeared = car.last_seen_t is not None and s.t - car.last_seen_t > 2.0
        car.last_seen_t = s.t
        car.retired = False
        prog = lc + pct
        d = 0.0
        speed = None
        if car.progress is not None:
            d = prog - car.progress
            # the lap counter and lap fraction don't always flip in the same frame
            if d < -0.5:
                prog += 1.0
            elif d > 0.5 and pct > 0.9 and surf != SURF_IN_PIT_STALL:
                prog -= 1.0
            d = prog - car.progress
            if dt > 0:
                speed = d * self.meta.track_len_m / dt
        # a jump no car can drive (>15% of a lap in one frame) = tow / reset / garage
        teleported = car.progress is not None and dt < 1.0 and abs(d) > 0.15
        car.progress = prog
        if black_flag(s.car_flags, i):
            car.black_t = s.t
            if car.phase == "pit":
                car.penalty = True
        comp = s.tire_compound[i] if i < len(s.tire_compound) else -1
        if car.phase == "track" and comp is not None and comp != car.compound:
            car.compound = comp                # in the pits it's taken at the end of the stop
            self._conditions(car)
        if self.is_practice and self.race_started and (reappeared or teleported):
            self._reset_car(car, s, "garage" if reappeared else "tow_or_reset")
            return
        if car.phase == "reset":               # left the garage / reset into the pits:
            if not (bool(s.on_pit_road[i]) or surf == SURF_IN_PIT_STALL):
                car.phase = "track"            # don't count it as a pit stop
            return
        if car.fuel_base is None and car.phase == "track" and self.race_started:
            own = self._own_fuel(car, s)       # yours, whose start was missed: the sim knows it
            if own is not None:
                car.fuel_base, car.fuel_used, car.fuel_used_vrs = own, 0.0, 0.0
                car.stint_full = False

        # fuel burn
        if self.race_started and car.fuel_base is not None and car.fpl and 0 < d < 0.5:
            factor = float(self.cfg.defaults["caution_fuel_factor"]) if caution else 1.0
            car.fuel_used += d * car.fpl * factor
            car.fuel_used_vrs += d * (car.fpl_cfg or car.fpl) * factor

        if caution:
            car.lap_had_caution = True
        if car.phase != "track":
            car.lap_had_pit = True

        # lap completed
        if lc > car.last_lc:
            if (car.last_cross_t is not None and car.last_lc >= 0 and lc == car.last_lc + 1
                    and self.green_t is not None and car.last_cross_t >= self.green_t):
                lt = s.t - car.last_cross_t          # laps that started before the green don't count
                car.lap_times.append((lt, not car.lap_had_pit and not car.lap_had_caution))
            car.last_cross_t = s.t
            car.last_lc = lc
            car.lap_had_pit = car.phase != "track"
            car.lap_had_caution = caution
            if self.race_started and not self.race_over and car.phase == "track":
                self._predict(car, s, "lap")

        # pit state machine
        in_stall = surf == SURF_IN_PIT_STALL
        on_pit = bool(s.on_pit_road[i]) or in_stall
        if car.phase == "track":
            if in_stall and self.race_started and self.is_practice:
                # appeared straight in the pit box without driving down pit lane = tow/reset
                self._reset_car(car, s, "tow_or_reset")
                return
            if on_pit and self.race_started:
                car.phase = "pit"
                car.pit_entry_t = s.t
                car.stall_time = 0.0
                car.stop_prog = None
                car.stop_t = None
                car.fuel_at_stop = None
                car.caution_in_pit = caution
                car.compound_in = s.tire_compound[i] if i < len(s.tire_compound) else -1
                car.penalty = car.black_t is not None and s.t - car.black_t <= PENALTY_SEEN_S
        else:
            if car.stop_prog is None:          # caution only counts if out before the car stopped
                car.caution_in_pit = car.caution_in_pit or caution
            if in_stall and speed is not None and speed < STATIONARY_MPS:
                if car.stop_prog is None:
                    car.stop_prog = prog
                    car.stop_t = s.t
                    car.fuel_at_stop = car.fuel_now
                car.stall_time += dt
            if not on_pit:
                self._finish_pit(car, s)

    def _reset_car(self, car: CarState, s: Snapshot, reason):
        """Practice: the car came out of the garage or was reset. Its fuel is whatever
        the driver chose -> unknown (yours: read from the sim). Predictions made before
        this are never scored against a later stop."""
        car.phase = "reset"
        car.pending = []
        car.last_pred = None
        car.stop_prog = None
        car.fuel_used = car.fuel_used_vrs = 0.0
        car.fuel_base = self._own_fuel(car, s)
        car.lap_had_pit = True
        self.log.write({"type": "reset", "t": r3(s.t), "car": car.idx, "reason": reason,
                        "progress": r3(car.progress)})

    def _finish_pit(self, car: CarState, s: Snapshot):
        car.phase = "track"
        lane = s.t - car.pit_entry_t
        if car.stall_time < float(self.cfg.defaults["min_stop_s"]) or car.stop_prog is None:
            ev = {"type": "drive_through", "t": r3(s.t), "car": car.idx,
                  "progress": r3(car.progress), "lane_s": r3(lane)}
            if car.penalty:
                ev["penalty"] = True
                car.black_t = None                 # served
            car.penalty = False
            self.log.write(ev)
            return
        compound_out = s.tire_compound[car.idx] if car.idx < len(s.tire_compound) else -1
        tyres = car.compound_in is not None and car.compound_in >= 0 and compound_out >= 0 \
            and compound_out != car.compound_in            # changed for sure (same-compound changes don't show)
        rate = self.fill_rate(car)
        fill_time = max(0.0, car.stall_time - float(self.cfg.defaults["stall_overhead_s"]))
        before = car.fuel_at_stop
        added = full = None
        fpl_adjust = None
        stint = self._learn_from_stint(car, s)
        if stint:
            before = stint["fuel_before"]
        elif before is not None and car.fpl and car.fuel_used > 0 and before < -0.1 * car.fpl:
            # the car was still running on "negative" fuel, so it burns less than the
            # config says: scale its fuel/lap so this stint would just have fitted
            old = car.fpl
            car.fpl = round(old * max(0.8, car.fuel_base / car.fuel_used), 3)
            car.learned = True
            fpl_adjust = {"from": old, "to": car.fpl}
            self.log.write({"type": "fpl_adjust", "t": r3(s.t), "car": car.idx, **fpl_adjust})
        learned = None if stint else self._learn_fpl(car, fill_time, rate, tyres)
        if learned:
            before = learned["fuel_before"]
        if car.tank and before is None:
            # fuel level was unknown (we joined late): a mid-race stop fills the tank,
            # a final stop takes what is needed to finish (+1 lap)
            finish = self.car_finish(car)
            base = car.tank
            if finish is not None and car.fpl:
                need = (finish - car.stop_prog + 1.0) * car.fpl
                if need < car.tank * 0.95:
                    base = need
            car.fuel_base, car.fuel_used, car.fuel_used_vrs = base, 0.0, 0.0
            full = base >= car.tank - 0.5
            car.stint_full = bool(full)
        elif car.tank:
            before = max(0.0, before)
            room = max(0.0, car.tank - before)
            possible = fill_time * rate
            full = possible >= room - 0.5
            car.stint_full = bool(full)
            finish = self.car_finish(car)
            if finish is not None and car.fpl:
                # nobody fills more than they need to finish (+2 laps); stops longer than
                # that were set by tyres / repairs, not by fuel
                need = (finish - car.stop_prog + 2.0) * car.fpl - before
                room = min(room, max(0.0, need))
            added = min(room, possible)
            car.fuel_base = before + added
            car.fuel_used = car.fuel_used_vrs = 0.0
        stop = {"type": "stop", "t": r3(car.stop_t), "car": car.idx,
                "progress": r3(car.stop_prog), "lap": lap_label(car.stop_prog),
                "stall_s": r3(car.stall_time), "lane_s": r3(lane),
                "fuel_before_est": r3(car.fuel_at_stop), "fuel_added_est": r3(added), "full": full,
                "fill_rate": r3(rate), "caution": car.caution_in_pit, "fpl_adjust": fpl_adjust, "fpl_learn": learned, "fpl_stint": stint,
                "compound_in": car.compound_in, "compound_out": compound_out}
        if car.is_player and s.player_fuel is not None:
            stop["fuel_after_true"] = r3(s.player_fuel)
        if car.penalty:
            stop["penalty"] = True
        stop["kind"] = stop_kind(stop, car.fpl, car.tank, self.car_finish(car), self.cfg.defaults)
        car.pit_pct = car.stop_prog % 1.0
        self.global_pit_pcts.append(car.pit_pct)
        # score this stint's predictions right away (for the live view)
        stop["eval"] = live_eval(car.pending, stop)
        car.stops.append(stop)
        self.recent_stops.append(stop)
        self.log.write(stop)
        car.pending = []
        if car.penalty:
            car.black_t = None                     # served: that flag says nothing about the next stop
        car.penalty = False
        if compound_out is not None and compound_out != car.compound:
            car.compound = compound_out            # wets <-> slicks: what it learned is for the old tyres
            self._conditions(car)
        if not self.race_over:
            self._predict(car, s, "stop")

    def _learn_from_stint(self, car: CarState, s):
        """Measure this car's real fuel use from the stint it just finished.

        Works when the stint started from a full tank and ended in a normal fuel stop
        (not early, not a penalty / repair, not the final splash): the car then came in
        with about reserve_laps of fuel left, so
            real fuel/lap = (fuel at stint start - reserve) / laps driven.
        Only used when it differs more than learn_threshold (3%) from the car's base (VRS, wet
        tyres in the wet: x wet_fuel_factor) - that catches damaged cars (more drag), fuel savers
        and wrong VRS numbers, without adding noise to normal cars. Re-measured every stint, so
        damage later in the race is picked up too.
        On a real 3h race this cut the error of fuel-stop predictions from 1.18 to 0.82 laps.
        Upwards only when the car came in on its last laps by our estimate: in the wet race at
        Monza (2026-12-19) cars that stopped early (a swap, tyres) with 5 laps of fuel left by the
        estimate were taken for empty, and "learned" +12 %, the wrong way."""
        d = self.cfg.defaults
        base_fpl = car.fpl_base or car.fpl_cfg or car.fpl
        if car.penalty or not (car.stint_full and base_fpl and car.fpl and car.tank and car.fuel_base
                               and car.fuel_used > 0 and car.fuel_at_stop is not None):
            return None
        if not (float(d["short_stop_s"]) <= car.stall_time <= float(d["long_stop_s"])):
            return None
        if car.fuel_at_stop > float(d["early_fuel_frac"]) * car.tank:
            return None                                   # early stop: strategy, not fuel
        finish = self.car_finish(car)
        if finish is not None and (finish - car.stop_prog) * car.fpl < car.tank:
            return None                                   # final stop: may be a splash, not empty
        eff_laps = car.fuel_used / car.fpl               # caution-weighted laps this stint
        if eff_laps < 10:
            return None
        reserve = float(d["reserve_laps"]) * base_fpl
        observed = (car.fuel_base - reserve) / eff_laps
        ratio = observed / base_fpl - 1.0
        if ratio > 0 and (ratio > LEARN_UP_MAX or car.fuel_at_stop > LEARN_UP_LAPS * base_fpl):
            return None                                   # came in with fuel to spare: not empty
        lim = float(d["learn_clamp"])
        if abs(ratio) > float(d.get("learn_threshold", 0.03)):
            new = min(base_fpl * (1 + lim), max(base_fpl * (1 - lim), observed))
        else:
            new = base_fpl
        out = {"from": car.fpl, "observed": r3(observed), "vs_vrs": r3(ratio), "to": r3(new),
               "fuel_before": r3(reserve)}
        self.log.write({"type": "fpl_stint", "t": r3(s.t), "car": car.idx, **out})
        car.fpl = round(new, 4)
        car.learned = abs(car.fpl - base_fpl) > 1e-9
        return out

    def _learn_fpl(self, car: CarState, fill_time, rate, tyres=False):
        """If this stop was refuel-limited and the car must have filled to full,
        the fuel added tells us what it had left -> its real fuel per lap.
        A measurement more than LEARN_UP_MAX off the car's base is no fuel: at Monza (2026-12-19)
        stops of 28-41 s gave 6-8 L/lap for cars of 3.5-3.7 (tyres and swaps set their length).
        Upwards only when the car came in on its last laps by our estimate, as _learn_from_stint."""
        d = self.cfg.defaults
        if car.penalty or not (car.tank and car.fpl and car.fuel_base and car.fuel_used > 0):
            return None
        if car.stall_time < float(d["tire_change_s"]) + float(d["stall_overhead_s"]) + 1.0:
            return None                      # tyres (or anything else) may have set the stop length
        finish = self.car_finish(car)
        if finish is None or (finish - car.stop_prog) * car.fpl < car.tank * 0.95:
            return None                      # a final stint: they may not have filled to full
        if tyres:                            # new tyres for sure (another compound): not all of it was fuel
            fill_time = max(0.0, fill_time - float(d["tire_change_s"]))
        added = fill_time * rate
        before_true = car.tank - added
        if before_true < -0.05 * car.tank:
            return None                      # inconsistent (fill rate wrong?) -> don't learn
        before_true = max(0.0, before_true)
        used_true = car.fuel_base - before_true
        eff_laps = car.fuel_used / car.fpl  # caution-weighted laps driven this stint
        if eff_laps < 5 or used_true <= 0:
            return None
        observed = used_true / eff_laps
        base = car.fpl_base or car.fpl_cfg or car.fpl
        if abs(observed / base - 1.0) > LEARN_UP_MAX:
            return None                      # not a fuel measurement
        if observed > base and car.fuel_at_stop is not None and car.fuel_at_stop > LEARN_UP_LAPS * base:
            return None                      # up only when it came in on its last laps by our estimate:
                                             # new tyres of the same kind don't show, and come after the fuel
        w = float(d["learn_weight"])
        new = (1 - w) * car.fpl + w * observed
        lim = float(d["learn_clamp"])
        new = min(base * (1 + lim), max(base * (1 - lim), new))
        out = {"from": car.fpl, "observed": r3(observed), "to": r3(new), "fuel_before": r3(before_true)}
        self.log.write({"type": "fpl_learn", "t": r3(self.prev_t), "car": car.idx, **out})
        car.fpl = round(new, 4)
        car.learned = abs(car.fpl - base) > 1e-9
        return out

    # ---- race end estimate -------------------------------------------------
    def _update_finish(self, s: Snapshot):
        active = [c for c in self.cars.values() if c.progress is not None and not c.retired]
        if not active:
            return
        leader = max(active, key=lambda c: c.progress)
        self.leader_idx = leader.idx
        lavg = leader.avg_lap()
        lf = None
        if s.laps_remain is not None and 0 <= s.laps_remain < LAPS_UNLIMITED:
            lf = leader.last_lc + int(s.laps_remain)
        if (s.time_remain is not None and 0 <= s.time_remain < TIME_UNLIMITED_ABOVE and lavg):
            tf = math.ceil(leader.progress + s.time_remain / lavg)
            lf = tf if lf is None else min(lf, tf)
        self.leader_finish = lf
        self.time_to_finish = (lf - leader.progress) * lavg if (lf is not None and lavg) else None

    def car_finish(self, car: CarState):
        if self.leader_finish is None or self.is_practice:
            return None                 # practice: no "finish", predictions are purely fuel-limited
        if car.idx == self.leader_idx:
            return float(self.leader_finish)
        lead = self.cars.get(self.leader_idx)
        avg = car.avg_lap() or (lead.avg_lap() if lead else None)
        if not avg or self.time_to_finish is None:
            return None
        return float(min(self.leader_finish, math.ceil(car.progress + self.time_to_finish / avg)))

    # ---- prediction --------------------------------------------------------
    def pit_pct_for(self, car):
        if car.pit_pct is not None:
            return car.pit_pct
        if self.global_pit_pcts:
            return statistics.median(self.global_pit_pcts)
        return None

    @staticmethod
    def _next_entry(progress, pit_pct):
        """The next time the car passes its pit box (or now, if that isn't known yet)."""
        return snap_up(progress, pit_pct) if pit_pct is not None else progress

    def _predict(self, car: CarState, s: Snapshot, reason):
        p = {"type": "pred", "t": r3(s.t), "car": car.idx, "reason": reason,
             "progress": r3(car.progress), "lap": lap_label(car.progress),
             "caution": self.caution, "stint": len(car.stops)}
        fuel = car.fuel_now
        if not car.fpl:
            p["status"] = "no_fuel_data"
        elif fuel is None:
            p["status"] = "fuel_unknown"      # joined late: known after this car's first stop
        else:
            fpl = car.fpl
            reserve = float(self.cfg.defaults["reserve_laps"])
            pit_pct = self.pit_pct_for(car)
            p["fuel_est"] = r3(fuel)
            p["fpl"] = fpl
            if car.is_player and s.player_fuel is not None:
                p["fuel_true"] = r3(s.player_fuel)
            if car.wet:
                p["wet"] = True
            latest = snap_down(car.progress + max(0.0, fuel / fpl - reserve), pit_pct)
            # no pit entry left within its fuel (by our estimate): the next one it gets to
            latest = max(latest, self._next_entry(car.progress, pit_pct))
            if fuel < 0:
                # still going on "negative" fuel: it burns less than we think. Shown as overdue
                # rather than "box now" lap after lap (wet Monza, 2026-12-19: up to 8 laps)
                p["overdue"] = r3(-fuel / fpl)
            finish = self.car_finish(car)
            p["finish"] = finish
            if finish is not None and fuel - reserve * fpl >= (finish - car.progress) * fpl:
                p["status"] = "no_stop"
            else:
                earliest = None
                if finish is not None and car.tank:
                    need = (finish - car.progress + reserve) * fpl - fuel
                    n_stops = max(1, math.ceil(need / car.tank))
                    e_raw = finish - n_stops * car.tank / fpl + reserve
                    earliest = min(max(car.progress, snap_up(e_raw, pit_pct)), latest)
                    p["stops_needed"] = n_stops
                point = latest
                if (earliest is not None and p.get("stops_needed") == 1 and latest - earliest > 1.0
                        and str(self.cfg.defaults.get("final_stop_guess", "middle")) == "middle"):
                    # last stop of the race: teams use the whole window (driver swaps, traffic,
                    # splash late or early). In a real race the middle of the window was twice
                    # as accurate as "as late as possible".
                    point = max(earliest, snap_down((earliest + latest) / 2.0 + 0.5, pit_pct))
                p.update(status="stop", point=r3(point), latest=r3(latest),
                         earliest=r3(earliest), laps_to_stop=r3(point - car.progress))
                if car.fpl_cfg and abs(car.fpl - car.fpl_cfg) > 1e-6:
                    # shadow: what plain VRS would have predicted, scored side by side in the report
                    fv = car.fuel_base - car.fuel_used_vrs
                    lv = max(self._next_entry(car.progress, pit_pct),
                             snap_down(car.progress + max(0.0, fv / car.fpl_cfg - reserve), pit_pct))
                    p["point_vrs"] = r3(lv if point == latest else point + (lv - latest))
                else:
                    p["point_vrs"] = r3(point)
        car.last_pred = p
        car.pending.append(p)
        self.log.write(p)
        return p

    # ---- end ---------------------------------------------------------------
    def finish_session(self, reason="end"):
        if not self.cars or not self.race_started:
            return
        self.log.write({"type": "end", "reason": reason,
                        "t": r3(self.prev_t),
                        "final": {str(c.idx): r3(c.progress) for c in self.cars.values()
                                  if c.progress is not None}})


# ---------------------------------------------------------------------------
# evaluation (shared by the live view and analyze.py)
# ---------------------------------------------------------------------------
HORIZON_BUCKETS = [(0, 2, "0-2 laps out"), (2, 5, "2-5 laps out"), (5, 10, "5-10 laps out"),
                   (10, 20, "10-20 laps out"), (20, 1e9, "20+ laps out")]


def bucket_of(h):
    for lo, hi, name in HORIZON_BUCKETS:
        if lo <= h < hi:
            return name
    return HORIZON_BUCKETS[0][2]


def live_eval(preds, stop):
    """Errors of the predictions made N laps before a stop (for the live view)."""
    actual = stop["progress"]
    scored = [(actual - p["progress"], p) for p in preds
              if p.get("status") in ("stop", "no_stop") and p["progress"] <= actual]
    out = {}
    if scored:
        h, p = max(scored, key=lambda x: x[0])
        out["stint_start"] = _err(p, actual, h)
    for n in (10, 5, 1):
        cands = [(h, p) for h, p in scored if h >= n]
        if cands:
            h, p = min(cands, key=lambda x: x[0])
            out[f"{n}_laps"] = _err(p, actual, h)
    return out


def _err(p, actual, horizon):
    if p.get("status") == "no_stop":
        return {"horizon": r3(horizon), "err": None, "note": "predicted no stop"}
    return {"horizon": r3(horizon), "err": r3(p["point"] - actual),
            "in_window": (p.get("earliest") is None or p["earliest"] - 0.02 <= actual)
                         and actual <= p["latest"] + 0.02}


STOP_KINDS = {
    "fuel": "fuel stop",
    "final": "final stop",
    "early": "early stop",
    "short": "short stop",
    "incident": "incident / repair",
    "penalty": "penalty",
}


def stop_kind(stop, fpl, tank, finish, d=None):
    """fuel     - a refuelling stop the fuel model should predict
       final    - the last stop: fuel to the finish, timing is a strategy choice (judge the window)
       early    - stopped with more than early_fuel_frac of the tank still in it: strategy or damage
       short    - stationary < short_stop_s: penalty, splash, quick repair - not predictable
       incident - opening laps or stationary > long_stop_s: damage, repairs, garage
       penalty  - served a black flag (CarIdxSessionFlags): not predictable"""
    d = d or DEFAULTS
    if stop.get("penalty"):
        return "penalty"
    if stop.get("lap", 99) <= 3 or stop["stall_s"] > float(d.get("long_stop_s", 100)):
        return "incident"
    if stop["stall_s"] < float(d.get("short_stop_s", 15)):
        return "short"
    if finish and fpl and tank and (finish - stop["progress"]) * fpl < tank:
        return "final"
    left = stop.get("fuel_before_est")
    if left is not None and tank and left > float(d.get("early_fuel_frac", 0.25)) * tank:
        return "early"
    return "fuel"


def evaluate(events):
    """Turn a list of logged events into one scored row per prediction."""
    preds, stops, final, resets = {}, {}, {}, {}
    meta = next((e for e in events if e["type"] == "meta"), {})
    mcars = {c["car"]: c for c in meta.get("cars", [])}
    defaults = {**DEFAULTS, **(meta.get("config") or {})}
    for e in events:
        if e["type"] == "reset":
            resets.setdefault(e["car"], []).append(e["t"])
        elif e["type"] == "pred":
            preds.setdefault(e["car"], []).append(e)
            final[e["car"]] = max(final.get(e["car"], 0), e["progress"])
        elif e["type"] == "stop":
            stops.setdefault(e["car"], []).append(e)
        elif e["type"] == "end":
            for k, v in e.get("final", {}).items():
                if v is not None:
                    final[int(k)] = v
    race_end = math.ceil(max(final.values())) if final else None
    for car, sl in stops.items():      # older logs have no stop kind: classify afterwards
        for x in sl:
            if "kind" not in x:
                c = mcars.get(car, {})
                x["kind"] = stop_kind(x, c.get("fpl"), c.get("tank"), race_end, defaults)
    rows = []
    for car, plist in preds.items():
        st = sorted(stops.get(car, []), key=lambda x: x["t"])
        rs = resets.get(car, [])
        for p in plist:
            if p.get("status") not in ("stop", "no_stop"):
                continue
            nxt = next((x for x in st if x["t"] >= p["t"] - 1e-6), None)
            nreset = next((t for t in rs if t > p["t"]), None)
            if nreset is not None and (nxt is None or nreset < nxt["t"]):
                rows.append({"car": car, "t": p["t"], "progress": p["progress"],
                             "status": p["status"], "point": p.get("point"),
                             "earliest": p.get("earliest"), "latest": p.get("latest"),
                             "fuel_est": p.get("fuel_est"), "fuel_true": p.get("fuel_true"),
                             "actual": None, "err": None, "horizon": None, "in_window": None,
                             "stop_caution": None, "pred_caution": p.get("caution", False),
                             "outcome": "reset_before_stop"})
                continue
            row = {"car": car, "t": p["t"], "progress": p["progress"], "status": p["status"],
                   "point": p.get("point"), "earliest": p.get("earliest"),
                   "latest": p.get("latest"), "pred_caution": p.get("caution", False), "wet": bool(p.get("wet")),
                   "fuel_est": p.get("fuel_est"), "fuel_true": p.get("fuel_true"),
                   "actual": None, "err": None, "horizon": None, "in_window": None,
                   "stop_caution": None}
            if nxt:
                row["kind"] = nxt.get("kind", "fuel")
                row["actual"] = nxt["progress"]
                row["horizon"] = r3(nxt["progress"] - p["progress"])
                row["stop_caution"] = nxt.get("caution", False)
                if p["status"] == "stop":
                    row["err"] = r3(p["point"] - nxt["progress"])
                    if p.get("point_vrs") is not None:
                        row["err_vrs"] = r3(p["point_vrs"] - nxt["progress"])
                    row["in_window"] = ((p.get("earliest") is None
                                         or p["earliest"] - 0.02 <= nxt["progress"])
                                        and nxt["progress"] <= p["latest"] + 0.02)
                    row["outcome"] = "stopped"
                else:
                    row["outcome"] = "unexpected_stop"
            else:
                fin = final.get(car)
                if p["status"] == "no_stop":
                    row["outcome"] = "no_stop_ok"
                elif fin is not None and fin >= p["point"]:
                    row["outcome"] = "stop_not_happened"   # car ran past predicted stop
                    row["err"] = None
                else:
                    row["outcome"] = "untested"            # race/car ended first
            rows.append(row)
    return rows


def summarize(rows, kinds=("fuel",)):
    """Accuracy over green-flag stops of the given kinds (default: fuel stops only -
    caution stops, final-stop timing, penalties and repairs are strategy or bad luck)."""
    scored = [r for r in rows if r["err"] is not None and not r["stop_caution"]
              and r.get("kind", "fuel") in kinds]
    out = {"n": len(scored)}
    if scored:
        errs = [r["err"] for r in scored]
        out["mae"] = statistics.mean(abs(e) for e in errs)
        out["bias"] = statistics.mean(errs)
        out["exact_lap"] = sum(abs(e) < 0.5 for e in errs) / len(errs)
        out["within_1"] = sum(abs(e) < 1.5 for e in errs) / len(errs)
        out["in_window"] = sum(bool(r["in_window"]) for r in scored) / len(scored)
    out["unexpected_stops"] = sum(r.get("outcome") == "unexpected_stop" for r in rows)
    out["missed"] = sum(r.get("outcome") == "stop_not_happened" for r in rows)
    return out
