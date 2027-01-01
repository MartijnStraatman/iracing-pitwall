"""The demo's race: simulate_team.py's on VIR with sixteen opponents, cars that brake for the corners, and what a team has
on its hub by then: a race and practice from the days before, laps to compare, setups, stint plans.

Everything is made up: no driver, team, lap or setup in it is a real one. It goes through the real agents into a real hub.
Only for build_demo.py, in a process of its own: it changes simulate_team's names and sets the clock to the race's.
"""
from __future__ import annotations

import glob
import http.client
import json
import math
import os
import random
import shutil
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlencode

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, HERE]
REAL, CLOCK = time.time, [None]
time.time = lambda: REAL() if CLOCK[0] is None else CLOCK[0]        # before the hub's modules: some keep it

import simulate_team as S                                           # noqa: E402
from hub import Hub, serve                                          # noqa: E402
from ibtcar import setup as garage_of                               # noqa: E402
from laps import STEP                                               # noqa: E402
from lapmodel import Line                                           # noqa: E402

DAY = 86400.0
PORSCHE, BMW, FERRARI, MERCEDES = "Porsche 911 GT3 R (992)", "BMW M4 GT3", "Ferrari 296 GT3", "Mercedes-AMG GT3 2020"
MCLAREN, CORVETTE, ASTON = "McLaren 720S GT3 EVO", "Chevrolet Corvette Z06 GT3.R", "Aston Martin Vantage GT3 EVO"
# model: the sim's path, tank (l), fuel per lap in the team's fuel data
MODELS = {PORSCHE: ("porsche992rgt3", 100.0, 2.95), BMW: ("bmwm4gt3", 100.0, 3.04), FERRARI: ("ferrari296gt3", 104.0, 3.01),
          MERCEDES: ("mercedesamgevogt3", 106.0, 3.08), MCLAREN: ("mclaren720sgt3", 105.0, 3.06),
          CORVETTE: ("chevyvettez06rgt3", 100.0, 2.98), ASTON: ("amvantageevogt3", 104.0, 3.03)}
# CarIdx (the grid, ours is 3): number, team, drivers, lap time, model, what it really burns against the fuel data
FIELD = {1: ("7", "Kerb Appeal", ("Nora", "Finn"), 103.75, PORSCHE, 1.00), 2: ("21", "Box Box Box", ("Hugo", "Lena"), 103.95, BMW, 0.98),
         4: ("33", "Late Apex Society", ("Iris", "Kai"), 104.25, MERCEDES, 1.00), 5: ("88", "Fuel for Thought", ("Otto", "Vera"), 104.40, PORSCHE, 1.02),
         6: ("5", "Undercut & Sons", ("Emma", "Sami"), 104.55, FERRARI, 0.99), 7: ("64", "Slipstream Sharers", ("Dani", "Rosa"), 104.75, CORVETTE, 1.00),
         8: ("12", "Team Understeer", ("Jonas", "Tess"), 104.95, MCLAREN, 1.01), 9: ("46", "Cold Tyre Club", ("Greta", "Leo"), 105.10, BMW, 1.00),
         10: ("99", "One Stop Too Many", ("Marco", "Ida"), 105.35, ASTON, 1.03), 11: ("3", "Blue Flag Friends", ("Zoe", "Gus"), 105.60, MERCEDES, 0.99),
         12: ("27", "Lift and Coast", ("Paula", "Ben"), 105.80, FERRARI, 0.96), 13: ("71", "Gravel Trap Tourists", ("Carlos", "Yara"), 106.10, PORSCHE, 1.01),
         14: ("18", "Marbles Collective", ("Anna", "Wim"), 106.40, CORVETTE, 1.00), 15: ("50", "Left Foot Brakers", ("Quinn", "Eva"), 106.75, MCLAREN, 1.00),
         16: ("77", "Sunday Drivers", ("Alex", "Bo"), 107.10, ASTON, 1.02), 17: ("404", "Brakes Not Found", ("Chris", "Umar"), 107.60, BMW, 1.00)}
PACE, FPL = {"Jim": 104.9, "Bas": 104.3}, 2.92
# where Jim loses time to Bas: metres from and to, and how (lapmodel.Line.drive)
JIM = [(170, 560, {"grip": 0.985, "brake": 0.82, "wait": 16}), (2500, 2980, {"grip": 0.985, "brake": 0.95, "wait": 70}), (3800, 4170, {"grip": 0.975, "brake": 0.82, "wait": 0})]
BENDS = [(160, 560), (700, 900), (940, 1130), (2240, 2430), (2560, 2860), (3880, 4140), (4390, 4530)]      # where a GT3 brakes at VIR
NEXT = "Circuit de Spa-Francorchamps - Endurance"
BEFORE, AFTER = 165, 375                                            # the recording: s around our car driving into the pits


def our_laps():
    """(line, grip) of the track and a GT3's lap there, and both drivers' laps: {driver: drive()}."""
    line = Line(S.TRACK_XY[:-1])
    grip = line.grip_for(PACE["Bas"])
    return line, grip, {"Bas": line.drive(grip), "Jim": line.drive(grip, weak(JIM))}


def weak(where, k=1.0):
    """Places in metres -> on the lap model's grid. k: how much of it this lap."""
    return [(round(a / STEP), round(b / STEP), {"grip": 1 - (1 - x["grip"]) * k, "brake": 1 - (1 - x["brake"]) * k, "wait": x["wait"] * k}) for a, b, x in where]


def profile(lap):
    """A lap's speed along the track, as a share of its average; and the share of its time gone there."""
    t, n = lap["t"], len(lap["t"]) - 1
    return [n * (b - a) / t[-1] for a, b in zip(t, t[1:])], [x / t[-1] for x in t]


S.use_track("vir")
S.OPPONENTS = [(i, lap_s, model, MODELS[model][1], 1.0, MODELS[model][2], k) for i, (_, _, _, lap_s, model, k) in FIELD.items()]
S.CAR_PATHS = {m: x[0] for m, x in MODELS.items()}
S.DEMO_FUEL["models"] = {m: {"tank_l": x[1]} for m, x in MODELS.items()}
S.DEMO_FUEL["tracks"] = {S.TRACK: {m: x[2] for m, x in MODELS.items()}}
S.CAUTION, S.INCIDENTS = (0.0, 0.0), {15: 4, 40: 2}
LINE, GRIP, OURS = our_laps()
SLOW = {d: profile(x) for d, x in OURS.items()}                     # how long each metre takes, against the average


class DemoRace(S.TeamRace):
    KIND, SUB, SEED, FIRST = "Race", 88210, 3, 0

    def __init__(self, seed=None, **kw):
        super().__init__(seed=self.SEED, **kw)
        self.pace, self.driver = dict(PACE), self.FIRST
        self.team.lap_s, self.team.fpl = PACE[S.DRIVERS[self.FIRST][1]], FPL
        self.turns, self.was = {c.idx: 0 for c in self.cars}, {}    # an opponent's driver: they change at every stop
        self.luck, self.line, self.fast = {}, {}, {}
        if self.KIND != "Race":
            self.cars = [self.team]

    def style(self, c):
        return SLOW[S.DRIVERS[self.driver][1] if c.team else "Bas"]

    def speed(self, c):
        """As a GT3 drives the lap, and no two laps alike in every sector."""
        slow = self.style(c)[0]
        k = (c.idx, c.lc, sum(c.pct >= x for x in S.SECTORS))
        if k not in self.luck:
            self.luck[k] = 1 + random.Random(f"{self.SEED} {k}").gauss(0, 0.0035)
        return super().speed(c) / (slow[min(int(c.pct * len(slow)), len(slow) - 1)] * self.luck[k])

    def step(self, dt):
        before = {c.idx: c.progress for c in self.cars}
        super().step(dt)
        for c in self.cars:
            over = c.progress - math.floor(c.progress)
            if math.floor(c.progress) > math.floor(before[c.idx]):  # over the line: lap times to the thousandth, not to a step
                at = self.t - dt * over / (c.progress - before[c.idx])
                if c.idx in self.line:
                    c.last_lap = at - self.line[c.idx]
                    c.best = self.fast[c.idx] = min(c.last_lap, self.fast.get(c.idx, c.last_lap))
                self.line[c.idx] = at
            if c.state == "stall" and self.was.get(c.idx) != "stall":
                self.turns[c.idx] += 1
            self.was[c.idx] = c.state

    def laps_of_time(self, c):
        """Where a car is, in laps of time: what a gap in seconds is made of."""
        gone = self.style(c)[1]
        return c.lc + gone[min(int(c.pct * (len(gone) - 1)), len(gone) - 1)]


class DemoView(S.View):
    def __getitem__(self, key):
        r, v = self.r, super().__getitem__(key)
        if key == "SessionInfo":
            return {"Sessions": [{"SessionNum": 0, "SessionType": r.KIND}]}
        if key == "WeekendInfo":
            return {**v, "SubSessionID": r.SUB, "TeamRacing": int(r.KIND == "Race")}
        if key == "DriverInfo":
            for d in v["Drivers"]:
                if d["CarIdx"] in FIELD:
                    number, team, drivers, *_ = FIELD[d["CarIdx"]]
                    k = r.turns[d["CarIdx"]] % 2
                    d.update(CarNumber=number, TeamName=team, UserName=drivers[k], UserID=5000 + 2 * d["CarIdx"] + k)
        elif key == "Speed" and v:
            return r.team.v
        elif key == "CarIdxF2Time" and r.state >= 4:
            at = {c.idx: r.laps_of_time(c) for c in r.cars}
            for c in r.cars:
                v[c.idx] = max(0.0, max(at.values()) - at[c.idx]) * c.lap_s
        return v


S.TeamRace, S.View = DemoRace, DemoView


class Enough(Exception):
    """The part of the race that's wanted is over."""


# ---------------------------------------------------------------- what was there before
# name: (days ago, the race's class attributes, the drivers' PCs, seconds to drive: None to the flag)
EARLIER = {"race": (8.0, {"SUB": 87655, "SEED": 11, "FIRST": 1}, S.DRIVERS, None),
           "bas": (2.1, {"KIND": "Offline Testing", "SEED": 21}, S.DRIVERS[1:], 2120),
           "jim": (1.2, {"KIND": "Offline Testing", "SEED": 31}, S.DRIVERS[:1], 1790)}


def earlier(name, folder, now):
    """Drive one of the sessions of the days before; its files in folder are as the hub wrote them then."""
    days, attrs, S.DRIVERS, seconds = EARLIER[name]
    for k, v in {"SUB": -int(now - days * DAY), **attrs}.items():     # iRacing gives practice on your own no number: the agents make this one
        setattr(DemoRace, k, v)
    S.RACE_S = 5400                                                 # an hour and a half is enough of a race for the past
    began, hubs = now - days * DAY, []
    CLOCK[0] = began

    def hub(*a):
        hubs.append(Hub(*a))
        return hubs[0]

    def tick(race):
        CLOCK[0] = began + race.t
        if seconds and race.t > seconds:
            raise Enough
    S.Hub = hub
    try:
        S.run(fast=True, data_dir=folder, field=not seconds, tick=tick)
    except Enough:
        pass
    hubs[0].close()
    for p in glob.glob(folder + "/**/*.jsonl", recursive=True):
        os.utime(p, (CLOCK[0], CLOCK[0]))


def start_earlier(folder, now):
    """Each in a process of its own, side by side."""
    return [(subprocess.Popen([sys.executable, os.path.abspath(__file__), name, os.path.join(folder, name), str(now)]), os.path.join(folder, name)) for name in EARLIER]


def garage(**new):
    """A made-up GT3 garage, as the agents read one from a telemetry file."""
    v = {"press_f": "159 kPa", "press_r": "161 kPa", "farb": 4, "rarb": 3, "wing": "7.0 degrees", "bias": "51.0%", "abs": "4 (ABS)", "tc": "5 (TC)", "height_f": "52.0 mm", "height_r": "70.5 mm",
         "spring_f": "230 N/mm", "spring_r": "280 N/mm", "camber_f": "-3.9 deg", "camber_r": "-3.0 deg", "toe_f": "-0.9 mm", "toe_r": "+1.1 mm", "weight_f": "3150 N", "weight_r": "3880 N", "preload": "70 Nm", **new}
    lines = ["CarSetup:", " TiresAero:", "  TireType:", "   TireType: Dry"]
    for c in ("LeftFront", "RightFront", "LeftRear", "RightRear"):
        lines += [f"  {c}:", f"   StartingPressure: {v['press_f' if 'Front' in c else 'press_r']}"]
    lines += [" Chassis:", "  Front:", f"   ArbSetting: {v['farb']}", "   FrontSplitterHeight: 51.0 mm"]
    for c in ("LeftFront", "LeftRear"):
        lines += corner(c, v)
    lines += ["  Rear:", f"   RarbSetting: {v['rarb']}", f"   WingSetting: {v['wing']}", "  InCarAdjustments:", f"   BrakePressureBias: {v['bias']}", f"   AbsSetting: {v['abs']}",
              f"   TcSetting: {v['tc']}", "   CrossWeight: 50.0%"]
    for c in ("RightFront", "RightRear"):
        lines += corner(c, v)
    lines += ["  GearsDifferential:", f"   DiffPreload: {v['preload']}", " Dampers:"]
    for end, clicks in (("Front", (6, 5, 7, 6)), ("Rear", (7, 5, 8, 6))):
        lines += [f"  {end}Dampers:"] + [f"   {n}: {x} clicks" for n, x in zip(("LowSpeedCompressionDamping", "HighSpeedCompressionDamping", "LowSpeedReboundDamping", "HighSpeedReboundDamping"), clicks)]
    return garage_of("\n".join(lines) + "\n")


def corner(c, v):
    e = "_f" if "Front" in c else "_r"
    return [f"  {c}:", f"   CornerWeight: {v['weight' + e]}", f"   RideHeight: {v['height' + e]}", f"   SpringRate: {v['spring' + e]}", f"   Camber: {v['camber' + e]}", f"   ToeIn: {v['toe' + e]}"]


def sto(seed, notes):
    """A setup file's frame as iRacing writes it, with noise where its values are."""
    values, text = random.Random(seed).randbytes(1904), notes.encode("utf-16-le")
    return struct.pack("<4I", 3, len(values) + len(text) + 40, len(values), len(text)) + values + text + bytes(40)


def recorded_laps(now, each=5):
    """Each driver's laps of the practice before, as the agents cut them from a telemetry file."""
    rnd, lat0, lon0 = random.Random(8), 36.5601, -79.2048           # near enough to VIR for a map
    north, east = 1 / 110950.0, 1 / (111320.0 * math.cos(math.radians(lat0)))
    for who, days, uid in (("Jim", EARLIER["jim"][0], 1001), ("Bas", EARLIER["bas"][0], 1002)):
        for n in range(each):
            a_bit = [(a, b, {"grip": 1 - abs(rnd.gauss(0, 0.006)), "brake": 1 - abs(rnd.gauss(0, 0.03)), "wait": rnd.choice((0, 0, 4, 8))}) for a, b in BENDS]
            lap = LINE.drive(GRIP, weak(a_bit) + (weak(JIM, rnd.uniform(0.75, 1.15)) if who == "Jim" else []))
            phase, wide = rnd.uniform(0, 6), 0.9 if who == "Jim" else 0.35
            xy = [LINE.place(i * STEP, wide * math.sin(i * STEP / 130 + phase) * math.sin(math.pi * i / (LINE.n - 1))) for i in range(LINE.n)]
            soft = who == "Jim" and n >= 2                          # Jim took the rear bar one softer after two laps
            yield {"driver": who, "driver_id": uid, "car": FERRARI, "car_path": MODELS[FERRARI][0], "track": S.TRACK, "track_path": S.TRACK_PATH,
                   "track_id": S.TRACK_ID, "track_len_m": LINE.length, "sub": 0, "session_num": 0, "session_type": "Offline Testing",
                   "start": now - days * DAY, "lap": 4 + 2 * n, "lap_time": round(lap["t"][-1], 3), "t_start": 400.0 + 210 * n, "off_s": 0.0, "incidents": 0,
                   "ch": {**{k: lap[k] for k in ("t", "v", "thr", "brk", "gear", "steer", "ax", "ay")}, "lat": [lat0 + y * north for _, y in xy], "lon": [lon0 + x * east for x, _ in xy]},
                   "rig": {"v": 1, "setup": garage(rarb=2, weight_r="3875 N") if soft else garage(), "name": "vir_endurance", "modified": soft,
                           "dc": {"bias": 50.5 if soft else 51.0, "abs": 4, "tc": 5}, "air": 19.0, "track_temp": 27.0, "fuel": 60.0 - 6 * n}}


def plans(hub, track, path, began):
    """The stint plan this race is driven by, and one for next week's with numbers somebody typed."""
    car = hub.fuel.catalog.car_key(MODELS[FERRARI][0])
    hub.plans.put({"track": hub._track_key(track, path), "track_name": track, "car": car, "car_name": FERRARI, "start": began + S.GREEN_T, "minutes": S.RACE_S / 60,
                   "live": True, "drivers": [{"name": n} for _, n in S.DRIVERS], "stints": {"dry": [{"driver": d} for d in ("Jim", "Bas", "Jim", "Bas")]}})
    hub.plans.put({"track": hub._track_key(NEXT), "track_name": NEXT, "car": car, "car_name": FERRARI, "start": began + 7 * DAY, "minutes": 180,
                   "drivers": [{"name": "Jim", "dry": {"lap": 139.1, "fpl": 3.68}}, {"name": "Bas", "dry": {"lap": 138.4, "fpl": 3.72}}]})


# ---------------------------------------------------------------- the recording
LIVE = {"/api/state": 1, "/api/race": 1, "/api/field": 2, "/api/field/report": 10}     # what the page keeps asking: every so many seconds
ONCE = ["me", "team", "admin/teams", "notify", "sessions", "next-race", "catalog", "fuel-config", "laps", "ibt", "setup/files", "plans",
        "drivers?kind=race", "drivers?kind=practice", "drivers?kind=all"]


def second_stop():
    """When our car drives into the pits for the second time: the race on its own first, without anyone watching."""
    race, was, n = DemoRace(field=True), "track", 0
    while n < 2:
        race.step(0.1)
        n += race.team.state == "lane_in" != was
        was = race.team.state
    return race.t


class Recorder:
    """The hub's own answers to everything the page can ask, around our second stop."""

    def __init__(self, hub, began, start, seconds):
        self.hub, self.began, self.start, self.seconds = hub, began, start, seconds
        self.n, self.once, self.live = 0, {}, {u: [] for u in LIVE}

    def __call__(self, race):
        CLOCK[0] = self.began + race.t
        if race.t < self.start:
            return
        if self.n == 0:
            self.open(race)
        if self.n % 10 == 0:                                        # ten steps of the race are a second
            for url, every in LIVE.items():
                if self.n // 10 % every == 0:
                    self.live[url].append([self.n // 10, self.get(url)])
        self.n += 1
        if self.n > self.seconds * 10:
            self.srv.shutdown()
            self.srv.server_close()
            raise Enough

    def open(self, race):
        self.at, hub = CLOCK[0], self.hub()
        self.srv = serve(hub, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        acc = self.srv.teams.accounts
        for name in ("demo", "Jim", "Bas"):
            uid = acc.create_user(name, "demodemo", admin=name == "demo")
            acc.add_member(1, uid, "owner" if name == "demo" else "member")
            acc.set_profile(uid, iracing="Jim" if name == "demo" else name)
        car = hub.state()["cars"][0]
        self.key, track, path = car["key"], car["meta"]["track"], car["meta"]["track_path"]
        plans(hub, track, path, self.began)
        self.con = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=30)
        self.con.request("POST", "/api/login", json.dumps({"name": "demo", "password": "demodemo"}), {"X-Teamdash": "1", "Content-Type": "application/json"})
        a = self.con.getresponse()
        a.read()
        self.cookie = a.getheader("Set-Cookie").split(";")[0]
        self.everything_else(track, path)

    def get(self, url):
        self.con.request("GET", url, headers={"Cookie": self.cookie})
        r = self.con.getresponse()
        body = r.read()
        if r.status not in (200, 404 if "session=" in url or "trackmap" in url else 200):       # no rivals in your own practice, no map before a lap
            raise RuntimeError(f"{url}: {r.status} {body[:200]!r}")
        return json.loads(body)

    def keep(self, url, **q):
        q = {k: x for k, x in q.items() if x}
        url = f"/api/{url}" + ("?" + urlencode(q, quote_via=quote) if q else "")
        self.once[url] = self.get(url)
        return self.once[url]

    def everything_else(self, track, path):
        """What doesn't change during the recording, with every choice the page offers."""
        for u in ONCE:
            self.keep(u)
        for p in self.once["/api/plans"]["plans"]:
            self.keep(f"plans/{p['id']}")
        for more in ({}, {"track": track}, {"track": path}):
            self.keep("trackmap", path=path, **more)
        self.keep("trackmap", path=self.hub()._track_key(NEXT), track=NEXT)
        for s in self.once["/api/sessions"]["sessions"]:
            if s["key"] != self.key:
                for u in ("state", "race", "field", "field/report"):
                    self.keep(u, session=s["key"])
        here = self.keep("coach")["sel"]
        for who in (None, "Jim", "Bas"):
            for ref in (None, "driver:Jim", "driver:Bas", "self"):
                self.keep("coach", track=here["track"], car=here["car"], driver=who, ref=ref)
        v = self.keep("setup")
        ids = [x["id"] for x in v["setups"]]
        for who in (None, "Jim", "Bas"):
            for a in [None] + ids:
                for b in [None, "none"] + ids:
                    if a is None or a != b:
                        self.keep("setup", track=v["sel"]["track"], car=v["sel"]["car"], driver=who, a=a, b=b)
        laps = [x["id"] for x in self.once["/api/laps"]["laps"]]
        for a in laps:
            for b in laps:
                if a != b:
                    self.keep("laps/compare", a=a, b=b)


def record(folder, began):
    """The race of which session time 0 was at `began` -> {"at", "key", "once": {url: answer}, "live": {url: [[second, answer]]}}."""
    before, hubs = start_earlier(folder, began), []
    start = second_stop() - BEFORE

    def hub(key, data):
        os.makedirs(os.path.join(data, "field"), exist_ok=True)
        for p, old in before:
            if p.wait():
                raise RuntimeError(f"{os.path.basename(old)}: the session before the race failed")
            for f in glob.glob(old + "/**/*.jsonl", recursive=True):
                shutil.copy2(f, os.path.join(data, os.path.relpath(f, old)))      # with its time: when it was driven
        h = Hub(key, data)
        for lap in sorted(recorded_laps(began), key=lambda x: x["start"]):
            CLOCK[0] = lap["start"] + 3600                          # sent the day it was driven
            h.laps.add(lap)
        CLOCK[0] = began
        car, track = MODELS[FERRARI][0], S.TRACK_PATH
        h.shared.add(sto(1, "Stable on a full tank."), "vir_endurance.sto", car, track, "Race, full tank", "Bas", 3, now=began - 3 * DAY)
        h.shared.add(sto(2, "Rain."), "wet_base.sto", car, None, "For rain, any track", "Bas", 3, now=began - 9 * DAY)
        hubs.append(h)
        return h
    S.Hub, rec = hub, Recorder(lambda: hubs[0], began, start, BEFORE + AFTER)
    CLOCK[0] = began
    try:
        S.run(fast=True, data_dir=os.path.join(folder, "live"), field=True, tick=rec)
    except Enough:
        hubs[0].close()
    return {"at": rec.at, "key": rec.key, "once": rec.once, "live": rec.live}


if __name__ == "__main__":
    earlier(sys.argv[1], sys.argv[2], float(sys.argv[3]))
