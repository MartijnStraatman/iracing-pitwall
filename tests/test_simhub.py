"""The SimHub dashboard (simhub/): its formulas through made-up races, in a stand-in for SimHub (ncalc.py)."""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ncalc import Dash, Span                  # noqa: E402

FILE = "RDP-X Fuel and Standings.simhubdash"
RAW, GAME = "GameRawData.Telemetry.", "GameData."
ORANGE, YELLOW, RED, WHITE = "#FFF73B00", "#FFF2C230", "#FFFF6257", "#FFFFFFFF"


def contents(path):
    with zipfile.ZipFile(path) as z:
        return {n: z.read(n) for n in z.namelist()}


def readings(t, lap, fuel, left=7200.0, on=True, pit=False, caution=False, session=2, kind="Race", cars=5):
    return {RAW + "FuelLevel": fuel, RAW + "LapCompleted": lap, RAW + "SessionTime": t, RAW + "SessionUniqueID": 1,
            RAW + "SessionNum": session, RAW + "IsOnTrack": on, RAW + "OnPitRoad": pit,
            RAW + "SessionFlagsDetails.Iscaution": caution, RAW + "SessionFlagsDetails.IscautionWaving": False,
            GAME + "SessionTimeLeft": Span(left), GAME + "SessionTypeName": kind, GAME + "PlayerClassOpponentsCount": cars,
            GAME + "OpponentsCount": cars, GAME + "RemainingLaps": 0,
            "Computed.Fuel_LitersPerLap": 2.5, "Computed.Fuel_RemainingTime": Span(1500.0)}


def car(pos, class_pos, cls, laps, gap, best=99.0, **more):
    return {"position": pos, "classposition": class_pos, "carclass": cls, "carnumber": str(pos), "shortname": f"D. {pos}",
            "name": f"Driver {pos}", "bestlap": Span(best), "lastlap": Span(100.0), "gaptoleader": gap,
            "currentlaphighprecision": laps, "iscarinpitlane": False, **more}


class SimHubDash(unittest.TestCase):
    def setUp(self):
        files = contents(os.path.join(ROOT, "simhub", FILE))
        self.dash = Dash(json.loads(next(v for k, v in files.items() if k.endswith(".djson"))))

    def shown(self, *names):
        return [self.dash.item(n) for n in names]

    def standings(self, field, **k):
        """[(position, gap, ours)] of the rows it shows."""
        self.dash.frame(readings(1.0, 1, 50.0, **k), field)
        rows = [n for n in range(1, 11) if self.dash.item(f"Car {n}", "Visible")]
        return [(self.dash.item(f"Position {n}"), self.dash.item(f"Gap {n}"),
                 self.dash.item(f"Row {n}", "BackgroundColor") == ORANGE) for n in rows]

    def test_the_file_is_what_the_script_builds(self):
        with tempfile.TemporaryDirectory() as d:
            for f in ("build_dash.py", "thumbnail.png"):
                shutil.copy(os.path.join(ROOT, "simhub", f), d)
            subprocess.run([sys.executable, os.path.join(d, "build_dash.py")], check=True, capture_output=True)
            self.assertEqual(contents(os.path.join(d, FILE)), contents(os.path.join(ROOT, "simhub", FILE)))   # not the zip: zlib differs

    def test_nothing_running(self):
        self.dash.frame({})
        self.dash.everything()
        self.assertEqual(self.dash.failed, [])
        self.assertEqual(self.shown("Fuel", "Fuel laps", "Fuel time", "Last lap", "Average", "Race left"), ["--", "", "--", "--", "--", "--"])

    def test_a_stint(self):
        """16 laps, 0.02 L more each: a caution on lap 5, a stop from lap 9 into lap 10. Only clean laps count."""
        t, fuel, use = 0.0, 100.0, [2.8 + 0.02 * n for n in range(17)]
        seen = {}
        for lap in range(16):
            for i in range(200):
                part = i / 200
                if lap == 10 and i == 4:
                    fuel += 60
                self.dash.frame(readings(t, lap, fuel - use[lap] * part, caution=lap == 5 and 0.3 < part < 0.6,
                                         pit=lap == 9 and part > 0.95 or lap == 10 and part < 0.05))
                t += 0.5
            fuel -= use[lap]
            seen[lap] = self.shown("Last lap", "Average", "Average count")
        self.assertEqual(seen[1], ["--", "--", "0 of 5 laps"])        # the first line crossing starts lap 1
        self.assertEqual(seen[4], ["2.86", "2.84", "3 of 5 laps"])
        self.assertEqual(seen[6], ["2.88", "2.85", "4 of 5 laps"])    # not the caution lap
        self.assertEqual(seen[11], ["2.96", "2.91", ""])              # not the laps in and out
        self.assertEqual(seen[15], ["3.08", "3.03", ""])
        average = sum(use[n] for n in (8, 11, 12, 13, 14)) / 5
        self.assertEqual(self.dash.item("Fuel laps"), f"{(fuel + use[15] / 200) / average:.1f} laps")
        self.dash.frame(readings(t, 16, 0.0, on=False))               # a teammate drives: iRacing gives this PC no fuel
        self.assertEqual(self.shown("Fuel", "Fuel laps", "Fuel time", "Average"), ["--", "", "--", "3.03"])
        self.dash.frame(readings(5.0, -1, 100.0, session=3))          # the next session starts again
        self.assertEqual(self.shown("Fuel", "Last lap", "Average", "Average count"), ["100.0", "--", "--", "0 of 5 laps"])
        self.assertEqual(self.dash.failed, [])

    def test_to_the_finish_is_never_too_soon(self):
        """The leader takes the flag at the first crossing after the clock, we at our first one after that."""
        rnd, green = random.Random(1), 0
        for _ in range(5000):
            left, lap, leader = rnd.uniform(200, 2400), 100.0, rnd.uniform(90, 100)
            lasts = left + rnd.uniform(0, 3) * lap
            self.dash.values.update({**{f"f{n}": 2.9 for n in range(1, 6)}, **{f"t{n}": lap for n in range(1, 6)},
                                     "prevkey": 102.0, "prevlap": 5, "prevfuel": 200.0})
            self.dash.frame(readings(1000.0, 5, lasts / lap * 2.9, left=left))
            if self.dash.item("Fuel time note") != "to the finish":
                self.assertLess(lasts, left + 2 * lap + 1)            # said when it's sure
                continue
            green += 1
            flag = rnd.uniform(0, leader)
            while flag < left:
                flag += leader
            us = rnd.uniform(0, lap)
            while us < flag:
                us += lap
            self.assertGreaterEqual(lasts, us)
        self.assertGreater(green, 1000)

    def test_our_class_in_a_race(self):
        field = [car(1, 1, "GTP", 20.5, None), car(2, 2, "GTP", 20.4, 9.0), car(3, 1, "GT3", 18.3, 230.0),
                 car(4, 2, "GT3", 18.304, 229.6, us=True), car(5, 3, "GT3", 17.2, 340.0, iscarinpitlane=True)]
        self.assertEqual(self.standings(field, cars=3),               # past the leader on the road, not at the line yet
                         [("1", "Leader", False), ("2", "-0.4", True), ("3", "+1L", False)])
        self.assertEqual(self.dash.item("Header position"), "P2 / 3   GT3")
        self.assertEqual(self.shown("Lap 2", "Lap 3"), ["1:40.000", "PIT"])

    def test_orange_is_ours_and_never_a_warning(self):
        with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
            self.assertIn(f"--accent:#{ORANGE[3:].lower()};", f.read())             # the dashboard's orange: change both
        field = [car(n, n, "GT3", 20.5 - 0.03 * n, None if n == 1 else 3.0 * n, us=n == 2, iscarinpitlane=n > 1) for n in (1, 2, 3)]
        self.assertEqual([us for _, _, us in self.standings(field, cars=3)], [False, True, False])
        self.assertEqual([self.dash.item(f"Lap {n}", "TextColor") for n in (1, 2, 3)], [WHITE, "#FF120700", YELLOW])   # PIT
        for fuel, colour in ((11.0, WHITE), (9.0, YELLOW), (4.0, RED)):             # at 2.5 L a lap: 4.4, 3.6 and 1.6 laps
            self.dash.frame(readings(1.0, 1, fuel))
            self.assertEqual(self.dash.item("Fuel", "TextColor"), colour)
        self.assertEqual(self.dash.failed, [])

    def test_the_top_three_and_the_cars_around_us(self):
        for ours, rows in ((2, range(1, 11)), (9, [1, 2, 3, *range(6, 13)]), (24, [1, 2, 3, *range(18, 25)])):
            field = [car(n, n, "GT3", 20.5 - 0.03 * n, None if n == 1 else 3.0 * n, us=n == ours) for n in range(1, 25)]
            shown = self.standings(field, cars=24)
            self.assertEqual([int(p) for p, _, _ in shown], list(rows))
            self.assertEqual([int(p) for p, _, us in shown if us], [ours])
            self.assertEqual(shown[2][1], "+9.0")
        self.assertEqual(self.dash.failed, [])

    def test_before_the_start_and_in_practice(self):
        grid = [car(0, n, "GT3", 0.99 - 0.01 * n, None if n == 1 else -3.0 * n, best=0.0, us=n == 3) for n in range(1, 5)]
        self.assertEqual([g for _, g, _ in self.standings(grid, cars=4)], ["Leader", "", "", ""])    # nobody has a place yet
        practice = [car(n, n, "GT3", 9.0 - n, None if n == 1 else 200.0, best=99.0 + 0.25 * n, us=n == 2) for n in range(1, 4)]
        practice.append(car(4, 4, "GT3", 1.0, 900.0, best=0.0))       # no lap yet
        self.assertEqual([g for _, g, _ in self.standings(practice, cars=4, kind="Practice")], ["Leader", "+0.250", "+0.500", ""])
        self.assertEqual(self.dash.item("Header lap"), "BEST LAP")
        self.dash.everything()
        self.assertEqual(self.dash.failed, [])


if __name__ == "__main__":
    unittest.main()
