"""The stint plan (planner.py): the stints on made-up numbers, what the hub's own laps say, the store
and its endpoints."""
import contextlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import planner                                # noqa: E402
import simulate_team as S                     # noqa: E402
from hub import Hub                           # noqa: E402
from test_hub import drive, start_server      # noqa: E402

T0 = 1_800_000_000
NO_NUMS = {"drivers": {}, "stops": [], "stops_here": False}


def driver(name, lap=106.0, fpl=3.16, a=None, b=None):
    """a, b: available from and until, in minutes after the start."""
    return {"name": name, "from": None if a is None else T0 + a * 60, "to": None if b is None else T0 + b * 60,
            "dry": {"lap": lap, "fpl": fpl}, "wet": {"lap": None, "fpl": None}}


def make(drivers, stints=(), **kw):
    doc = {"track": "t", "car": "c", "start": T0, "minutes": 180, "tank": 100, "pit_loss": 55, "formation": 0,
           "drivers": drivers, "stints": {"dry": list(stints)}, **kw}
    doc = planner.validate(doc)
    return doc, planner.fill_in(doc, NO_NUMS)


def plan(drivers, stints=(), cond="dry", **kw):
    return planner.schedule(*make(drivers, stints, **kw), cond)


class Stints(unittest.TestCase):
    def check(self, out, doc, nums, cond="dry"):
        """What must hold for any plan nobody pinned: the laps join up, the fuel lasts, the clock is run out."""
        tank, t, lap_no = nums["base"]["tank"]["v"], doc["start"], 0
        end, fuel = doc["start"] + doc["minutes"] * 60, None
        for i, s in enumerate(out["stints"]):
            n = {k: v["v"] for k, v in nums["drivers"][s["driver"]][cond].items()}
            self.assertEqual(s["first"], lap_no + 1)
            self.assertEqual(s["last"] - s["first"] + 1, s["laps"])
            lap_no = s["last"]
            self.assertAlmostEqual(s["to"] - s["from"], s["laps"] * n["lap"], delta=1.5)
            self.assertGreaterEqual(s["from"], t)
            t = s["to"]
            fuel = tank - (nums["base"]["formation"]["v"] * n["fpl"]) if i == 0 else fuel
            fuel -= s["laps"] * n["fpl"]
            self.assertGreaterEqual(fuel, doc["reserve"] * n["fpl"] - 0.1 * (i + 2), f"stint {i + 1} runs dry")
            if s["add"] is not None:
                fuel += s["add"]
                self.assertLessEqual(fuel, tank + 0.1 * (i + 2))      # (the plan rounds to 0.1 L)
        self.assertIsNone(out["stints"][-1]["add"])
        self.assertGreaterEqual(t, end - 1)                                     # the clock ran out ...
        if out["stints"][-1]["laps"] > 1:                                       # ... during the last lap, or in the pits before it
            self.assertLess(out["stints"][-1]["to"] - n["lap"], end + 1)

    def test_three_hours(self):
        out = plan([driver("A"), driver("B")])
        self.assertEqual([(s["driver"], s["first"], s["last"]) for s in out["stints"]],
                         [("A", 1, 31), ("B", 32, 62), ("A", 63, 93), ("B", 94, 101)])
        self.assertEqual((out["laps"], out["stops"], out["issues"]), (101, 3, []))
        adds = [s["add"] for s in out["stints"]]
        self.assertAlmostEqual(adds[0], 98.0, delta=0.1)
        self.assertAlmostEqual(adds[2], 9 * 3.16 - (100 - 31 * 3.16), delta=0.1)      # to the flag and a lap more
        self.assertEqual(out["skip"]["stops"], 2)
        self.assertGreater(3.16, out["skip"]["fpl"])
        saved = plan([driver("A", fpl=out["skip"]["fpl"] - 0.01), driver("B", fpl=out["skip"]["fpl"] - 0.01)])
        self.assertEqual(saved["stops"], 2)                                          # what it says works

    def test_any_race_adds_up(self):
        rng = random.Random(4)
        for _ in range(1500):
            ds = [driver(f"D{i}", rng.uniform(60, 500), rng.uniform(1.5, 14)) for i in range(rng.randint(1, 5))]
            doc, nums = make(ds, minutes=rng.choice([45, 90, 180, 360, 1440]), tank=rng.uniform(60, 120), pit_loss=rng.uniform(30, 90),
                             formation=rng.choice([0, 1.25]), split=rng.choice(["full", "even"]))
            out = planner.schedule(doc, nums)
            if any("More than" in x["text"] for x in out["issues"]):              # five laps on a tank for 24 hours
                self.assertEqual(len(out["stints"]), planner.MAX_STINTS)
                continue
            self.check(out, doc, nums)
            self.assertEqual(sum(d["laps"] for d in out["drivers"]), out["laps"])

    def test_even_stints_make_no_more_stops(self):
        ds = [driver("A"), driver("B")]
        full, even = plan(ds), plan(ds, split="even")
        self.assertEqual(even["stops"], full["stops"])
        laps = [s["laps"] for s in even["stints"]]
        self.assertLessEqual(max(laps) - min(laps), 2)
        self.assertEqual(even["laps"], full["laps"])

    def test_what_is_set_stays(self):
        out = plan([driver("A"), driver("B")], [{"driver": "B"}, {"laps": 20}, {"driver": "B", "laps": 25}])
        s = out["stints"]
        self.assertEqual([(x["driver_set"], x["laps_set"]) for x in s[:3]], [(True, False), (False, True), (True, True)])
        self.assertEqual((s[0]["driver"], s[1]["laps"], s[2]["driver"], s[2]["laps"]), ("B", 20, "B", 25))
        self.assertEqual(out["laps"], 101)
        too_long = plan([driver("A")], [{"laps": 40}])
        self.assertIn("40 laps don't fit in the tank, 31 do", too_long["issues"][0]["text"])

    def test_who_is_there(self):
        # C leaves after an hour: drives first though last in the list, and isn't planned after
        out = plan([driver("A"), driver("B"), driver("C", b=60)])
        self.assertEqual([s["driver"] for s in out["stints"]].index("C"), 0)
        self.assertEqual(sum(s["driver"] == "C" for s in out["stints"]), 1)
        self.assertEqual(out["issues"], [])
        out = plan([driver("A"), driver("B", a=90)])                              # B comes later
        self.assertNotIn("B", [s["driver"] for s in out["stints"][:2]])
        out = plan([driver("A", b=100)])                                          # and nobody to take over
        self.assertTrue(any("isn't available" in x["text"] for x in out["issues"]))

    def test_limits(self):
        out = plan([driver("A"), driver("B", a=160)], max_row=1, min_laps=20)
        text = " ".join(x["text"] for x in out["issues"])
        self.assertIn("in a row", text)
        self.assertIn("B drives 8 laps, the least is 20", text)
        self.assertIn("B doesn't drive", " ".join(x["text"] for x in plan([driver("A"), driver("B")], minutes=40)["issues"]))

    def test_missing_numbers(self):
        self.assertEqual(plan([])["missing"], ["Add at least one driver."])
        self.assertEqual(plan([driver("A"), driver("B", lap=None, fpl=None)])["missing"], ["B: enter a lap time and fuel per lap."])

    def test_wet_is_a_plan_of_its_own(self):
        doc, nums = make([driver("A"), driver("B")], [{"driver": "B"}])
        dry, wet = planner.schedule(doc, nums), planner.schedule(doc, nums, "wet")
        self.assertEqual((dry["stints"][0]["driver"], wet["stints"][0]["driver"]), ("B", "A"))
        self.assertLess(wet["laps"], dry["laps"])
        self.assertEqual(nums["drivers"]["A"]["wet"]["lap"]["from"], "estimated from dry")
        self.check(wet, doc, nums, "wet")


class Validate(unittest.TestCase):
    def test_refused(self):
        ok = {"track": "t", "car": "c", "start": T0, "minutes": 180}
        planner.validate(ok)
        for bad in ({"start": None}, {"minutes": 5}, {"minutes": "180"}, {"track": ""}, {"tank": float("nan")}, {"tank": True},
                    {"drivers": [{"name": "a"}, {"name": "A"}]}, {"drivers": [{"name": " "}]}, {"max_row": 1.5},
                    {"stints": {"dry": [{"laps": 0}]}}, {"drivers": [{"name": str(i)} for i in range(13)]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                planner.validate({**ok, **bad})
        with self.assertRaises(ValueError):
            planner.validate([])


class OnTheHub(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.hub = Hub("k", cls.tmp.name)
        cls.race = S.TeamRace()
        drive(cls.race, cls.hub, 45)                                             # both drivers and one stop
        cls.srv, cls.url = start_server(cls.hub)
        m = next(iter(cls.hub.cars.values())).meta
        cls.doc = {"track": cls.hub._track_key(m["track"], m["track_path"]), "car": cls.hub.fuel.catalog.car_key(m.get("car_path") or m["car_name"]),
                   "start": T0, "minutes": 180, "drivers": [{"name": n} for _, n in S.DRIVERS]}

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.hub.close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, key="k"):
        req = urllib.request.Request(self.url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Team-Key": key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_numbers_from_our_laps(self):
        code, p = self.call("POST", "/api/plans", {"doc": self.doc})
        self.assertEqual(code, 200, p)
        for _, name in S.DRIVERS:
            n = p["numbers"]["drivers"][name]["dry"]
            self.assertTrue(n["lap"]["from"].endswith("laps"), n)
            truth = [l for l in self.hub.drivers()["tracks"][0]["drivers"] if l["driver"] == name][0]
            self.assertAlmostEqual(n["lap"]["v"], truth["avg"], delta=0.01)
            self.assertTrue(2.5 < n["fpl"]["v"] < 3.3, n)
        self.assertEqual(p["numbers"]["base"]["pit_loss"]["from"], "your races here")
        self.assertTrue(40 < p["numbers"]["base"]["pit_loss"]["v"] < 110, p["numbers"]["base"])
        self.assertTrue(p["dry"]["stops"] >= 2)
        self.assertEqual(p["dry"]["issues"], [])
        self.call("DELETE", f"/api/plans/{p['id']}")

    def test_save_conflict_delete(self):
        self.assertEqual(self.call("GET", "/api/plans", key="wrong")[0], 401)
        self.assertEqual(self.call("POST", "/api/plans", {"doc": {}})[0], 400)
        for x in self.hub.plans.list():
            self.hub.plans.delete(x["id"])
        _, p = self.call("POST", "/api/plans", {"doc": self.doc})
        path = f"/api/plans/{p['id']}"
        code, q = self.call("PUT", path, {"doc": {**p["doc"], "stints": {"dry": [{"driver": S.DRIVERS[1][1]}]}}, "base": p["version"]})
        self.assertEqual((code, q["dry"]["stints"][0]["driver"], q["dry"]["stints"][0]["driver_set"]), (200, S.DRIVERS[1][1], True))
        self.assertEqual(self.call("PUT", path, {"doc": p["doc"], "base": p["version"]})[0], 409)      # someone else was first
        code, lst = self.call("GET", "/api/plans")
        self.assertEqual((code, [x["id"] for x in lst["plans"]]), (200, [p["id"]]))
        self.assertEqual(sorted(lst["names"]), sorted(n for _, n in S.DRIVERS))
        self.assertEqual(planner.PlanStore(self.tmp.name).get(p["id"])["doc"], q["doc"])              # after a restart
        self.assertEqual(self.call("DELETE", path)[0], 200)
        for method, body in (("GET", None), ("DELETE", None), ("PUT", {"doc": p["doc"], "base": 2})):
            self.assertEqual(self.call(method, path, body)[0], 404)

    def test_a_broken_file_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "plans.json"), "w") as f:
                f.write("{oops")
            with contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(planner.PlanStore(d).list(), [])
            self.assertIn("kept as plans.json.bad", said.getvalue())
            self.assertTrue(os.path.exists(os.path.join(d, "plans.json.bad")))


if __name__ == "__main__":
    unittest.main()
