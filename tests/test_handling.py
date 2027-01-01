"""The Handling page (experimental): what ibtcar.py reads of the driving from an .ibt, and what handling.py makes of
it, on made-up cars that push and slide by a known amount."""
import json
import math
import os
import random
import statistics
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import coach                                                  # noqa: E402
import handling                                               # noqa: E402
import ibt                                                    # noqa: E402
import ibtcar                                                 # noqa: E402
import ibtfile                                                # noqa: E402
import setups                                                 # noqa: E402
from hub import Hub                                           # noqa: E402
from laps import STEP, validate                               # noqa: E402
from test_laps import start_server                            # noqa: E402
from test_setups import BASE, change                          # noqa: E402

CAR = {"K": 50.0, "B": 1.1, "push": 9.0, "slip": 1.2}
STIFF = change(BASE, RarbSetting="6")
L = 3000
# metres: the speed there. A slow and a medium corner with braking, and bends without: flat out after 1, lifting after 2, flat out at the end
SPEED = [(0, 220), (200, 240), (330, 80), (420, 90), (650, 210), (950, 215), (1340, 235), (1450, 140), (1560, 150), (2000, 220), (2250, 220), (2350, 152), (2480, 160),
         (2700, 210), (3000, 220)]
TURNS = [("1", "slow", 290, 430, -1), ("1a", "fast", 700, 900, 1), ("2", "medium", 1390, 1580, 1), ("2a", "medium", 2300, 2480, -1), ("2b", "fast", 2780, 2920, 1)]
WARM = {"LF": 180.0, "RF": 178.0, "LR": 176.0, "RR": 174.0}


def turning(n, push=9.0, slip=1.2, driver="Bas", start=1797500000, values=BASE, name="base", time=0.0, noise=0.0, rnd=None, fuel=60.0, track_temp=27.0, warm=1.0,
            bias=50.0, **kw):
    """A lap on a made-up track as an agent sends it. push, slip: per g of cornering, a number or {(speed, phase): number};
    noise: how much they differ from lap to lap (a share of them)."""
    rnd = rnd or random.Random(f"{driver}{start}{n}")
    ch, rig = {k: [] for k in ("t", "v", "thr", "brk", "ay", "lat", "lon")}, {"st": [], "yr": [], "sl": []}
    off, t, i = {}, 0.0, 0
    for d in range(0, L + 1, int(STEP)):
        while SPEED[i + 1][0] < d:
            i += 1
        (d0, v0), (d1, v1) = SPEED[i], SPEED[i + 1]
        v = v0 + (v1 - v0) * (d - d0) / (d1 - d0)
        t += STEP / (v / 3.6) if d else 0.0
        brk = 80 if 200 <= d < 340 or 1340 <= d < 1440 else 0
        thr = 0 if brk or 340 <= d < 370 or 1440 <= d < 1470 else 20 if 2250 <= d < 2360 else 100
        g, yaw, steer, slide = 0.0, 0.0, 0.0, 0.0
        for _, speed, a, b, side in TURNS:
            if a <= d <= b:
                g = 1.3 * min(1.0, (d - a) / 20, (b - d) / 20)
                phase = "in" if brk else "out" if thr > 40 else "mid"
                p, s = (x.get((speed, phase), 0.0) if isinstance(x, dict) else x for x in (push, slip))
                f = off.setdefault((speed, phase), (rnd.gauss(1, noise), rnd.gauss(1, noise)))
                yaw = math.degrees(side * g * 9.81 / (v / 3.6))
                steer, slide = CAR["K"] * yaw / (v / 3.6) + side * p * f[0] * g, CAR["B"] * yaw / (v / 3.6) - side * s * f[1] * g
                g *= side
        for k, x in zip(ch, (t, v, thr, brk, g, 45 + 0.006 * math.sin(2 * math.pi * d / L), 7 + 0.009 * math.cos(2 * math.pi * d / L))):
            ch[k].append(x)
        for k, x in zip(rig, (steer, yaw, slide)):
            rig[k].append(x)
    lap_time = t + time
    ch["t"] = [x * lap_time / t for x in ch["t"]]
    return {"driver": driver, "driver_id": {"Bas": 11, "Jim": 22}.get(driver, 33), "car": "Ferrari 296 GT3", "car_path": "ferrari296gt3", "track": "Test Ring",
            "track_path": "testring full", "track_id": 465, "track_len_m": float(L), "sub": 900, "session_num": 0, "session_type": "Practice", "start": start, "lap": n,
            "lap_time": round(lap_time, 3), "t_start": 100.0 * n, "off_s": 0.0, "incidents": 0, "step": STEP, "ch": ch,
            "rig": {"v": 2, "setup": values, "name": name, "modified": False, "dc": {"bias": bias, "abs": 4, "tc": 5}, "air": 19.0, "track_temp": track_temp, "fuel": fuel,
                    "geo": [CAR["K"], CAR["B"]], "ch": rig, "heights": {"front": 40.0, "rear": 56.0, "low": 3.0 + n, "low_d": 1500}, "abs_share": 10.0,
                    "tyres": {w: {"p": p * warm, "t": [80.0, 85.0, 90.0]} for w, p in WARM.items()}}, **kw}


def side(*laps):
    laps = [validate(x) for x in laps]
    where = handling.turns(laps[0])
    return handling.side([handling.reduce(x, where, (CAR["K"], CAR["B"])) for x in laps], where)


def boxes(s, what):
    return {(sp, p): c[what] for sp, row in s["table"].items() for p, c in row.items() if c[what]}


class FromTheFile(unittest.TestCase):
    """ibtcar.py on .ibt files of a car with known numbers."""

    def read(self, drop=(), **car):
        rows, _ = ibtfile.drive(laps=3, car={**CAR, **car})
        with tempfile.TemporaryDirectory() as d:
            p = ibtfile.write(os.path.join(d, "a.ibt"), rows, var_list=[v for v in ibtfile.VARS if v[0] not in drop])
            return ibtcar.add(p, ibt.read(p)[1])

    def test_the_cars_own_lengths_come_from_driving_out_of_the_pits(self):
        k, b = self.read()[0]["rig"]["geo"]
        self.assertAlmostEqual(k, CAR["K"], delta=0.05)
        self.assertAlmostEqual(b, CAR["B"], delta=0.005)

    def test_the_driving_on_the_laps_own_grid(self):
        for lap in self.read():
            ch = lap["rig"]["ch"]
            self.assertEqual({len(x) for x in ch.values()}, {len(lap["ch"]["t"])})
            for i in range(0, len(ch["st"]), 7):
                p = i * STEP / ibtfile.L
                x = ibtfile.behaves(p, ibtfile.speed(p, 1.0), CAR, False)
                if 0.07 < p < 0.92:                                           # its pits are on the lap too
                    self.assertAlmostEqual(ch["st"][i], math.degrees(x["SteeringWheelAngle"]), delta=0.4)
                    self.assertAlmostEqual(ch["yr"][i], math.degrees(x["YawRate"]), delta=0.25)
                    self.assertAlmostEqual(ch["sl"][i], math.degrees(math.atan2(x["VelocityY"], x["VelocityX"])), delta=0.03)

    def test_the_numbers_of_the_whole_lap(self):
        rig = self.read()[1]["rig"]
        self.assertEqual({k: rig["heights"][k] for k in ("front", "rear", "low")}, {"front": 40.0, "rear": 56.0, "low": 3.0})
        self.assertAlmostEqual(rig["heights"]["low_d"], 0.5 * ibtfile.L, delta=15)
        self.assertEqual(rig["tyres"]["LF"], {"p": 180.0, "t": [80.0, 85.0, 90.0]})           # the outside first, left and right
        self.assertEqual(rig["tyres"]["RR"], {"p": 174.0, "t": [80.0, 85.0, 90.0]})
        self.assertTrue(20 < rig["abs_share"] < 80)                                              # the first of two braking zones
        self.assertNotIn("wet", rig)
        self.assertTrue(self.read(wet=True)[1]["rig"]["wet"])
        self.assertEqual(setups.validate(rig), {**rig, "heights": {**rig["heights"], "low_d": float(rig["heights"]["low_d"])}})

    def test_a_file_that_lacks_some_of_it_still_has_the_setup(self):
        for drop in (("YawRate",), ("VelocityY", "LFrideHeight"), ("LRtempM", "BrakeABSactive", "CFSRrideHeight"), ("PlayerTireCompound",)):
            rig = self.read(drop)[0]["rig"]
            self.assertEqual(rig["setup"], BASE)
            self.assertEqual("ch" in rig, not {"YawRate", "VelocityY"} & set(drop))
            self.assertEqual(("tyres" in rig, "heights" in rig), ("LRtempM" not in drop, "LFrideHeight" not in drop))
            setups.validate(rig)

    def test_without_slow_driving_it_doesn_t_say(self):
        rows, _ = ibtfile.drive(laps=2, car=CAR)
        with tempfile.TemporaryDirectory() as d:
            p = ibtfile.write(os.path.join(d, "a.ibt"), [r for r in rows if r["Speed"] > 21 or r["Lap"] > 1])
            laps = ibtcar.add(p, ibt.read(p)[1])
        self.assertTrue(laps)
        for lap in laps:
            self.assertIsNone(lap["rig"]["geo"])
            s = setups.summary(setups.validate(lap["rig"]))                       # the hub takes them from another file of the car
            self.assertEqual((s["drive"], "geo" in s), (True, False))


class Checked(unittest.TestCase):
    """setups.validate: what the hub takes of it."""

    def test_a_bad_part_is_left_out_and_the_rest_kept(self):
        good = turning(1)["rig"]
        full = setups.validate(good)
        self.assertEqual(set(full), set(good))
        short = {**good["ch"], "st": good["ch"]["st"][:-1]}
        for bad in ({"geo": 5}, {"geo": [50]}, {"geo": [50, "1"]}, {"geo": [500, 1.1]}, {"ch": []}, {"ch": {"st": [1]}}, {"ch": short}, {"ch": {**good["ch"], "sl": [float("nan")] * len(short["yr"])}},
                    {"heights": {"front": 40}}, {"heights": [1, 2]}, {"heights": {"front": 40, "rear": 50, "low": 3}}, {"abs_share": 120}, {"tyres": {"LF": {"p": 1, "t": [1, 2, 3]}}},
                    {"tyres": {**good["tyres"], "LF": {"p": 170, "t": [80, 85]}}}, {"tyres": {**good["tyres"], "LF": {"t": [80, 85, 90]}}}):
            part, = bad
            self.assertEqual(setups.validate({**good, **bad}), {k: v for k, v in full.items() if k != part}, str(bad)[:80])

    def test_driving_data_off_the_laps_grid_is_left_out(self):
        lap = turning(1)
        lap["rig"]["ch"] = {k: v[:-3] for k, v in lap["rig"]["ch"].items()}
        rig = validate(lap)["rig"]
        self.assertEqual((rig["setup"], "ch" in rig, "geo" in rig, "tyres" in rig), (BASE, False, True, True))
        lap = turning(1)
        lap["ch"].pop("ay")                                                 # nothing to hold it against
        self.assertNotIn("ch", validate(lap)["rig"])

    def test_a_newer_agents_is_kept_as_far_as_this_hub_knows_it(self):
        rig = setups.validate({**turning(1)["rig"], "v": setups.KNOWN_V + 1, "new": "thing"})
        self.assertEqual((rig["v"], "new" in rig), (setups.KNOWN_V, False))
        self.assertEqual(ibtcar.RIG_V, setups.KNOWN_V)


class Numbers(unittest.TestCase):
    def test_the_turns_and_their_names(self):
        found = handling.turns(validate(turning(1)))
        self.assertEqual([(t["name"], t["speed"], t["sign"]) for t in found], [(n, s, side) for n, s, _, _, side in TURNS])
        for t, (_, _, a, b, _) in zip(found, TURNS):
            self.assertTrue(a <= t["from"] * STEP <= a + 20 and b - 20 <= t["to"] * STEP <= b)

    def test_the_push_and_the_slide_it_has(self):
        push = {("slow", "in"): 4.0, ("slow", "mid"): 12.0, ("slow", "out"): 15.0, ("medium", "in"): 2.0, ("medium", "mid"): 6.0, ("medium", "out"): 8.0, ("fast", "out"): -3.0}
        slip = {k: 0.3 + i / 5 for i, k in enumerate(push)}
        s = side(*[turning(n, push, slip) for n in range(1, 7)])
        for what, truth, tol in (("front", push, 0.1), ("rear", slip, 0.02)):
            got = boxes(s, what)
            self.assertEqual(set(got), set(push))                              # nobody brakes in the fast bends: an empty box
            for k, x in truth.items():
                self.assertAlmostEqual(got[k]["mean"], x, delta=tol, msg=(what, k))
                self.assertEqual((got[k]["sd"], got[k]["laps"]), (0, 6))
        self.assertAlmostEqual(s["turns"][1]["front"]["mean"], -3.0, delta=0.1)
        self.assertEqual((s["front_mm"]["mean"], s["rear_mm"]["mean"], s["abs"]["mean"], s["low"]), (40.0, 56.0, 10.0, {"mm": 4.0, "at": 1500, "typical": 6.5}))
        self.assertEqual(s["tyres"]["LF"], {"p": 180.0, "t": [80.0, 85.0, 90.0]})

    def test_the_spread_is_the_one_over_the_laps(self):
        rnd = random.Random(4)
        got = boxes(side(*[turning(n, noise=0.15, rnd=rnd) for n in range(1, 61)]), "front")
        for k, x in got.items():
            self.assertAlmostEqual(x["sd"] / x["mean"], 0.15, delta=0.05, msg=k)

    def test_too_few_laps_give_no_number(self):
        self.assertEqual(boxes(side(*[turning(n) for n in range(1, handling.MIN_LAPS)]), "front"), {})

    def test_a_real_difference_shows_where_it_is_and_nowhere_else(self):
        rnd = random.Random(7)
        every = [(s, p) for s in ("slow", "medium") for p in handling.PHASES] + [("fast", "mid"), ("fast", "out")]
        a = side(*[turning(n, noise=0.12, rnd=rnd) for n in range(1, 11)])
        b = side(*[turning(n, {k: 6.0 if k == ("slow", "out") else 9.0 for k in every}, {k: 1.9 if k == ("slow", "out") else 1.2 for k in every}, noise=0.12, rnd=rnd) for n in range(1, 11)])
        g = handling.gaps(a, b)
        found = {(s, p, k): c[k] for s, row in g["table"].items() for p, c in row.items() for k in c if c[k]}
        self.assertEqual(found, {("slow", "out", "front"): -1, ("slow", "out", "rear"): 1})      # on b it pushes less and slides more
        self.assertIsNone(g["table"]["fast"]["in"]["front"])
        self.assertEqual(handling.less(a, b), [{"what": "front", "speed": "slow", "phase": "out", "mine": a["table"]["slow"]["out"]["front"]["mean"],
                                                "theirs": b["table"]["slow"]["out"]["front"]["mean"]}])
        self.assertEqual([x["what"] for x in handling.less(b, a)], ["rear"])

    def test_the_same_setup_twice_gives_hardly_ever_a_difference(self):
        """As noisy as real laps were (10-20 %): of many comparisons of a setup with itself, few boxes may say "different"."""
        rnd = random.Random(1)
        some = lambda n, mid=10.0: (lambda x: {"mean": statistics.fmean(x), "sd": statistics.stdev(x), "laps": n})([rnd.gauss(mid, 1.8) for _ in range(n)])
        for n in (5, 8, 20):
            wrong = sum(bool(handling.differs(some(n), some(n), "front")) for _ in range(4000)) / 4000
            self.assertTrue(0.002 < wrong < 0.008, (n, wrong))                        # once in 200 times, however few the laps
        self.assertGreater(sum(handling.differs(some(10, 14.0), some(10), "front") == 1 for _ in range(500)) / 500, 0.9)         # 40 % more is found
        self.assertEqual(handling.differs({"mean": 1.0, "sd": 0.0, "laps": 9}, {"mean": 1.04, "sd": 0.0, "laps": 9}, "rear"), 0)      # sure, but nobody feels it


class View(unittest.TestCase):
    """Hub.handling_view: which laps count, and what stands beside what."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub("k", self.tmp.name)
        self.addCleanup(self.hub.close)

    def add(self, *laps):
        for x in laps:
            self.hub.laps.add(x)

    def view(self, **kw):
        return self.hub.handling_view(**{"me": "Bas", **kw})

    def two(self):
        self.add(*[turning(n, noise=0.05, time=n / 50) for n in range(1, 8)],
                 *[turning(n, push=5.0, slip=2.0, noise=0.05, values=STIFF, start=1797600000, time=n / 50) for n in range(1, 8)])

    def test_the_last_two_setups_beside_each_other(self):
        self.two()
        v = self.view()
        new, old = setups.setup_id(STIFF), setups.setup_id(BASE)
        self.assertEqual(v["sel"], {"track": "testring full", "car": "ferrari296gt3", "driver": "Bas", "a": new, "b": old})
        self.assertEqual([(s["id"], s["label"], s["laps"]) for s in v["setups"]], [(new, "base (2)", 7), (old, "base", 7)])
        self.assertEqual([s["label"] for s in v["setups"]], [s["label"] for s in self.hub.setup_view()["setups"]])          # the same names on both pages
        self.assertEqual({v["gaps"]["table"][s][p][k] for s, p in (("slow", "out"), ("medium", "mid"), ("fast", "out")) for k in ("front",)}, {1})      # a to b: it pushes more
        self.assertEqual({v["gaps"]["turns"][i]["rear"] for i in range(5)}, {-1})
        self.assertEqual([(t["name"], t["speed"]) for t in v["turns"]], [(n, s) for n, s, _, _, _ in TURNS])
        self.assertEqual((v["conditions"], v["mates"]), ([], []))
        self.assertGreater(len(v["map"]["points"]), 200)
        json.dumps(v)

    def test_picking(self):
        self.two()
        new, old = setups.setup_id(STIFF), setups.setup_id(BASE)
        self.assertEqual([self.view(a=a, b=b)["sel"][k] for a, b, k in ((old, None, "b"), (old, "none", "b"), (old, old, "b"), ("nope", old, "a"), (None, old, "a"))], [new, None, new, new, new])
        v = self.view(a=old, b="none")
        self.assertEqual((list(v["sides"]), v["gaps"]), (["a"], None))
        self.assertEqual(self.view(driver="Jim")["sel"]["driver"], "Bas")                  # never drove here

    def test_which_laps_count(self):
        self.add(*[turning(n, time=n / 100) for n in range(1, 5)], turning(5, warm=0.95), turning(6, time=4.0), turning(7, off_s=3.0), turning(8, incidents=4))
        old = turning(9)
        for k in ("geo", "ch", "tyres", "heights"):
            old["rig"].pop(k)
        wet = turning(10)
        wet["rig"]["wet"] = True
        self.add(old, wet)
        v = self.view()
        self.assertEqual({k: v["sides"]["a"][k] for k in ("laps", "left_out", "numbers")}, {"laps": 4, "left_out": {"old": 1, "wet": 1, "cold": 1, "slow": 1}, "numbers": None})
        self.assertEqual((v["sel"]["b"], v["gaps"], v["need"]), (None, None, 5))
        self.add(turning(11))
        self.assertEqual(self.view()["sides"]["a"]["numbers"]["table"]["slow"]["in"]["front"]["laps"], 5)

    def test_a_setup_with_too_few_laps_doesn_t_come_up_by_itself(self):
        self.two()
        self.add(*[turning(n, values=change(BASE, RarbSetting="5"), start=1797700000) for n in (1, 2)])
        v = self.view()
        self.assertEqual((v["setups"][0]["laps"], v["sel"]["a"]), (2, setups.setup_id(STIFF)))
        v = self.view(a=v["setups"][0]["id"])
        self.assertEqual((v["sides"]["a"]["numbers"], v["gaps"], v["mates"]), (None, None, []))
        self.assertTrue(v["sides"]["b"]["numbers"])

    def test_what_else_wasnt_the_same_is_said(self):
        self.add(*[turning(n, time=n / 50) for n in range(1, 7)],
                 *[turning(n, values=STIFF, start=1797600000, time=n / 50, fuel=90.0, track_temp=40.0, bias=52.0) for n in range(1, 7)])
        self.assertEqual(self.view()["conditions"], [{"what": "fuel", "a": 90, "b": 60, "unit": "L"}, {"what": "track temperature", "a": 40, "b": 27, "unit": "°C"},
                                                     {"what": "Brake bias", "a": [52.0, 52.0], "b": [50.0, 50.0], "unit": "%"}])

    def test_a_teammate_on_the_same_setup(self):
        self.add(*[turning(n, slip=2.0, noise=0.05, time=n / 50) for n in range(1, 8)],
                 *[turning(n, noise=0.05, driver="Jim", time=n / 50) for n in range(1, 8)],
                 *[turning(n, driver="Tom") for n in range(1, 4)])                         # too few laps
        mates = self.view()["mates"]
        self.assertEqual([(m["driver"], m["laps"], {x["what"] for x in m["less"]}) for m in mates], [("Jim", 7, {"rear"})])
        self.assertEqual([m["less"] for m in self.view(driver="Jim")["mates"]], [[]])

    def test_nothing_to_show_yet(self):
        v = self.view()
        self.assertEqual((v["sel"], v["sides"], v["known"]), (None, {}, 0))
        self.add(*[{**turning(n), "rig": {k: x for k, x in turning(n)["rig"].items() if k not in ("ch", "geo")}} for n in range(1, 9)])      # from before this
        v = self.view()
        self.assertEqual((v["sel"], v["options"], v["known"]), (None, [], 8))
        self.add(turning(9, off_s=4.0))                                       # nothing to learn from
        self.assertIsNone(self.view()["sel"])
        self.add(turning(10))
        v = self.view()
        self.assertEqual((v["sel"]["driver"], v["sides"]["a"]["laps"], v["sides"]["a"]["left_out"]), ("Bas", 1, {"old": 8}))

    def test_the_cars_lengths_are_the_middle_of_its_files(self):
        for i, k in enumerate((48.0, 50.0, 57.0)):
            lap = turning(1, start=1797500000 + i)
            lap["rig"]["geo"] = [k, 1.1]
            self.add(lap)
        other = turning(1, car_path="bmwm4gt3")
        other["rig"]["geo"] = [46.0, 1.2]
        self.add(other)
        index = self.hub.laps.list()
        self.assertEqual((handling.geometry(index, "ferrari296gt3"), handling.geometry(index, "ferrari296gt3", "Bas"), handling.geometry(index, "ferrari296gt3", "Jim")), ((50.0, 1.1),) * 3)
        self.assertIsNone(handling.geometry(index, "porsche992rgt3"))
        lap = turning(1, driver="Jim")
        lap["rig"]["geo"] = [35.0, 1.1]                                      # his wheel turns less for the same corner
        self.add(lap)
        self.assertEqual([handling.geometry(self.hub.laps.list(), "ferrari296gt3", n)[0] for n in ("Bas", "Jim", "Tom")], [49.0, 35.0, 49.0])

    def test_a_teammate_with_another_steering_ratio_isnt_pushing_less(self):
        laps = [turning(n, noise=0.05, time=n / 50) for n in range(1, 8)]
        for n in range(1, 8):
            x = turning(n, noise=0.05, driver="Jim", time=n / 50)
            v, rig = x["ch"]["v"], x["rig"]
            rig["ch"]["st"] = [st - 15 * yr / (s / 3.6) for st, yr, s in zip(rig["ch"]["st"], rig["ch"]["yr"], v)]
            rig["geo"] = [35.0, 1.1]
            laps.append(x)
        self.add(*laps)
        self.assertEqual([m["less"] for m in self.view()["mates"]], [[]])

    def test_a_car_whose_lengths_nobody_s_file_says(self):
        for n in range(1, 8):
            x = turning(n)
            x["rig"]["geo"] = None
            self.add(x)
        v = self.view()
        self.assertEqual((v["sel"]["driver"], v["setups"][0]["laps"], v["sides"]), ("Bas", 7, {}))
        self.add(turning(1, driver="Jim"))                                   # one file of the car is enough
        self.assertTrue(self.view()["sides"]["a"]["numbers"])

    def test_the_index_says_it_again_after_a_restart(self):
        self.two()
        before = self.view()
        os.remove(os.path.join(self.tmp.name, "laps", "index.json"))
        again = Hub("k", self.tmp.name)
        self.addCleanup(again.close)
        self.assertEqual(again.handling_view(me="Bas"), before)

    def test_a_deleted_lap_is_gone_from_the_numbers(self):
        self.add(*[turning(n, time=n / 50) for n in range(1, 7)])
        self.assertEqual(self.view()["sides"]["a"]["laps"], 6)
        for s in self.hub.laps.list()[:2]:
            self.hub.laps.delete(s["id"])
        self.assertEqual({k: self.view()["sides"]["a"][k] for k in ("laps", "numbers")}, {"laps": 4, "numbers": None})

    def test_over_http(self):
        self.two()
        srv, url = start_server(self.hub)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def get(**headers):
            req = urllib.request.Request(url + "/api/handling?driver=Bas&b=none", headers={"X-Team-Key": "k", **headers})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read()), r.headers["ETag"]
            except urllib.error.HTTPError as e:
                return e.code, None, None
        code, v, etag = get()
        self.assertEqual((code, v["sel"]["b"], v["sides"]["a"]["laps"]), (200, None, 7))
        self.assertEqual(get(**{"If-None-Match": etag})[0], 304)
        self.assertEqual(get(**{"X-Team-Key": "wrong"})[0], 401)


if __name__ == "__main__":
    unittest.main()
