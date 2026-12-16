"""A whole simulated 3-hour team race, run through the real agents and hub, checked against the
simulator's truth: laps, drivers, fuel per lap, pit stops, stints and the fuel plan."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulate_team as S          # noqa: E402
from agent import TeamAgent        # noqa: E402
from hub import Hub                # noqa: E402
from teamcore import pit_menu      # noqa: E402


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

    def test_stints_and_drivers(self):
        st = self.car["stats"]
        self.assertEqual({d["driver"] for d in st["drivers"]}, {"Jim", "Bas"})
        self.assertEqual([s["driver"] for s in st["stints"]], ["Jim", "Bas", "Jim", "Bas"])
        self.assertAlmostEqual(st["stints"][1]["fpl"], 2.90, delta=0.03)   # after the collision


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
