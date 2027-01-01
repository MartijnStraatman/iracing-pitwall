"""Fake team race to test the hub, agents and dashboard without iRacing.

    uv run simulate_team.py                      # fast: whole 3h race, prints a check against the truth
    uv run simulate_team.py --live --speed 20    # runs a hub on :8765 and plays the race 20x real time;
                                                 # open http://localhost:8765/, log in as demo / demodemo
    uv run simulate_team.py --live --track vir   # the same race on VIR: the Race tab shows iRacing's map

One team car, two drivers (Jim, Bas) who swap at every stop. Each driver's "PC" only sees
what iRacing would show it: the car's fuel only while that driver is in the car. The swap happens
8 s into the stop, and for a second the car is out of the world on both PCs (seen at Monza
2026-12-19: not on pit road, no lap position), so each PC ends the visit and starts it again.
A collision on lap 15 makes the car ~5% thirstier for the rest of the race.

With the field on (--live, or run(field=True)) the opponents make their own fuel stops and each
agent runs the opponents' pit-stop predictor on DEMO_FUEL (the Mercedes is left out on purpose).

--rain (run(rain_t=...)): from about lap 30 it rains, declared wet. Every car goes on wets at its
next stop (tyres and fuel one after the other, as in iRacing); in the wet the cars are slower and
burn less (RAIN), on slicks even more so.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import random
import shutil
import sys
import threading
import time

from agent import HubClient, TeamAgent
from fieldwatch import FieldWatcher
from hub import Hub, serve
from notify import Notifier, Pusher
from pitcore import evaluate, summarize

TEAM = 3
DRIVERS = [(1001, "Jim"), (1002, "Bas")]
TANK = 104.0
FILL_RATE = 2.6
RACE_S = 3 * 3600
GREEN_T = 30.0
LAST_LAP_S = 1.6       # iRacing shows a lap's time this long after the line (as in a real .ibt)
CAUTION = (5400.0, 5700.0)
PIT_IN, PIT_OUT, STALL = 0.955, 0.035, 0.985
SWAP_AFTER_S, SWAP_BLINK_S = 8.0, 1.0          # the handover: s into the stall, s out of the world
RAIN_T = GREEN_T + 2900.0                      # --rain: from about lap 30
# in the rain: (lap time, fuel per lap) x these, on wets (the team car, the field) and on slicks
RAIN = {"wets": (1.15, 0.92), "wets_field": (1.15, 0.90), "slicks": (1.30, 0.85)}
INCIDENTS = {15: 4, 40: 2, 66: 4}               # the team car's incidents: lap -> points
INC_LIMITS = {"IncidentLimit": 17, "IncidentWarningInitialLimit": 10, "IncidentWarningSubsequentLimit": 5}
TEAM_WORK_S = 21.0     # the team car's stop: the fuel, then this (tyres, the swap): Monza 2026-12-19
TYRES_S = 25.0                                 # a change to wets, after the fuel (pitcore's tire_change_s)
HERE = os.path.dirname(os.path.abspath(__file__))
# the tracks the fake race can run on (use_track): Misano's name on a made-up shape, or VIR as the
# agent drew it from a real .ibt, with its real path and ID, so the Race tab finds iRacing's map
TRACKS = {"misano": {"display": "Misano World Circuit Marco Simoncelli", "config": "Grand Prix", "path": "misano gp",
                     "id": 9001, "len_m": 4226.0,           # not iRacing's ID: the made-up shape has no map of iRacing's
                     "sectors": [0.0, 0.31, 0.58, 0.82]},
          "vir": {"display": "Virginia International Raceway", "config": "Full Course", "path": "virginia 2022 full",
                  "id": 465, "file": "simulate_vir.json",
                  "sectors": [0.0, 0.184456, 0.337214, 0.504637, 0.734279, 0.829332]}}   # as in the .ibt
TEAM_MODEL = "Ferrari 296 GT3"
# opponents: idx, lap s, model, tank, BoP fuel limit, VRS fuel/lap, true factor (field on)
OPPONENTS = [(1, 94.6, "Porsche 911 GT3 R (992)", 100.0, 1.00, 2.70, 1.00),
             (2, 95.4, "BMW M4 GT3", 100.0, 0.95, 2.80, 0.97),            # saves fuel
             (4, 97.2, "Ferrari 296 GT3", 104.0, 1.00, 2.76, 1.03),       # thirsty
             (5, 98.5, "Mercedes-AMG GT3 2020", 106.0, 1.00, 2.78, 1.00)]  # not in DEMO_FUEL
CAR_PATHS = {"Ferrari 296 GT3": "ferrari296gt3", "Porsche 911 GT3 R (992)": "porsche992rgt3",
             "BMW M4 GT3": "bmwm4gt3", "Mercedes-AMG GT3 2020": "mercedesamgevogt3"}      # the sim's CarPath
# the fake race has no formation lap, and its teams make their last stop as late as possible
DEMO_FUEL = {"defaults": {"fill_rate_lps": FILL_RATE, "reserve_laps": 0.3, "formation_fuel_laps": 0,
                          "final_stop_guess": "latest"},
             "models": {"Porsche 911 GT3 R (992)": {"tank_l": 100}, "BMW M4 GT3": {"tank_l": 100},
                        "Ferrari 296 GT3": {"tank_l": 104}},
             "tracks": {}}                                  # use_track: this track's fuel per lap
DEMO_FPL = {"Porsche 911 GT3 R (992)": 2.70, "BMW M4 GT3": 2.80, "Ferrari 296 GT3": 2.76}


def _along(raw, length=None):
    """A closed line measured along its length, as iRacing's lap progress is (scaled to length m if
    given): its points (the first again at the end), their progress and its length."""
    seg = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(raw, raw[1:])]
    total, cum = sum(seg), [0.0]
    for x in seg:
        cum.append(cum[-1] + x)
    k = (length or total) / total
    return [(x * k, y * k) for x, y in raw], [c / total for c in cum], total * k


def _made_up_track(length, n=3600):
    """A made-up closed track for the agents' track outline: a wobbly loop."""
    raw = []
    for k in range(n + 1):
        th = 2 * math.pi * k / n
        r = 1.0 + 0.22 * math.cos(3 * th) + 0.08 * math.sin(5 * th + 1.0)
        raw.append((1.5 * r * math.cos(th), r * math.sin(th)))
    return _along(raw, length)


def use_track(name):
    """Run the fake race on one of TRACKS (module-wide: the race, every PC's view, DEMO_FUEL)."""
    global TRACK, TRACK_DISPLAY, TRACK_CONFIG, TRACK_PATH, TRACK_ID, TRACK_M, TRACK_XY, TRACK_PCT, SECTORS
    t = TRACKS[name]
    TRACK_DISPLAY, TRACK_CONFIG, TRACK_PATH, TRACK_ID = t["display"], t["config"], t["path"], t["id"]
    SECTORS = t["sectors"]                                    # iRacing's SplitTimeInfo
    TRACK = f"{TRACK_DISPLAY} - {TRACK_CONFIG}"              # as iRacing names it
    if t.get("file"):
        with open(os.path.join(HERE, t["file"]), encoding="utf-8") as f:
            pts = [tuple(p) for p in json.load(f)["points"]]
        TRACK_XY, TRACK_PCT, TRACK_M = _along(pts + pts[:1])
    else:
        TRACK_XY, TRACK_PCT, TRACK_M = _made_up_track(t["len_m"])
    DEMO_FUEL["tracks"] = {TRACK: dict(DEMO_FPL)}


use_track("misano")


def track_point(pct):
    """(x, y, heading) at lap progress pct on the track (x east, y north)."""
    k = min(max(bisect.bisect_right(TRACK_PCT, pct % 1.0) - 1, 0), len(TRACK_PCT) - 2)
    (ax, ay), (bx, by) = TRACK_XY[k], TRACK_XY[k + 1]
    f = (pct % 1.0 - TRACK_PCT[k]) / (TRACK_PCT[k + 1] - TRACK_PCT[k])
    return ax + f * (bx - ax), ay + f * (by - ay), math.atan2(by - ay, bx - ax)


class Car:
    def __init__(self, idx, lap_s, fpl, team=False, model=TEAM_MODEL, tank=TANK, fuel_pct=1.0):
        self.idx, self.lap_s, self.fpl, self.team = idx, lap_s, fpl, team
        self.model, self.fuel_pct = model, fuel_pct
        self.tank = tank * fuel_pct
        self.progress = -0.003 * idx
        self.fuel = self.tank
        self.state = "track"
        self.stall_left = 0.0
        self.target = TANK
        self.plan_pit = False
        self.last_lap = self.lap_before = -1.0
        self.best = -1.0
        self.cross_t = None
        self.done = False
        self.noise = 1.0
        self.fnoise = 1.0
        self.v = 0.0                                  # m/s, for VelocityX
        self.compound = 0                             # 0 dry, 1 wet

    @property
    def lc(self):
        return math.floor(self.progress)

    @property
    def pct(self):
        return self.progress % 1.0


class TeamRace:
    def __init__(self, seed=3, field=False, blink=True, rain_t=None):
        self.rng = random.Random(seed)
        self.rain_t = rain_t                              # session time it starts raining (None: dry)
        self.rng_field = random.Random(seed + 100)        # opponents' stops: the team's race stays the same
        self.field = field                                # opponents make fuel stops
        self.t = 0.0
        self.state = 3
        self.pace = {"Jim": 96.2, "Bas": 95.8}            # each driver's own pace
        opp = [Car(i, lap_s, vrs * f if field else 2.7, model=model, tank=tank, fuel_pct=pct)
               for i, lap_s, model, tank, pct, vrs, f in OPPONENTS]
        self.cars = opp[:2] + [Car(TEAM, 96.0, 2.76, team=True)] + opp[2:]
        self.team = self.cars[2]
        self.driver = 0                         # index into DRIVERS
        self.swapped_at = None
        self.blink = blink                      # the handover takes the car out of the world for a moment
        self.swap_at = None                     # session time of the next handover (in the stall)
        self.team_inc = 0
        self.drv_inc = {}                       # driver -> their incidents
        self.repair_s = 0.0
        self.checkered = False
        self.finished = False
        self.truth_laps = {}                    # lap -> (fuel used, lap time, driver)
        self.truth_stops = []
        self._lap_fuel0 = TANK
        self._lap_refuel = False
        # iRacing's pit menu: fuel to add. As the car leaves the pit lane iRacing sets it back to a
        # full tank, fuel ticked (seen in a real .ibt); the crew chief sets the stop as it's decided.
        self.pit_menu_l = float(TANK)

    @property
    def caution(self):
        return CAUTION[0] <= self.t - GREEN_T < CAUTION[1]

    def time_left(self):
        return RACE_S - (self.t - GREEN_T)

    def leader(self):
        return max(self.cars, key=lambda c: c.progress)

    @property
    def wet(self):
        return self.rain_t is not None and self.t >= self.rain_t

    def rain(self, c):
        """(lap time, fuel per lap) factors for car c in the conditions."""
        if not self.wet:
            return 1.0, 1.0
        if c.compound >= 1:
            return RAIN["wets" if c.team else "wets_field"]
        return RAIN["slicks"]

    def speed(self, c):
        """m/s of a car on the track: here the same all lap long (demo/race.py: as fast as the corners allow)."""
        return TRACK_M / (c.lap_s * self.rain(c)[0] * c.noise)

    def gone(self):
        """The team car is out of the world: the moment of the handover."""
        return self.blink and self.swap_at is not None and self.swap_at <= self.t < self.swap_at + SWAP_BLINK_S

    def step(self, dt):
        self.t += dt
        if self.state == 3 and self.t >= GREEN_T:
            self.state = 4
        if self.state < 4:
            return
        for c in self.cars:
            if c.done:
                continue
            before = c.progress
            if c.team and self.swap_at is not None and self.t >= self.swap_at and c.state == "stall":
                if self.swapped_at != self.swap_at:
                    self.driver = 1 - self.driver                     # driver swap
                    self.swapped_at = self.swap_at
            rain_fuel = self.rain(c)[1]
            if c.state == "track":
                v = self.speed(c) * (0.6 if self.caution else 1.0)
            elif c.state == "stall":
                v = 0.0
                c.stall_left -= dt
                if c.fuel < c.target:
                    c.fuel = min(c.target, c.fuel + FILL_RATE * dt)
                if c.stall_left <= 0:
                    c.state = "lane_out"
            else:
                v = 22.0
            c.progress += v * dt / TRACK_M
            c.v = v
            if c.state != "stall":
                c.fuel -= c.fpl * rain_fuel * c.fnoise * (v * dt / TRACK_M) * (0.6 if self.caution else 1.0)
            p0, p1 = before % 1.0, c.progress % 1.0
            crossed = lambda x: (p0 < x <= p1) or (p1 < p0 and (x > p0 or x <= p1))
            if math.floor(c.progress) > math.floor(before):           # line
                c.noise = 1.0 + self.rng.gauss(0, 0.0035)
                c.fnoise = 1.0 + self.rng.gauss(0, 0.008)
                if c.team:
                    c.lap_s = self.pace[DRIVERS[self.driver][1]]
                if c.cross_t is not None:
                    c.lap_before, c.last_lap = c.last_lap, self.t - c.cross_t
                    c.best = c.last_lap if c.best < 0 else min(c.best, c.last_lap)
                c.cross_t = self.t
                if c.team:
                    lap = c.lc
                    self.truth_laps[lap] = (self._lap_fuel0 - c.fuel if not self._lap_refuel else None,
                                            c.last_lap, DRIVERS[self.driver][1])
                    self._lap_fuel0, self._lap_refuel = c.fuel, False
                    if lap == 15:                                     # collision: more drag
                        c.fpl *= 1.05
                        self.repair_s = 12.0
                    if lap in INCIDENTS:                              # the collision, a spin, a contact
                        self.team_inc += INCIDENTS[lap]
                        d = DRIVERS[self.driver][1]
                        self.drv_inc[d] = self.drv_inc.get(d, 0) + INCIDENTS[lap]
                if self.checkered or (self.time_left() <= 0 and c is self.leader()):
                    self.checkered, self.state = True, 5
                    c.done = True
                    if c.team:
                        self.finished = True
                    continue
            if (c.team or self.field) and c.state == "track" and crossed(0.80) and not self.checkered:
                self._decide(c)
            if c.state == "track" and c.plan_pit and crossed(PIT_IN):
                c.state = "lane_in"
            elif c.state == "lane_in" and crossed(STALL):
                c.state, c.plan_pit = "stall", False
                wets = self.wet and c.compound < 1                    # on to wets: after the fuel
                if wets:
                    c.compound = 1
                need = (self._laps_to_finish(c) + 1.0) * c.fpl * self.rain(c)[1]
                c.target = c.tank if need > c.tank else max(c.fuel, need)
                fuel_in = c.fuel
                fill = (c.target - c.fuel) / FILL_RATE
                if not c.team:                                        # an opponent: fuel (+ tyres)
                    c.stall_left = ((fill + TYRES_S) if wets else max(fill, 22.0)) + 1.0 + self.rng_field.uniform(0, 0.6)
                    continue
                self.swap_at = self.t + SWAP_AFTER_S                  # the driver swap, see step's start
                self.repair_s = 0.0
                c.stall_left = fill + TEAM_WORK_S + self.rng.uniform(0, 2)     # fuel, then the rest
                self.truth_stops.append({"lap": c.lc + 1, "fuel_in": fuel_in, "target": c.target,
                                         "driver_out": DRIVERS[1 - self.driver][1]})
                self._lap_refuel = True
            elif c.state == "lane_out" and crossed(PIT_OUT):
                c.state = "track"
                if c.team:
                    self.pit_menu_l = float(c.tank)

    def _laps_to_finish(self, c):
        lead = self.leader()
        lead_s, c_s = lead.lap_s * self.rain(lead)[0], c.lap_s * self.rain(c)[0]
        laps_lead = math.ceil(lead.progress + self.time_left() / lead_s) - lead.progress
        return min(laps_lead * lead_s / c_s + 1, 10_000)

    def _decide(self, c):
        laps_fuel = c.fuel / (c.fpl * self.rain(c)[1])
        if laps_fuel >= self._laps_to_finish(c) - (c.progress % 1) + 0.3:
            return
        if laps_fuel < 1.0 + 0.6:
            c.plan_pit = True
            if c.team:                          # the crew chief, from the dashboard: whole litres
                need = self._laps_to_finish(c) * c.fpl * self.rain(c)[1]
                self.pit_menu_l = float(math.ceil(max(0.0, min(c.tank, need) - c.fuel + 0.2 * c.fpl)))


class View:
    """What one teammate's PC sees through pyirsdk."""

    def __init__(self, race: TeamRace, uid):
        self.r, self.uid = race, uid

    def __getitem__(self, key):
        r, n = self.r, 64
        team = r.team
        driving = DRIVERS[r.driver][0] == self.uid
        gone = r.gone()                                    # the handover: the car is in nobody's world
        if key == "WeekendInfo":
            return {"TrackDisplayName": TRACK_DISPLAY, "TrackConfigName": TRACK_CONFIG,
                    "TrackName": TRACK_PATH, "TrackID": TRACK_ID, "TrackNorthOffset": f"{math.pi / 2:.4f} rad",
                    "TrackLength": f"{TRACK_M / 1000:.2f} km", "SubSessionID": 777, "TeamRacing": 1,
                    "WeekendOptions": dict(INC_LIMITS)}
        if key == "SessionInfo":
            return {"Sessions": [{"SessionNum": 0, "SessionType": "Race"}]}
        if key == "SplitTimeInfo":
            return {"Sectors": [{"SectorNum": i, "SectorStartPct": p} for i, p in enumerate(SECTORS)]}
        if key == "DriverInfo":
            drivers = [{"CarIdx": 0, "UserName": "Pace Car", "CarIsPaceCar": 1}]
            for c in r.cars:
                uid, name = (DRIVERS[r.driver] if c.team else (5000 + c.idx, f"Opponent {c.idx}"))
                drivers.append({"CarIdx": c.idx, "UserName": name, "UserID": uid,
                                "TeamName": "BP-Racing" if c.team else f"Team {c.idx}",
                                "CarNumber": "10" if c.team else str(20 + c.idx),
                                "CarScreenName": c.model, "CarPath": CAR_PATHS[c.model],
                                "CarClassShortName": "GT3", "CarClassColor": 0xffda59,
                                "CarClassMaxFuelPct": f"{c.fuel_pct:.3f} %",
                                "TeamIncidentCount": r.team_inc if c.team else 0,
                                "CurDriverIncidentCount": r.drv_inc.get(name, 0) if c.team else 0})
            return {"DriverCarIdx": TEAM, "DriverUserID": self.uid, "DriverCarFuelMaxLtr": "104.000",
                    "DriverCarMaxFuelPct": "1.000 %", "Drivers": drivers}
        simple = {"SessionTime": r.t, "SessionNum": 0, "SessionState": r.state, "PlayerCarIdx": TEAM,
                  "WeatherDeclaredWet": r.wet, "TrackWetness": 5 if r.wet else 1,    # 5: moderately wet
                  "Precipitation": 0.4 if r.wet else 0.0,
                  "PlayerTireCompound": team.compound if driving else 0,
                  "SessionFlags": 0x4000 if r.caution else 0,
                  "SessionTimeRemain": max(0.0, r.time_left()) if r.t >= GREEN_T else float(RACE_S),
                  "SessionLapsRemainEx": 32767,
                  "FuelLevel": team.fuel if driving and not gone else 0.0,
                  "IsOnTrack": driving and not gone, "PlayerCarInPitStall": driving and not gone and team.state == "stall",
                  "PlayerCarTeamIncidentCount": r.team_inc if driving else 0,
                  "PlayerCarMyIncidentCount": r.drv_inc.get(DRIVERS[r.driver][1], 0) if driving else 0, "PitRepairLeft": r.repair_s if driving else 0.0,
                  "PitOptRepairLeft": 0.0, "FastRepairUsed": 0,
                  "PitSvFuel": r.pit_menu_l if driving else 0.0, "PitSvFlags": 0x3F if driving else 0,
                  "Speed": (TRACK_M / team.lap_s) if driving and team.state == "track" else 0.0}
        if key in simple:
            return simple[key]
        if key in ("VelocityX", "VelocityY", "Yaw", "YawNorth"):  # the driver's own car: car frame, heading
            if not driving or gone:
                return 0.0
            if key == "YawNorth":                                  # compass heading: the track's x is east
                return (math.pi / 2 - track_point(team.pct)[2]) % (2 * math.pi)
            return team.v if key == "VelocityX" else 0.0 if key == "VelocityY" else track_point(team.pct)[2]
        arr = [-1] * n
        lead = max(r.cars, key=lambda c: c.progress)
        order = sorted(r.cars, key=lambda c: -c.progress)
        for c in r.cars:
            i = c.idx
            if key == "CarIdxLapCompleted":
                arr[i] = c.lc
            elif key == "CarIdxLapDistPct":
                arr[i] = -1.0 if c.team and gone else c.pct
            elif key == "CarIdxOnPitRoad":
                arr[i] = c.state in ("lane_in", "stall", "lane_out") and not (c.team and gone)
            elif key in ("CarIdxPosition", "CarIdxClassPosition"):
                arr[i] = order.index(c) + 1
            elif key == "CarIdxLastLapTime":
                late = c.cross_t is not None and r.t - c.cross_t < LAST_LAP_S
                arr[i] = c.lap_before if late else c.last_lap
            elif key == "CarIdxBestLapTime":
                arr[i] = c.best
            elif key == "CarIdxTrackSurface":                         # not in world / in pit stall / on track
                arr[i] = -1 if c.team and gone else 1 if c.state == "stall" else 3
            elif key == "CarIdxTireCompound":
                arr[i] = c.compound
            elif key == "CarIdxF2Time":                               # race: seconds behind the leader
                arr[i] = (lead.progress - c.progress) * c.lap_s if r.state >= 4 else -1.0
        if key.startswith("CarIdx"):
            return arr
        raise KeyError(key)


def run(fast=True, speed=20.0, data_dir="sim_hub_data", port=8765, key="demo", http=False, field=False, tick=None,
        rain=False):
    """tick(race): called after every step (tests: the notifications as the race goes)."""
    shutil.rmtree(data_dir, ignore_errors=True)
    race = TeamRace(field=field, rain_t=RAIN_T if rain else None)
    hub = Hub(key, data_dir)
    if field:
        hub.set_fuel(DEMO_FUEL)
    agents = [(TeamAgent(name), View(race, uid)) for uid, name in DRIVERS]
    watchers = [FieldWatcher(a.name, a.agent_id) if field else None for a, _ in agents]
    srv = None
    if not fast or http:
        srv = serve(hub, port=port)
        acc = srv.teams.accounts                                  # the dashboard's login: demo / demodemo
        acc.add_member(1, acc.create_user("demo", "demodemo", admin=True), "owner")
        if not fast:                                               # the account page shows the race's events
            srv.teams.notifier = Notifier(srv.teams, None, Pusher.create(os.path.join(data_dir, "vapid.pem"))).start()
            srv.teams.season.start()                               # iRacing's schedule on the Stint plan page
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    clients = [HubClient(f"http://127.0.0.1:{port}", key) for _ in agents] if http else None
    dt = 0.1
    t0 = time.time()
    end_t = None
    cfg_at = -1e9
    while race.t < RACE_S + 900 and (end_t is None or race.t < end_t):
        if race.finished and end_t is None:
            end_t = race.t + 3.0                                   # let the last lap record go out
        race.step(dt)
        fetch = not clients and race.t - cfg_at >= 30             # like the HubClient: every 30 s
        for i, (agent, view) in enumerate(agents):
            msgs = agent.tick(view, race.t)
            w = watchers[i]
            if w:
                # the fuel data: through the HubClient over HTTP, else straight from the hub
                fc = None
                if clients:
                    clients[i].track, clients[i].track_path = w.track, w.track_path
                    fc = clients[i].fuel_config
                elif w.track and (fetch or w.cfg_version is None):
                    fc = hub.fuel_for(w.track, w.track_path)
                if fc and fc[0] != w.cfg_version:
                    w.set_config(fc[1], fc[0])
                msgs += w.tick(view, race.t, agent.driving)
            if clients:
                clients[i].send(msgs)
            else:
                hub.push(msgs)
        if tick:
            tick(race)
        if fetch:
            cfg_at = race.t
        if not fast:
            lag = race.t / speed - (time.time() - t0)
            if lag > 0:
                time.sleep(lag)
    for i, w in enumerate(watchers):
        if w:
            msgs = w.close("sim_end")
            clients[i].send(msgs) if clients else hub.push(msgs)
    if clients:
        for c in clients:
            c.drain(10)
        time.sleep(1)
    return race, hub, srv


def check_field(hub):
    """How good the opponents' stop predictions were (fuel stops under green, as the Field tab's tiles)."""
    sess = hub.field.get()
    s = summarize(evaluate(sess.events())) if sess else {"n": 0}
    if not s.get("n"):
        print("opponents: no scored predictions")
        return
    print(f"opponents: {s['n']} predictions of fuel stops scored, mean error {s['mae']:.2f} laps "
          f"(bias {s['bias']:+.2f}), exact lap {s['exact_lap']:.0%}, within 1 lap {s['within_1']:.0%}")


def check(race, hub):
    st = hub.state()["cars"][0]
    laps = {l["lap"]: l for l in st["laps"]}
    errs, n = [], 0
    for lap, (f, lt, drv) in race.truth_laps.items():
        if lap < 1:
            continue                                                # the start crossing is not a lap
        rec = laps.get(lap)
        if rec is None:
            print("missing lap", lap)
            continue
        n += 1
        if f is not None and rec.get("fuel_used") is not None and not rec.get("partial"):
            errs.append(abs(rec["fuel_used"] - f))
        if rec.get("driver") != drv:
            print(f"lap {lap}: driver {rec.get('driver')} vs truth {drv}")
    print(f"laps: {n} of {len([l for l in race.truth_laps if l >= 1])} recorded; fuel/lap error max {max(errs):.3f} L over {len(errs)} laps")
    print("stops (hub vs truth):")
    for s, tr in zip(st["stops"], race.truth_stops):
        print(f"  lap {s['lap']} vs {tr['lap']}  {s['driver_in']} -> {s['driver_out']} (truth out {tr['driver_out']})"
              f"  fuel in {s['fuel_in']} vs {tr['fuel_in']:.2f}  added {s['fuel_added']} vs {tr['target'] - tr['fuel_in']:.2f}"
              f"  lane {s['lane_s']}s stall {s['stall_s']}s")
    print("drivers:", [(d["driver"], d["laps"], round(d["fpl"] or 0, 3), round(d["lap_avg"] or 0, 2)) for d in st["stats"]["drivers"]])
    print("stints:", [(s["stint"], s["driver"], s["laps"], round(s["fpl"] or 0, 3)) for s in st["stats"]["stints"]])
    return st


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="run a hub on --port and play the race in real time x --speed")
    ap.add_argument("--speed", type=float, default=20.0)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--http", action="store_true", help="fast run, but agents talk to the hub over HTTP")
    ap.add_argument("--field", action="store_true", help="opponents make fuel stops and the agents predict them "
                                                         "(always on with --live)")
    ap.add_argument("--rain", action="store_true", help="rain from about lap 30: every car goes on wets at its next stop")
    ap.add_argument("--track", choices=sorted(TRACKS), default="misano",
                    help="misano: a made-up shape (default); vir: Virginia International Raceway as the agent drew "
                         "it from a real .ibt, so the Race tab shows iRacing's map of it (the browser needs internet)")
    args = ap.parse_args()
    use_track(args.track)
    if args.live:
        print(f"open http://localhost:{args.port}/ and log in as demo / demodemo  (race runs {args.speed:g}x real time, Ctrl+C to stop)")
    try:
        race, hub, srv = run(fast=not args.live, speed=args.speed, port=args.port, http=args.http,
                             field=args.live or args.field, rain=args.rain)
    except KeyboardInterrupt:
        return
    check(race, hub)
    if args.live or args.field:
        check_field(hub)
    if args.live and srv:
        print("race finished - dashboard stays up, Ctrl+C to stop")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    sys.exit(main())
