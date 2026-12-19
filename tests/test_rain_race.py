"""What the Monza rain race of 2026-12-19 taught (notes/2026-12-19-monza-rain-race.md): a driver
swap is one stop even when the car leaves both PCs' world for a moment, a penalty is no stop that
ends a stint or measures the pit loss, and rain re-bases the green laps within a few laps."""
import contextlib
import io
import os
import statistics
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulate_team as S         # noqa: E402
from agent import TeamAgent        # noqa: E402
from board import Board            # noqa: E402
from fieldreport import report_data  # noqa: E402
from hub import Hub                # noqa: E402
from pitcore import FLAG_BLACK, Config, EventLog, SessionMeta, Snapshot, Tracker, evaluate  # noqa: E402
from notify import Detector        # noqa: E402
from teamcore import TeamCar       # noqa: E402

T0 = 4044.2                        # the first swap's pit entry, session time, as in the race


def pit(phase, t, prog, agent, role, driver, fuel=None, stall_s=None, penalty=None):
    m = {"type": "pit", "phase": phase, "t": T0 + t, "progress": prog, "agent_id": agent, "from": agent,
         "role": role, "driver": driver, "fuel": fuel, "sub": 1, "session_num": 0, "car": 7}
    if stall_s is not None:
        m["stall_s"] = stall_s
    if penalty:
        m["penalty"] = True
    return m


# Lap 29 at Monza, as the two agents sent it (Maurice's PC "m", Martijn's "j"): both see the car come
# in; 19.5 s later the car leaves Maurice's world (an "out" without progress, his stall time so far);
# 0.8 s later it is back on Martijn's PC, now driving, in the stall; it leaves at 84.4 s.
SWAP = [pit("in", 0.0, 28.9827, "m", "driver", "Maurice", fuel=7.209),
        pit("in", 0.1, 28.9828, "j", "crew", "Maurice"),
        pit("out", 19.47, None, "m", "driver", "Maurice", stall_s=8.1),
        pit("out", 19.5, None, "j", "crew", "Maurice"),
        pit("in", 20.27, 29.0183, "j", "driver", "Maurice", fuel=28.436),
        pit("in", 20.4, 29.0183, "m", "crew", "Martijn"),
        pit("out", 84.4, 29.0578, "j", "driver", "Martijn", fuel=99.87, stall_s=50.2),
        pit("out", 84.45, 29.0578, "m", "crew", "Martijn")]
# lap 30: the stop-and-go for the black flag, without a swap
PENALTY = [pit("in", 216.65, 29.9826, "j", "driver", "Martijn", fuel=96.904, penalty=True),
           pit("in", 216.7, 29.9826, "m", "crew", "Martijn"),
           pit("out", 306.3, 30.0579, "j", "driver", "Martijn", fuel=99.824, stall_s=63.5),
           pit("out", 306.3, 30.0579, "m", "crew", "Martijn")]


def lap(n, t, lap_time, fuel, driver="Maurice", **kw):
    return {"type": "lap", "lap": n, "t": t, "lap_time": lap_time, "driver": driver, "fuel_start": 50.0,
            "fuel_end": 50.0 - fuel, "fuel_used": fuel, "partial": False, "pit": False, "caution": False,
            "agent_id": "m", "from": "m", "role": "driver", "sub": 1, "session_num": 0, "car": 7, **kw}


class SwapIsOneStop(unittest.TestCase):
    def check(self, stops):
        self.assertEqual(len(stops), 1)
        s = stops[0]
        self.assertEqual((s["lap"], s["driver_in"], s["driver_out"], s["swap"]), (29, "Maurice", "Martijn", True))
        self.assertEqual((s["fuel_in"], s["fuel_out"], s["fuel_added"]), (7.209, 99.87, 92.66))
        self.assertEqual((s["lane_s"], s["stall_s"], s["progress_out"]), (84.4, 58.3, 29.0578))

    def test_the_handover_blink(self):
        car = TeamCar("1_0_7")
        for m in SWAP:
            car.ingest(m, 1000.0)
        self.check(car.stops)

    def test_messages_in_another_order(self):
        # the hub gets each agent's messages in order, but the two agents' at their own pace
        car = TeamCar("1_0_7")
        for m in [x for x in SWAP if x["agent_id"] == "j"] + [x for x in SWAP if x["agent_id"] == "m"]:
            car.ingest(m, 1000.0)
        self.check(car.stops)

    def test_a_hub_from_before_split_it(self):
        # what the race's hub saved: two stops; loading them again makes one
        recs = [{"id": 0, "t_in": T0, "t_out": T0 + 19.47, "lap": 29, "progress": 28.9827, "progress_out": None,
                 "stall": {"m": 8.1}, "driver_in": "Maurice", "driver_out": "Maurice", "fuel_in": 7.209,
                 "fuel_out": None, "advice": {"box_lap": 30}, "pit_menu": {"l": 100.0}},
                {"id": 1, "t_in": T0 + 20.27, "t_out": T0 + 84.4, "lap": 30, "progress": 29.0183,
                 "progress_out": 29.0578, "stall": {"j": 50.2}, "driver_in": "Maurice", "driver_out": "Martijn",
                 "fuel_in": 28.436, "fuel_out": 99.87, "advice": {"box_lap": None}, "pit_menu": {"l": 0.0}}]
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            car = hub._car("1_0_7")
            for r in recs:
                car.persist("stop", r)
            hub.close()
            hub = Hub("k", tmp)
            stops = hub.cars["1_0_7"].stops
            hub.close()
        self.check(stops)
        self.assertEqual(stops[0]["advice"], {"box_lap": 30})          # what was advised as the car came in

    def test_a_new_stop_right_after_is_its_own(self):
        car = TeamCar("1_0_7")
        for m in SWAP + PENALTY:
            car.ingest(m, 1000.0)
        self.assertEqual([s["lap"] for s in car.stops], [29, 30])
        self.assertEqual(car.stops[1]["fuel_added"], 2.92)

    def test_a_trip_to_the_garage_ends_the_visit(self):
        # an "out" without progress and no "in" after it: the stop ends there (Monza practice)
        car = TeamCar("1_0_7")
        for m in SWAP[:4]:
            car.ingest(m, 1000.0)
        self.assertEqual(len(car.stops), 1)
        self.assertEqual((car.stops[0]["lane_s"], car.stops[0]["stall_s"]), (19.5, 8.1))


class PenaltyStop(unittest.TestCase):
    def setUp(self):
        self.car = TeamCar("1_0_7")
        laps = [lap(n, T0 - (29 - n) * 125.0, 125.0, 3.2) for n in range(2, 29)]
        laps += [lap(n, T0 + 84.4 + (n - 29) * 125.0, 125.0, 3.4, driver="Martijn") for n in range(30, 40)]
        for m in sorted(laps + SWAP + PENALTY, key=lambda x: x["t"]):
            self.car.ingest(m, 1000.0)

    def test_tagged_and_kept_out_of_the_pit_loss(self):
        self.assertEqual([bool(s.get("penalty")) for s in self.car.stops], [False, True])
        # only the swap counts: 84.4 s in the lane minus the 0.075 lap it covers at race pace
        self.assertAlmostEqual(self.car.pit_loss(125.0), 84.4 - 0.0751 * 125.0, delta=0.1)

    def test_no_new_stint(self):
        st = self.car.stats()
        self.assertEqual([(s["stint"], s["driver"]) for s in st["stints"]], [(1, "Maurice"), (2, "Martijn")])
        self.assertEqual(self.car.view(1000.0)["stint_idx"], 1)


class RainArrives(unittest.TestCase):
    def test_wet_laps_count_after_a_few(self):
        # 30 dry laps of 113.6 s, then rain: 15 % slower, 8 % less fuel
        car = TeamCar("1_0_7")
        t = 0.0
        for n in range(2, 50):
            wet = n > 31
            lt, f = (130.6, 3.13) if wet else (113.6, 3.40)
            t += lt
            car.ingest(lap(n, t, lt, f, compound=1 if wet else 0, wet=wet), 1000.0)
        laps = {l["lap"]: l for l in car.lap_list()}
        first = min(n for n in range(32, 50) if laps[n]["green"])
        self.assertLessEqual(first, 38)                                  # re-based within ~6 laps
        st = car.stats()
        self.assertAlmostEqual(st["fpl_recent"], 3.13, delta=0.01)
        self.assertAlmostEqual(st["lap_recent"], 130.6, delta=0.1)
        self.assertAlmostEqual(car.wet_fpl(), 3.13, delta=0.01)

    def test_no_wet_fuel_per_lap_on_slicks_or_dry(self):
        car = TeamCar("1_0_7")
        for n in range(2, 12):
            car.ingest(lap(n, n * 120.0, 120.0, 3.2, compound=0, wet=True), 1000.0)    # slicks, declared wet
        self.assertIsNone(car.wet_fpl())
        for n in range(12, 14):
            car.ingest(lap(n, n * 120.0, 120.0, 3.0, compound=1, wet=True), 1000.0)    # 2 laps on wets: too few
        self.assertIsNone(car.wet_fpl())
        car.ingest(lap(14, 14 * 120.0, 120.0, 3.0, compound=1, wet=True), 1000.0)
        self.assertAlmostEqual(car.wet_fpl(), 3.0)


class Notifications(unittest.TestCase):
    def test_one_stop_one_penalty(self):
        laps = [lap(n, T0 - (29 - n) * 125.0, 125.0, 3.2) for n in range(25, 29)]
        laps += [lap(n, T0 + 84.4 + (n - 29) * 125.0, 125.0, 3.4, driver="Martijn") for n in range(30, 32)]
        msgs = sorted(laps + SWAP + PENALTY, key=lambda m: m["t"])
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            hub, det = Hub("k", tmp), Detector(tmp)
            for i in range(-130, 460):                                   # one snapshot a second
                t = T0 + i
                while msgs and msgs[0]["t"] <= t:
                    hub.push([msgs.pop(0)])
                hub.push([{"type": "snap", "t": t, "agent_id": "j", "from": "j", "role": "driver", "sub": 1,
                           "session_num": 0, "car": 7, "priv": {"fuel": 50.0},
                           "meta": {"session_type": "Race", "track": "Monza",
                                    "current_driver": "Maurice" if i < 20 else "Martijn"},
                           "race": {"state": 4, "our_prog": 29.0 + i / 125.0}}])
                events += det.scan(hub, time.time())
            hub.close()
        self.assertEqual([(e.kind, e.title) for e in events],
                         [("session", "Race at Monza"), ("driving", "Maurice is driving"),
                          ("driving", "Martijn is driving"), ("stop", "Pit stop, lap 29"),
                          ("drive_report", "Maurice's drive: Race at Monza"), ("stop", "Penalty, lap 30")])
        self.assertIn("stint 2", events[2].body)
        self.assertIn("+92.7 L, Maurice → Martijn", events[3].body)
        self.assertTrue(events[5].short.startswith("served: 90 s in the pit lane"))


class OneCar:
    """One opponent (car 1) through pitcore's Tracker: 100 s a lap, 100 L, VRS 3.0 L/lap."""
    CAR = "Porsche 911 GT3 R (992)"

    def __init__(self, fpl=3.0, factor=0.95):
        self.log = EventLog()
        self.tr = Tracker(Config({"defaults": {"formation_fuel_laps": 0, "fill_rate_lps": 2.5, "wet_fuel_factor": factor},
                                  "cars": {self.CAR: {"fuel_per_lap": fpl, "tank_l": 100}}}), self.log)
        self.tr.set_meta(SessionMeta(track="Monza", track_len_m=5750.0, session_num=0, session_type="Race",
                                     drivers={1: {"CarIdx": 1, "UserName": "Rival", "CarScreenName": self.CAR}}))
        self.t, self.prog, self.flags, self.compound, self.wet = 0.0, 0.0, 0, 0, False

    def tick(self, surf, on_pit, step=0.0):
        self.prog += step
        self.tr.tick(Snapshot(t=self.t, session_num=0, session_state=4, session_flags=0, time_remain=4 * 3600 - self.t,
                              laps_remain=None, lap_completed=[-1, int(self.prog)], lap_dist_pct=[-1.0, self.prog % 1.0],
                              surface=[-1, surf], on_pit_road=[False, on_pit], position=[0, 1], class_position=[0, 1],
                              tire_compound=[-1, self.compound], player_idx=None, player_fuel=None,
                              car_flags=[0, self.flags], declared_wet=self.wet, track_wetness=5 if self.wet else 1))
        self.t += 0.5

    def drive(self, to_lap):
        while self.prog < to_lap:
            self.tick(3, False, 0.005)

    def stop(self, stall_s, compound=None):
        for _ in range(20):
            self.tick(2, True, 0.0005)
        for _ in range(int(stall_s / 0.5)):
            self.tick(1, True)
        if compound is not None:
            self.compound = compound
        for _ in range(20):
            self.tick(2, True, 0.0005)
        self.tick(3, False, 0.005)
        return [e for e in self.log.events if e["type"] == "stop"][-1]

    def of(self, kind):
        return [e for e in self.log.events if e["type"] == kind]

    @property
    def fpl(self):
        return self.tr.cars[1].fpl


class Predictor(unittest.TestCase):
    def test_an_early_stop_learns_nothing_upwards(self):
        # in at lap 28 with 16 L left by the estimate, 40 s of tyres and fuel: once taken for empty
        # (+16 %, +18 %), now no measurement
        car = OneCar()
        car.drive(28.0)
        stop = car.stop(40.0)
        self.assertEqual((stop["fpl_stint"], stop["fpl_learn"]), (None, None))
        self.assertEqual(car.fpl, 3.0)

    def test_running_out_still_learns_downwards(self):
        # 3.0 by the fuel data, 2.7 for real: at lap 36 our estimate is at -8 L; it learns down
        car = OneCar()
        car.drive(36.0)
        car.stop(45.0)
        self.assertLess(car.fpl, 2.9)

    def test_a_black_flag_is_a_penalty(self):
        car = OneCar()
        car.drive(10.5)
        car.flags = FLAG_BLACK
        car.drive(10.9)
        stop = car.stop(60.0)
        car.flags = 0
        self.assertEqual((stop["kind"], stop.get("penalty")), ("penalty", True))
        self.assertEqual((stop["fpl_stint"], stop["fpl_learn"]), (None, None))
        car.drive(12.0)
        self.assertNotIn("penalty", car.stop(40.0))          # the next one is a stop again

    def test_overdue(self):
        car = OneCar(fpl=3.4)                                 # the fuel data says it's empty at lap 29.4
        car.drive(31.0)
        p = car.of("pred")[-1]
        self.assertEqual(p["status"], "stop")
        self.assertAlmostEqual(p["overdue"], 1.6, delta=0.05)

    def test_wets_in_the_wet(self):
        car = OneCar(factor=0.9)
        car.wet = True                                        # declared wet, still on slicks: VRS
        car.drive(5.0)
        self.assertEqual(car.fpl, 3.0)
        self.assertEqual([e["declared_wet"] for e in car.of("conditions")], [True])
        car.stop(30.0, compound=1)                            # on wets: VRS x the wet factor
        self.assertEqual(car.fpl, 2.7)
        self.assertEqual([(e["wet"], e["to"]) for e in car.of("fpl_wet")], [(True, 2.7)])
        car.tr.update_config(Config({"defaults": {"formation_fuel_laps": 0, "wet_fuel_factor": 0.93},
                                     "cars": {OneCar.CAR: {"fuel_per_lap": 3.0, "tank_l": 100}}}))
        self.assertEqual(car.fpl, 2.79)                       # the hub measured another factor
        car.drive(8.0)
        self.assertTrue(car.of("pred")[-1]["wet"])


class Agent(unittest.TestCase):
    """The agent: a black flag before or during a visit makes it a penalty; the weather and our
    tyres go with every snapshot and lap."""

    def run_agent(self, steps, driving=True, weather=None):
        """steps: (CarIdxTrackSurface, CarIdxOnPitRoad, black flag), 10 s apart; -> the messages."""
        agent, out = TeamAgent("Jim"), []
        for i, (surf, on_pit, black) in enumerate(steps):
            flag = FLAG_BLACK if black else 0
            ir = {"DriverInfo": {"DriverCarIdx": 0, "DriverUserID": 1 if driving else 2,
                                 "Drivers": [{"CarIdx": 0, "UserID": 1, "UserName": "Jim"}]},
                  "WeekendInfo": {"SubSessionID": 5}, "SessionInfo": {"Sessions": [{"SessionNum": 0, "SessionType": "Race"}]},
                  "SessionNum": 0, "SessionTime": 10.0 * i, "SessionState": 4,
                  "SessionFlags": flag if driving else 0, "CarIdxSessionFlags": [0 if driving else flag],
                  "CarIdxLapCompleted": [3 + i // 10], "CarIdxLapDistPct": [(i % 10) / 10], "CarIdxOnPitRoad": [on_pit],
                  "CarIdxTrackSurface": [surf], "FuelLevel": 50.0 if driving else 0.0, "IsOnTrack": driving,
                  "PlayerCarInPitStall": surf == 1, **(weather or {})}
            out += agent.tick(ir, 10.0 * i)
        return out

    def pits(self, msgs):
        return [(m["phase"], m.get("penalty", False)) for m in msgs if m["type"] == "pit"]

    def test_penalty_on_the_driving_pc(self):
        steps = [(3, False, False), (3, False, True), (3, False, True), (2, True, True), (1, True, False),
                 (2, True, False), (3, False, False), (3, False, False), (2, True, False), (1, True, False),
                 (3, False, False)]
        self.assertEqual(self.pits(self.run_agent(steps)), [("in", True), ("out", True), ("in", False), ("out", False)])

    def test_penalty_on_a_crew_pc(self):
        steps = [(3, False, True), (2, True, False), (1, True, False), (3, False, False)]
        self.assertEqual(self.pits(self.run_agent(steps, driving=False)), [("in", True), ("out", True)])

    def test_an_old_flag_is_no_penalty(self):
        steps = [(3, False, True)] + [(3, False, False)] * 13 + [(2, True, False), (1, True, False), (3, False, False)]
        self.assertEqual(self.pits(self.run_agent(steps)), [("in", False), ("out", False)])

    def test_the_weather(self):
        steps = [(3, False, False)] * 12
        wet = {"TrackWetness": 6, "Precipitation": 0.35, "WeatherDeclaredWet": True, "CarIdxTireCompound": [1]}
        msgs = self.run_agent(steps, weather=wet)
        snap = [m for m in msgs if m["type"] == "snap"][-1]
        self.assertEqual({k: snap["race"][k] for k in ("wetness", "precip", "declared_wet", "compound")},
                         {"wetness": 6, "precip": 0.35, "declared_wet": True, "compound": 1})
        (lap,) = [m for m in msgs if m["type"] == "lap"]
        self.assertEqual((lap["wet"], lap["compound"]), (True, 1))
        # what the sim doesn't send, or sends broken, is unknown
        msgs = self.run_agent(steps, weather={"Precipitation": float("nan"), "CarIdxTireCompound": [-1]})
        snap = [m for m in msgs if m["type"] == "snap"][-1]
        self.assertEqual({k: snap["race"][k] for k in ("wetness", "precip", "declared_wet", "compound")},
                         {"wetness": None, "precip": None, "declared_wet": None, "compound": None})


class RaceTabBoard(unittest.TestCase):
    def test_one_agent_at_a_time(self):
        b, took = Board(), []
        for i in range(10):                       # both PCs once a second, their clocks 0.2 s apart
            for agent, dt in (("a", 0.0), ("b", 0.2)):
                if b.set_pos({"idx": [1], "pct": [i / 100 + dt / 100]}, 100.0 + i + dt, 1000.0 + i + dt / 2, agent):
                    took.append(agent)
        self.assertEqual(took, ["a"] * 10)
        # a goes quiet: b's board after 3 s
        self.assertFalse(b.set_pos({"idx": [1]}, 111.2, 1011.5, "b"))
        self.assertTrue(b.set_pos({"idx": [1]}, 112.2, 1012.1, "b"))
        self.assertEqual(b.pos_from, "b")


class RainRace(unittest.TestCase):
    """The simulated race with rain from lap 30: every car on wets at its next stop, our car at
    0.92 of its dry fuel per lap, the field at 0.90 of its fuel data."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        with contextlib.redirect_stdout(io.StringIO()):
            cls.race, cls.hub, _ = S.run(fast=True, data_dir=os.path.join(cls.tmp.name, "hub"), field=True, rain=True)
        cls.car = cls.hub.state()["cars"][0]
        cls.events = cls.hub.field.get().events()

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        cls.tmp.cleanup()

    def test_the_team_car(self):
        self.assertEqual([s["lap"] for s in self.car["stops"]], [t["lap"] for t in self.race.truth_stops])
        laps = {lap["lap"]: lap for lap in self.car["laps"]}
        self.assertEqual((laps[20]["wet"], laps[20]["compound"]), (False, 0))
        self.assertEqual((laps[60]["wet"], laps[60]["compound"]), (True, 1))
        r = self.car["race"]
        self.assertEqual((r["declared_wet"], r["wetness"], r["precip"], r["compound"]), (True, 5, 0.4, 1))
        st = self.hub.cars[self.car["key"]]
        self.assertAlmostEqual(st.wet_fpl() / st.dry_fpl(), 0.92, delta=0.01)

    def test_the_field_gets_our_wet_factor(self):
        self.assertEqual(list(self.hub.wet_sent.values()), [0.92])
        cfg = self.hub.fuel_for(S.TRACK, S.TRACK_PATH)[1]
        self.assertEqual((cfg["defaults"]["wet_fuel_factor"], cfg["defaults"]["wet_fuel_factor_from"]), (0.92, "our car"))
        # the Fuel data tab compares the agents' version with this one: up to date, not "older"
        self.assertEqual(self.hub.fuel_doc()["resolved_version"], self.hub.fuel_for(S.TRACK, S.TRACK_PATH)[0])
        # every opponent with fuel data on wets: its fuel data x 0.92 (the Mercedes has none)
        last = {}
        for e in self.events:
            if e["type"] == "fpl_wet":
                last[e["car"]] = e["to"]
        self.assertEqual(last, {1: round(2.70 * 0.92, 4), 2: round(2.80 * 0.92, 4), 3: round(2.76 * 0.92, 4),
                                4: round(2.76 * 0.92, 4)})

    def test_wet_predictions_without_much_bias(self):
        # without the factor these were 3.2 laps early on average; with 0.95 for everyone 1.4
        rows = [r for r in evaluate(self.events) if r.get("wet") and r.get("err") is not None
                and r.get("kind") in ("fuel", "final")]
        self.assertGreater(len(rows), 100)
        self.assertLess(abs(statistics.mean(r["err"] for r in rows)), 1.0)

    def test_the_report_splits_dry_and_wet(self):
        rep = report_data(self.events)
        self.assertEqual([c["name"] for c in rep["conditions"]], ["dry", "wet"])
        self.assertGreater(rep["conditions"][1]["n"], 100)


if __name__ == "__main__":
    unittest.main()
