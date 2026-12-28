"""A whole simulated 3-hour team race, run through the real agents and hub, checked against the
simulator's truth: laps, drivers, fuel per lap, pit stops, stints and the fuel plan."""
import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulate_team as S          # noqa: E402
from agent import TeamAgent        # noqa: E402
from hub import Hub                # noqa: E402
from teamcore import TeamCar, pit_menu   # noqa: E402


class FullRace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.race, cls.hub, _ = S.run(fast=True, data_dir=os.path.join(cls.tmp.name, "hub"))
        cls.car = cls.hub.state()["cars"][0]
        cls.laps = {lap["lap"]: lap for lap in cls.car["laps"]}

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        cls.tmp.cleanup()

    def test_every_lap_recorded_with_the_right_driver(self):
        for lap, (_, _, driver) in self.race.truth_laps.items():
            if lap < 1:                                     # the start crossing is not a lap
                continue
            with self.subTest(lap=lap):
                self.assertIn(lap, self.laps)
                self.assertEqual(self.laps[lap]["driver"], driver)

    def test_fuel_per_lap_matches(self):
        checked = 0
        for lap, (fuel, _, _) in self.race.truth_laps.items():
            rec = self.laps.get(lap)
            if lap < 1 or fuel is None or rec is None or rec.get("fuel_used") is None or rec.get("partial"):
                continue
            checked += 1
            self.assertAlmostEqual(rec["fuel_used"], fuel, delta=0.01, msg=f"lap {lap}")
        self.assertGreater(checked, 100)

    def test_pit_stops_match(self):
        stops, truth = self.car["stops"], self.race.truth_stops
        self.assertEqual([s["lap"] for s in stops], [t["lap"] for t in truth])
        for s, t in zip(stops, truth):
            with self.subTest(lap=s["lap"]):
                self.assertTrue(s["swap"])
                self.assertEqual(s["driver_out"], t["driver_out"])
                # net fuel gained = fuel in the stall minus what the pit lane drive burned
                self.assertAlmostEqual(s["fuel_added"], t["target"] - t["fuel_in"], delta=0.5)
                self.assertGreater(s["stall_s"], 20)

    def test_each_lap_has_its_own_time(self):
        """Not the lap before's: the sim shows a lap's time 1.6 s after the line (2026-12-28)."""
        timed = 0
        for n, lap in self.laps.items():
            truth = self.race.truth_laps.get(n)
            if truth and lap.get("lap_time"):
                timed += 1
                with self.subTest(lap=n):
                    # the same time twice in a row (the sim's are per 0.1 s): the sectors' sum
                    before = self.race.truth_laps.get(n - 1)
                    same = before and before[1] and abs(before[1] - truth[1]) < 1e-6
                    self.assertAlmostEqual(lap["lap_time"], truth[1], delta=0.1 if same else 0.002)
        self.assertGreater(timed, 90)

    def test_sector_times_add_up_to_the_lap(self):
        green = [lap for lap in self.laps.values() if lap["green"]]
        whole = [lap for lap in green if lap.get("sec")]
        self.assertGreater(len(whole), 0.9 * len(green))       # a swap's lap has none: the PC changed
        bounds = S.SECTORS + [1.0]
        for lap in whole:
            with self.subTest(lap=lap["lap"]):
                self.assertEqual(len(lap["sec"]), len(S.SECTORS))
                self.assertAlmostEqual(sum(lap["sec"]), lap["lap_time"], delta=0.1)   # the sim's lap time: per 0.1 s
                for k, x in enumerate(lap["sec"]):             # a steady speed all lap in the sim
                    self.assertAlmostEqual(x, lap["lap_time"] * (bounds[k + 1] - bounds[k]), delta=0.05)
                self.assertEqual(len(lap["smin"]), len(S.SECTORS))

    def test_stints_and_drivers(self):
        st = self.car["stats"]
        self.assertEqual({d["driver"] for d in st["drivers"]}, {"Jim", "Bas"})
        self.assertEqual([s["driver"] for s in st["stints"]], ["Jim", "Bas", "Jim", "Bas"])
        self.assertAlmostEqual(st["stints"][1]["fpl"], 2.90, delta=0.03)   # after the collision


class RaceTab(unittest.TestCase):
    """The leaderboard, the track outline and the driver statistics of the whole simulated race."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.data = os.path.join(cls.tmp.name, "hub")
        cls.race, cls.hub, _ = S.run(fast=True, data_dir=cls.data)

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        cls.tmp.cleanup()

    def test_leaderboard(self):
        rows = self.hub.race()["rows"]
        order = sorted(self.race.cars, key=lambda c: -c.progress)
        self.assertEqual([r["idx"] for r in rows], [c.idx for c in order])
        us = next(r for r in rows if r["us"])
        self.assertEqual((us["num"], us["make"], us["stops"]), ("10", "Ferrari", len(self.race.truth_stops)))
        self.assertEqual(set(us["drivers"]), {"Jim", "Bas"})
        for r, c in zip(rows, order):
            with self.subTest(car=r["num"]):
                self.assertEqual(r["laps"], c.lc)
                self.assertAlmostEqual(r["best"], c.best, places=2)
                if not c.team:                                  # steady laps around its pace
                    self.assertAlmostEqual(r["avg"], c.lap_s, delta=0.4)
                    self.assertAlmostEqual(r["vmax"], S.TRACK_M / c.lap_s * 3.6, delta=0.02 * S.TRACK_M / c.lap_s * 3.6)
        self.assertIsNone(rows[0]["gap"])
        self.assertTrue(all(r["gap"] for r in rows[1:]))

    def test_track_outline(self):
        tm = self.hub.track_map(S.TRACK_PATH)
        pts = tm["points"]
        n = len(pts)
        truth = [S.track_point(k / n)[:2] for k in range(n)]
        cx, cy = sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n
        tx, ty = sum(p[0] for p in truth) / n, sum(p[1] for p in truth) / n
        err = max(((p[0] - cx - q[0] + tx) ** 2 + (p[1] - cy - q[1] + ty) ** 2) ** 0.5 for p, q in zip(pts, truth))
        self.assertLess(err, 2.0)
        self.assertTrue(tm["north"])                    # the sim's YawNorth: x is east, y north

    def test_driver_stats(self):
        d = self.hub.drivers("race")
        truth = {}
        for lap, (_, t, driver) in self.race.truth_laps.items():
            if lap >= 1:
                truth.setdefault(driver, []).append(t)
        self.assertEqual({x["driver"]: x["laps"] for x in d["drivers"]}, {k: len(v) for k, v in truth.items()})
        race = d["races"][0]
        for row in race["drivers"]:
            self.assertAlmostEqual(row["best"], min(truth[row["driver"]]), places=2)
        self.assertEqual(race["fastest"], min(r["best"] for r in race["drivers"]))
        quickest = min(truth, key=lambda k: min(truth[k]))
        self.assertEqual({x["driver"]: x["fastest_in"] for x in d["drivers"]}, {k: int(k == quickest) for k in truth})
        track = d["tracks"][0]
        self.assertEqual(track["drivers"][0]["gap_best"], 0.0)
        self.assertGreater(track["drivers"][1]["gap_best"], 0.0)
        self.assertEqual(self.hub.drivers("all")["races"][0]["key"], race["key"])

    def test_a_restarted_hub_keeps_it(self):
        before = self.hub.race()["rows"]
        with contextlib.redirect_stdout(io.StringIO()):
            again = Hub("k", self.data)
        try:
            after = again.race()["rows"]
            keys = ("idx", "laps", "best", "avg", "avg5", "vmax", "stops", "drivers")
            self.assertEqual([{k: r[k] for k in keys} for r in after], [{k: r[k] for k in keys} for r in before])
            self.assertIsNotNone(again.track_map(S.TRACK_PATH))
        finally:
            again.close()


class FuelPlan(unittest.TestCase):
    """The plan at a few moments of the race against what really happened."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        race = S.TeamRace()
        hub = Hub("k", os.path.join(cls.tmp.name, "hub"))
        agents = [(TeamAgent(name), S.View(race, uid)) for uid, name in S.DRIVERS]
        marks = [30.5, 74.5, 90.5, 105.5, 108.5]
        cls.plans = {}
        while not race.finished and race.t < S.RACE_S + 900:
            race.step(0.1)
            for agent, view in agents:
                hub.push(agent.tick(view, race.t))
            if marks and race.team.progress >= marks[0]:
                cls.plans[marks.pop(0)] = hub.state()["cars"][0]["plan"]
        cls.race, cls.hub = race, hub
        cls.stops = hub.state()["cars"][0]["stops"]

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        cls.tmp.cleanup()

    def test_box_lap(self):
        self.assertEqual(self.plans[30.5]["box_lap"], self.race.truth_stops[0]["lap"])
        for mark in (74.5, 90.5, 105.5):
            self.assertEqual(self.plans[mark]["box_lap"], self.race.truth_stops[-1]["lap"], f"at lap {mark}")

    def test_finish_lap_after_the_caution(self):
        for mark in (74.5, 90.5, 105.5, 108.5):
            self.assertEqual(self.plans[mark]["finish"], self.race.team.lc, f"at lap {mark}")

    def test_last_stop_adds_enough(self):
        pl, last = self.plans[105.5], self.race.truth_stops[-1]
        self.assertEqual((pl["stops_needed"], pl["add_at_box_kind"]), (1, "to finish"))
        needed = sum(f for lap, (f, _, _) in self.race.truth_laps.items() if lap > last["lap"] and f)
        self.assertGreaterEqual(pl["add_at_box"] + last["fuel_in"], needed)
        self.assertLess(pl["add_at_box"] + last["fuel_in"], needed + 2 * pl["fpl"])   # not wildly more

    def test_no_stop_needed_at_the_end(self):
        self.assertEqual(self.plans[108.5]["status"], "to_finish")

    def test_pit_menu_against_the_plan(self):
        # last stint before the crew chief sets the stop: iRacing's full tank is far more than needed
        pm = self.plans[90.5]["pit_menu"]
        self.assertEqual((pm["l"], pm["fuel_on"], pm["check"]), (float(S.TANK), True, "high"))
        # every stop keeps what the dashboard advised as the car came in and what the menu said
        self.assertEqual([s["advice"]["box_lap"] for s in self.stops], [t["lap"] for t in self.race.truth_stops])
        self.assertEqual([s["advice"]["add_at_box_kind"] for s in self.stops], ["fill up", "fill up", "to finish"])
        self.assertEqual([s["pit_menu"]["check"] for s in self.stops], ["ok"] * 3)
        last = self.stops[-1]
        self.assertGreaterEqual(last["pit_menu"]["l"], last["advice"]["add_at_box"])


    def test_saving_to_skip_the_last_stop(self):
        # after the second stop a short last stop is needed; the saving that drops it, against what the
        # car really burned from there (a lap the stop's fuel spoiled counts as the others' average)
        pl = self.plans[74.5]
        sv = pl["save"]
        self.assertEqual((pl["stops_needed"], sv["stops"]), (1, 0))
        self.assertEqual(sv["finish"], self.race.team.lc + 1)          # a timed race: no stop, a lap more
        used = {lap: f for lap, (f, _, _) in self.race.truth_laps.items() if lap > 74}
        avg = sum(f for f in used.values() if f) / sum(1 for f in used.values() if f)
        needed = sum(used.get(lap) or avg for lap in range(75, int(sv["finish"]) + 1)) - 0.5 * used[75]
        short = needed - pl["fuel"]                                    # litres short without a stop
        self.assertAlmostEqual(sv["save_l"] * sv["laps"], short + 0.3 * sv["fpl"], delta=1.5)
        # what it gains: about what the last stop it would drop really cost (lane time minus that stretch)
        last = self.stops[-1]
        cost = last["lane_s"] - (last["progress_out"] - last["progress"]) * pl["lap_time"]
        self.assertAlmostEqual(sv["gain_s"], cost, delta=3.0)
        self.assertEqual(sv["loss_from"], "measured")
        self.assertAlmostEqual(sv["pays_s"], sv["gain_s"] / sv["laps"], delta=0.05)


class FuelSaving(unittest.TestCase):
    """The plan's fuel saving on made-up numbers: 3.0 L a lap, 100 s a lap, a 100 L tank, lap 20."""

    def plan(self, fuel, finish):
        c = TeamCar("777_0_3")
        c.race = {"finish": float(finish), "finish_kind": "laps", "our_prog": 20.0, "state": 4}
        c.priv, c.priv_wall = {"fuel": fuel, "usable": 100.0}, 1000.0
        return c.plan({"fpl_recent": 3.0, "lap_recent": 100.0}, 1000.0)

    def test_skip_the_last_stop(self):
        pl = self.plan(85.0, 50)                                       # 30 laps: 90.9 L with the reserve
        sv = pl["save"]
        self.assertEqual((pl["stops_needed"], sv["stops"]), (1, 0))
        self.assertAlmostEqual(sv["fpl"], 85.0 / 30.3, places=3)       # to the finish with 0.3 lap spare
        self.assertAlmostEqual(sv["save_l"], 3.0 - 85.0 / 30.3, places=3)
        self.assertEqual(sv["pct"], 6.5)
        # no stop of ours yet: the setting (55 s), plus the 5.8 L that no longer go in at 2.5 L/s
        self.assertEqual((sv["gain_s"], sv["loss_from"]), (57.0, "setting"))
        self.assertAlmostEqual(sv["pays_s"], (55.0 + sv["save_l"] * 30 / 2.5) / 30, places=2)

    def test_one_stop_fewer(self):
        sv = self.plan(50.0, 80)["save"]                               # 60 laps: two stops, one with 17 % less
        self.assertEqual(sv["stops"], 1)
        self.assertAlmostEqual(sv["fpl"], 150.0 / 60.3, places=3)
        self.assertEqual(sv["pct"], 17.1)

    def test_nothing_to_save(self):
        self.assertIsNone(self.plan(95.0, 50).get("save"))             # it reaches the finish as it is


class PitMenu(unittest.TestCase):
    def test_checks(self):
        tick = {"pit_sv_flags": 0x3F}
        self.assertIsNone(pit_menu({}, 42.0, False))                       # agent that doesn't send it
        self.assertEqual(pit_menu({**tick, "pit_sv_fuel": 42.0}, None, False),
                         {"l": 42.0, "fuel_on": True, "check": None})        # no stop planned (practice)
        self.assertEqual(pit_menu({"pit_sv_flags": 0x2F, "pit_sv_fuel": 42.0}, None, False)["check"], "off")
        self.assertEqual(pit_menu({**tick, "pit_sv_fuel": 42.0}, 42.3, False)["check"], "ok")
        self.assertEqual(pit_menu({**tick, "pit_sv_fuel": 38.0}, 42.3, False)["check"], "low")
        self.assertEqual(pit_menu({**tick, "pit_sv_fuel": 60.0}, 42.3, False)["check"], "high")
        self.assertEqual(pit_menu({**tick, "pit_sv_fuel": 44.0}, 42.3, False, slack=3.0)["check"], "ok")
        self.assertEqual(pit_menu({**tick, "pit_sv_fuel": 104.0}, 87.0, True)["check"], "ok")   # fills anyway
        self.assertEqual(pit_menu({**tick, "pit_sv_fuel": 60.0}, 87.0, True)["check"], "low")
        off = pit_menu({"pit_sv_flags": 0x2F, "pit_sv_fuel": 42.0}, 42.0, False)   # tyres, no fuel tick
        self.assertEqual((off["fuel_on"], off["check"]), (False, "off"))
        old = pit_menu({"pit_sv_fuel": 42.0}, 42.0, False)                  # agent from before the flags
        self.assertEqual((old["fuel_on"], old["check"]), (None, "ok"))


if __name__ == "__main__":
    unittest.main()
