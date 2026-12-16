"""Fake multiclass race to test the opponents' pit-stop predictor without iRacing.

    uv run simulate_field.py             # runs the race through a FieldWatcher into a hub, prints the accuracy

From pitpredict's simulate.py. The fake exposes the same ``ir['VarName']`` interface as
pyirsdk. Cars deliberately deviate from the config: some burn less/more fuel than the "VRS" number, some
stop early, some stretch, there is a caution, tyre stops, a splash at the end,
a retirement and a car missing from the config.
"""
from __future__ import annotations

import random

from pitcore import (FLAG_CAUTION, STATE_RACING, SURF_APPROACHING_PITS, SURF_IN_PIT_STALL,
                     SURF_NOT_IN_WORLD, SURF_ON_TRACK)

TRACK_M = 5000.0
PIT_ENTRY, PIT_EXIT = 0.94, 0.06
PIT_SPEED = 22.0
FILL_RATE = 2.6            # true fill rate in L/s (config doesn't know it -> learned from player)
TIRE_TIME = 22.0
RACE_S = 110 * 60
CAUTION = (3000, 3330)

CARS = [  # name, class, color, VRS fpl, tank, lap s, true fpl factor, strategy
    ("Porsche 911 GT3 R (992)", "GT3", 0xffda59, 3.10, 100, 101.0, 1.00, "late"),    # player
    ("Porsche 911 GT3 R (992)", "GT3", 0xffda59, 3.10, 100, 100.6, 1.02, "late"),
    ("BMW M4 GT3", "GT3", 0xffda59, 3.25, 100, 101.2, 0.94, "late"),                 # fuel saver
    ("BMW M4 GT3", "GT3", 0xffda59, 3.25, 100, 100.9, 1.00, "early2"),
    ("Porsche 911 GT3 R (992)", "GT3", 0xffda59, 3.10, 100, 102.0, 1.00, "caution"),
    ("Porsche 911 GT3 R (992)", "GT3", 0xffda59, 3.10, 100, 101.6, 1.04, "late"),    # thirsty
    ("BMW M4 GT3", "GT3", 0xffda59, 3.25, 100, 101.8, 1.00, "retire"),
    ("Aston Martin Vantage GT4", "GT4", 0x33ceff, 2.30, 80, 110.5, 1.00, "late"),
    ("Aston Martin Vantage GT4", "GT4", 0x33ceff, 2.30, 80, 111.0, 0.97, "late"),
    ("Aston Martin Vantage GT4", "GT4", 0x33ceff, 2.30, 80, 110.8, 1.00, "early2"),
    ("Mercedes-AMG GT4", "GT4", 0x33ceff, 2.40, 80, 110.2, 1.00, "late"),            # not in config
]
BMW_MAX_FUEL_PCT = 0.95


class SimCar:
    def __init__(self, idx, spec, rng):
        (self.name, self.cls, self.color, self.vrs_fpl, tank, self.lap_s,
         fac, self.strategy) = spec
        self.idx = idx
        self.tank = tank * (BMW_MAX_FUEL_PCT if "BMW" in self.name else 1.0)
        self.fpl = self.vrs_fpl * fac
        self.fuel = self.tank
        self.progress = -0.004 * idx
        self.stall_pct = 0.955 + 0.003 * idx
        self.state = "track"          # track | lane_in | stall | lane_out | done | gone
        self.stall_left = 0.0
        self.plan_pit = False
        self.add_fuel = 0.0
        self.rng = rng
        self.finished = False
        self.lap_noise = 1.0

    @property
    def pct(self):
        return self.progress % 1.0

    @property
    def lc(self):
        import math
        return math.floor(self.progress)


PRE_SESSIONS = [("Practice", 240.0), ("Qualify", 240.0)]   # before the race (sessions 0, 1)


class FakeIR:
    def __init__(self, seed=7, subsession=12345, with_practice=True, practice_session=False):
        self.rng = random.Random(seed)
        self.practice_session = practice_session   # session 2 is a long practice with resets
        self.subsession = subsession
        self.pre_left = [list(x) for x in PRE_SESSIONS] if with_practice else []
        self.pre_t = 0.0
        self.t = 0.0
        self.green_t = 30.0
        self.cars = [SimCar(i + 1, spec, self.rng) for i, spec in enumerate(CARS)]
        self.player = 1
        self.state = 3
        self.checkered = False
        self.leader_done_lap = None
        self.done = False

    # ---- pyirsdk-like API -------------------------------------------------
    def __getitem__(self, key):
        n = 64
        if key == "WeekendInfo":
            return {"TrackDisplayName": "Sim Raceway", "TrackConfigName": "GP", "TrackName": "simraceway gp",
                    "TrackLength": "5.00 km",
                    "SubSessionID": self.subsession}
        if key == "SessionInfo":
            return {"Sessions": [{"SessionNum": 0, "SessionType": "Practice"},
                                 {"SessionNum": 1, "SessionType": "Lone Qualify"},
                                 {"SessionNum": 2,
                                  "SessionType": "Practice" if self.practice_session else "Race"}]}
        if key == "DriverInfo":
            drivers = [{"CarIdx": 0, "UserName": "Pace Car", "CarIsPaceCar": 1, "IsSpectator": 0,
                        "CarScreenName": "Safety Car", "CarNumber": "0"}]
            for c in self.cars:
                drivers.append({
                    "CarIdx": c.idx, "UserName": f"Driver {c.idx}", "TeamName": f"Team {chr(64 + c.idx)}",
                    "CarNumber": str(10 + c.idx), "CarScreenName": c.name, "CarPath": c.name.lower().replace(" ", ""),
                    "CarClassShortName": c.cls, "CarClassColor": c.color,
                    "CarClassMaxFuelPct": f"{BMW_MAX_FUEL_PCT if 'BMW' in c.name else 1.0:.3f} %",
                    "CarIsPaceCar": 0, "IsSpectator": 0})
            me = self.cars[self.player - 1]
            return {"Drivers": drivers, "DriverCarIdx": self.player,
                    "DriverCarFuelMaxLtr": f"{100.0 if 'Porsche' in me.name else me.tank:.3f}",
                    "DriverCarMaxFuelPct": "1.000 %"}
        arr = lambda default: [default] * n
        if key == "SessionTime":
            return self.pre_t if self.pre_left else self.t
        if key == "SessionNum":
            return len(PRE_SESSIONS) - len(self.pre_left) if self.pre_left else 2
        if key == "SessionState":
            return STATE_RACING if self.pre_left else self.state
        if key == "SessionFlags":
            return FLAG_CAUTION if self.caution else 0
        if key == "SessionTimeRemain":
            return max(0.0, RACE_S - (self.t - self.green_t)) if self.t >= self.green_t else float(RACE_S)
        if key == "SessionLapsRemainEx":
            return 32767
        if key == "PlayerCarIdx":
            return self.player
        if key == "FuelLevel":
            return self.cars[self.player - 1].fuel
        out = None
        if key == "CarIdxLapCompleted":
            out = arr(-1)
            for c in self.cars:
                if c.state != "gone":
                    out[c.idx] = c.lc
        elif key == "CarIdxLapDistPct":
            out = arr(-1.0)
            for c in self.cars:
                if c.state != "gone":
                    out[c.idx] = c.pct
        elif key == "CarIdxTrackSurface":
            out = arr(SURF_NOT_IN_WORLD)
            for c in self.cars:
                if c.state == "gone":
                    continue
                if c.state == "stall":
                    out[c.idx] = SURF_IN_PIT_STALL
                elif c.plan_pit and c.state == "track" and 0.90 <= c.pct < PIT_ENTRY:
                    out[c.idx] = SURF_APPROACHING_PITS
                else:
                    out[c.idx] = SURF_ON_TRACK
        elif key == "CarIdxOnPitRoad":
            out = arr(False)
            for c in self.cars:
                out[c.idx] = c.state in ("lane_in", "stall", "lane_out")
        elif key in ("CarIdxPosition", "CarIdxClassPosition"):
            out = arr(0)
            order = sorted([c for c in self.cars if c.state != "gone"], key=lambda c: -c.progress)
            for p, c in enumerate(order, 1):
                out[c.idx] = p
        elif key == "CarIdxTireCompound":
            out = arr(0)
        return out

    def freeze_var_buffer_latest(self):
        pass

    def unfreeze_var_buffer_latest(self):
        pass

    # ---- simulation ---------------------------------------------------------
    @property
    def caution(self):
        return CAUTION[0] <= self.t - self.green_t < CAUTION[1]

    def time_left(self):
        return RACE_S - (self.t - self.green_t)

    def step(self, dt):
        if self.pre_left:                       # practice / qualifying: just let the clock run
            self.pre_t += dt
            for c in self.cars:
                c.progress += 0.0003            # cars roll around; laps pile up
            if self.pre_t >= self.pre_left[0][1]:
                self.pre_left.pop(0)
                self.pre_t = 0.0
                if not self.pre_left:
                    for c in self.cars:          # back on the grid for the race
                        c.progress = -0.004 * c.idx
            return
        self.t += dt
        if self.state == 3 and self.t >= self.green_t:
            self.state = 4
        if self.state < 4:
            return
        caution = self.caution
        for c in self.cars:
            if c.state == "gone" and self.practice_session and c.strategy == "retire" \
                    and self.t - self.green_t >= 3000:               # back out of the garage
                c.strategy = "late"
                c.progress = c.lc + c.stall_pct
                c.fuel = c.target_fuel = 40.0                         # driver chose 40 L
                c.state, c.stall_left = "stall", 3.0
                continue
            if c.state in ("gone", "done"):
                continue
            if c.strategy == "retire" and self.t - self.green_t > 2600:
                if not self.practice_session:
                    c.state = "gone"
                    continue
                if c.state != "gone" and self.t - self.green_t < 3000:   # into the garage...
                    c.state = "gone"
                    continue
            if self.practice_session and c.idx == 9 and not getattr(c, "towed", False) \
                    and self.t - self.green_t > 2000 and 0.4 < c.pct < 0.6:  # tow back to the pits
                c.towed = True
                c.progress = c.lc + c.stall_pct
                c.target_fuel = c.fuel
                c.state, c.stall_left = "stall", 8.0
                continue
            before = c.progress
            if c.state == "track":
                v = TRACK_M / (c.lap_s * c.lap_noise) * (0.6 if caution else 1.0)
            elif c.state == "stall":
                v = 0.0
                c.stall_left -= dt
                c.fuel = min(c.tank, c.fuel + FILL_RATE * dt) if c.fuel < c.target_fuel else c.fuel
                if c.stall_left <= 0:
                    c.fuel = c.target_fuel
                    c.state = "lane_out"
            else:
                v = PIT_SPEED
            c.progress += v * dt / TRACK_M
            burn = c.fpl * (v * dt / TRACK_M) * (0.6 if caution else 1.0)
            c.fuel = max(0.0, c.fuel - burn)
            p0, p1 = before % 1.0, c.progress % 1.0
            crossed = lambda x: (p0 < x <= p1) or (p1 < p0 and (x > p0 or x <= p1))
            # new lap
            if int(c.progress // 1) > int(before // 1):
                c.lap_noise = 1.0 + self.rng.gauss(0, 0.004)
                if self.checkered or (self.time_left() <= 0 and c is self.leader()):
                    if not self.checkered:
                        self.checkered = True
                        self.state = 5
                    c.state, c.finished = "done", True
                    continue
            # decide to pit at the 0.85 mark
            if c.state == "track" and crossed(0.85) and not self.checkered:
                self.decide(c, caution)
            if c.state == "track" and c.plan_pit and crossed(PIT_ENTRY):
                c.state = "lane_in"
            elif c.state == "lane_in" and crossed(c.stall_pct):
                c.progress = c.lc + c.stall_pct if c.pct >= c.stall_pct else c.progress
                c.state = "stall"
                c.plan_pit = False
                need = self.fuel_to_finish(c)
                c.target_fuel = min(c.tank, max(c.fuel, need + c.fpl * 1.0)) if need is not None else c.tank
                fuel_time = (c.target_fuel - c.fuel) / FILL_RATE
                tires = self.rng.random() < 0.6
                c.stall_left = 1.0 + max(fuel_time, TIRE_TIME if tires else 0.0) + self.rng.uniform(0, 0.6)
            elif c.state == "lane_out" and crossed(PIT_EXIT):
                c.state = "track"
        if self.checkered and all(c.state in ("done", "gone") for c in self.cars):
            self.state = 6
            self.done = True
        if self.t - self.green_t > RACE_S + 600:
            self.done = True

    def leader(self):
        return max((c for c in self.cars if c.state != "gone"), key=lambda c: c.progress)

    def fuel_to_finish(self, c):
        laps_left = self.time_left() / c.lap_s + 1.0
        need = laps_left * c.fpl
        return need if need < c.tank else None

    def decide(self, c, caution):
        laps_fuel = c.fuel / c.fpl
        laps_left_race = self.time_left() / c.lap_s + 1
        if laps_fuel >= laps_left_race + 0.3:
            return
        if c.strategy == "caution" and caution and c.fuel < 0.55 * c.tank:
            c.plan_pit = True
            return
        margin = 2.3 if c.strategy == "early2" else 0.25
        # pit now if the fuel won't cover another lap to the box (+ margin)
        if laps_fuel < 1.0 + margin + 0.12:
            c.plan_pit = True


# The fuel data for the fake race (pitcore's format). The fake race has no formation lap and its
# teams always stop as late as possible. The Mercedes is left out on purpose.
CONFIG = {
    "defaults": {"reserve_laps": 0.2, "formation_fuel_laps": 0, "final_stop_guess": "latest",
                 "fill_rate_lps": 2.6},
    "cars": {
        "Porsche 911 GT3 R (992)": {"fuel_per_lap": 3.10, "tank_l": 100},
        "BMW M4 GT3": {"fuel_per_lap": 3.25, "tank_l": 100},
        "Aston Martin Vantage GT4": {"fuel_per_lap": 2.30, "tank_l": 80},
    }}


def sim_clock(ir):
    """A clock that runs forward through practice, qualifying and the race (each starts SessionTime at 0)."""
    return ir.pre_t + ir.t + 1e6 * (len(PRE_SESSIONS) - len(ir.pre_left))


def run(watchers, seed=7, practice=False, dt=0.1, on_step=None):
    """Play the fake race. watchers: [(FieldWatcher, driving, send)]; send(msgs) takes its messages."""
    ir = FakeIR(seed, practice_session=practice)
    while not ir.done:
        ir.step(dt)
        now = sim_clock(ir)
        for w, driving, send in watchers:
            send(w.tick(ir, now, driving))
        if on_step:
            on_step(ir)
    for w, _, send in watchers:
        send(w.close("sim_end"))
    return ir


def main():
    import argparse
    import shutil

    from fieldwatch import FieldWatcher
    from hub import Hub
    from pitcore import Config, evaluate, summarize
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--practice", action="store_true", help="simulate a practice session with resets")
    ap.add_argument("--data", default="sim_field_data", help="hub data folder (wiped first)")
    args = ap.parse_args()
    shutil.rmtree(args.data, ignore_errors=True)
    hub = Hub("demo", args.data)
    cfg = Config({**CONFIG, "defaults": {**CONFIG["defaults"], "practice": args.practice}})
    w = FieldWatcher("sim", "sim", cfg)
    run([(w, True, hub.push)], seed=args.seed, practice=args.practice)
    sess = hub.field.get()
    events = sess.events() if sess else []
    print(f"{len(events)} events from {sess.key if sess else '-'}")
    print(summarize(evaluate(events)))
    hub.close()


if __name__ == "__main__":
    main()
