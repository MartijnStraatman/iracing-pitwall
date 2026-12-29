"""The stint plan (planner.py): the stints on made-up numbers, what the hub's own laps say, the store
and its endpoints."""
import contextlib
import io
import json
import os
import random
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import planner                                # noqa: E402
import simulate_team as S                     # noqa: E402
from hub import Hub                           # noqa: E402
from notify import Detector, Event, Notifier  # noqa: E402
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


    def test_the_switch(self):
        self.assertFalse(planner.validate({**self.doc, "live": "yes"})["live"])                       # only a real true
        ids = [self.call("POST", "/api/plans", {"doc": {**self.doc, "start": T0 + d}})[1]["id"] for d in (0, 600, 86400 * 7)]
        try:
            live = lambda: [self.hub.plans.get(i)["doc"]["live"] for i in ids]
            self.assertEqual(live(), [False] * 3)
            self.assertEqual(self.call("POST", f"/api/plans/{ids[2]}/live", {"on": True})[0], 200)
            code, p = self.call("POST", f"/api/plans/{ids[0]}/live", {"on": True})
            self.assertEqual((code, p["doc"]["live"], p["version"]), (200, True, 2))
            self.call("POST", f"/api/plans/{ids[1]}/live", {"on": True})                              # the same race: the other goes off
            self.assertEqual(live(), [False, True, True])
            self.call("POST", f"/api/plans/{ids[1]}/live", {"on": False})
            self.assertEqual(live(), [False, False, True])
            self.assertEqual(self.call("POST", f"/api/plans/{ids[1]}/live", {"on": 1})[0], 400)
            self.assertEqual(self.call("POST", "/api/plans/nope/live", {"on": True})[0], 404)
            self.assertEqual(self.call("POST", f"/api/plans/{ids[1]}/live", {"on": True}, key="wrong")[0], 401)
        finally:
            for i in ids:
                self.hub.plans.delete(i)


class Place(unittest.TestCase):
    """Which stint of the plan the car is in after its stops."""

    def test_place(self):
        swap = lambda a, b: {"driver_in": a, "driver_out": b, "swap": a != b}
        order = ["A", "B", "B", "A"]
        self.assertEqual(planner.place([], order), 0)
        self.assertEqual(planner.place([swap("A", "B")], order), 1)
        self.assertEqual(planner.place([swap("A", "B"), swap("B", "B")], order), 2)           # B's second stint
        self.assertEqual(planner.place([swap("A", "A")], order), 0)                           # an extra stop: B is still next
        self.assertEqual(planner.place([swap("A", "A"), swap("A", "B")], order), 1)
        self.assertEqual(planner.place([swap("A", "C")], order), 1)                           # someone else took B's turn
        self.assertEqual(planner.place([{"driver_out": None}] * 5, order), 5)


class InTheRace(unittest.TestCase):
    """The simulated race with a plan followed from the start: what the Car page and the messages say, against
    what happened. The plan's own numbers are off (fuel too high), so its stints end before the car's do."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.seen, cls.events, cls.hub_box, state = [], [], [None], {"t": -1e9}
        cls.pits = []
        real = S.Hub

        class Watched(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                cls.hub_box[0], cls.det = self, Detector(self.data_dir)

            def push(self, msgs):
                """In a stop, look after each PC's messages: a page can ask between the two."""
                out, race = super().push(msgs), state.get("race")
                if msgs and race and race.team.state in ("stall", "lane_out") and self.cars:
                    v = self.state()["cars"][0]
                    cls.pits.append((race.t, race.team.state, len(race.truth_stops), v["stint_plan"], v["race"].get("our_prog"),
                                     v["race"].get("on_pit_road"), v["in_pits"], v["meta"].get("current_driver")))
                return out

        def tick(race):
            hub, state["race"] = cls.hub_box[0], race
            if race.t - state["t"] < 10 or not hub.cars:
                return
            state["t"] = race.t
            if "pid" not in state:
                m = next(iter(hub.cars.values())).meta
                state["pid"], _ = hub.plans.put({
                    "track": hub._track_key(m["track"], m["track_path"]), "car": hub.fuel.catalog.car_key(m.get("car_path") or m["car_name"]),
                    "start": time.time(), "minutes": S.RACE_S / 60, "live": True,
                    "drivers": [{"name": n, "dry": {"lap": 96.5, "fpl": 2.9}} for _, n in S.DRIVERS]})
                cls.pid = state["pid"]
            cls.events += [(race.t, e) for e in cls.det.scan(hub)]
            cars = hub.state()["cars"]
            if cars and not race.finished:
                cls.seen.append((race.t, race.team.progress, len(race.truth_stops), cars[0]["stint_plan"], cars[0]["plan"], cars[0]["in_pits"]))
        S.Hub = Watched
        try:
            cls.race, cls.hub, _ = S.run(fast=True, data_dir=os.path.join(cls.tmp.name, "hub"), tick=tick)
        finally:
            S.Hub = real

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        cls.tmp.cleanup()

    def on_track(self):
        return [x for x in self.seen if x[3] and x[3].get("stints") and not x[3].get("in_pits") and not x[5] and x[1] > 0]

    def test_ends_at_the_box_lap(self):
        rows = [x for x in self.on_track() if x[4].get("status") == "stop"]
        self.assertGreater(len(rows), 300)
        for t, prog, _, sp, pl, _ in rows:
            self.assertEqual(sp["stints"][0]["last"], pl["box_lap"], f"at {t:.0f} s")
        for t, prog, _, sp, pl, _ in self.on_track():
            if pl.get("status") == "to_finish":
                self.assertIsNone(sp["next"], f"at {t:.0f} s")

    def test_who_is_next(self):
        truth = [s["driver_out"] for s in self.race.truth_stops]
        for t, prog, n, sp, _, _ in self.on_track():
            laps = [(s["first"], s["last"]) for s in sp["stints"]]
            self.assertTrue(all(a[1] + 1 == b[0] for a, b in zip(laps, laps[1:])), laps)
            self.assertLessEqual(laps[0][0], prog + 1.1)
            if sp["next"] and n < len(truth) and sp["stints"][0]["n"] == n + 1:
                self.assertEqual((sp["next"]["driver"], sp["next"]["swap"]), (truth[n], True), f"at {t:.0f} s")
            self.assertEqual(sp["issues"], [], f"at {t:.0f} s")

    def test_all_through_a_stop(self):
        """From the pit entry to the exit, the swap in between too: who gets in stays what it was."""
        truth, rows = [s["driver_out"] for s in self.race.truth_stops], self.pits
        self.assertGreater(len(rows), 200)
        wrong = [(round(t, 1), where, sp.get("in_pits"), sp.get("next"), *more) for t, where, n, sp, *more in rows
                 if not sp.get("in_pits") or sp["next"]["driver"] != truth[n - 1]]
        self.assertEqual(wrong[:5], [], f"{len(wrong)} of {len(rows)}")

    def test_messages(self):
        got = [(t, e) for t, e in self.events if e.kind == "next_driver"]
        self.assertEqual([e.about for _, e in got], [s["driver_out"] for s in self.race.truth_stops])
        came_in = [x["t_in"] for x in next(iter(self.hub.cars.values())).stint_stops()]
        for (t, e), stop, t_in in zip(got, self.race.truth_stops, came_in):
            self.assertAlmostEqual(t_in - t, 15 * 60, delta=150)
            self.assertIn(f"boxes at the end of lap {stop['lap']}", e.short)

    def test_the_page_keeps_the_plan(self):
        """Its stints are the plan's, not changed by the laps of the race itself."""
        first = self.seen[0][3]
        view = self.hub.plan_view(self.pid)
        self.assertEqual([s["driver"] for s in view["dry"]["stints"]][:3], [s["driver"] for s in first["stints"]][:3])


class Follow(unittest.TestCase):
    """Changes during the race, on the simulated race driven to lap 20."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub("k", self.tmp.name)
        self.addCleanup(self.hub.close)
        drive(S.TeamRace(), self.hub, 20)
        self.car = next(iter(self.hub.cars.values()))
        m, now = self.car.meta, time.time()
        self.a, self.b = [n for _, n in S.DRIVERS]
        self.doc = {"track": self.hub._track_key(m["track"], m["track_path"]), "car": self.hub.fuel.catalog.car_key(m.get("car_path") or m["car_name"]),
                    "start": now, "minutes": 180, "live": True, "drivers": [{"name": n} for n in (self.a, self.b, "Cas")]}

    def plan(self, **kw):
        for x in self.hub.plans.list():
            self.hub.plans.delete(x["id"])
        self.pid, _ = self.hub.plans.put({**self.doc, **kw})
        return self.now()

    def now(self):
        return self.hub.state()["cars"][0]["stint_plan"]

    def test_only_when_switched_on_and_only_its_race(self):
        self.assertIsNone(self.now())
        off = self.plan(live=False)
        self.assertEqual((off["live"], "stints" in off), (False, False))
        self.hub.plans.set_live(self.pid, True)
        self.assertTrue(self.now()["stints"])
        self.hub.plans.set_live(self.pid, False)
        self.assertNotIn("stints", self.now())
        self.assertIsNone(self.plan(start=time.time() + 86400))
        self.assertIsNone(self.plan(track="spa 2024 up"))
        self.assertIsNone(self.plan(car="porsche992rgt3"))
        self.car.meta["session_type"] = "Practice"
        self.assertIsNone(self.plan())

    def test_what_is_set(self):
        sp = self.plan(stints={"dry": [{"laps": 25}, {"driver": "Cas"}, {"driver": self.a, "laps": 12}]})
        s = sp["stints"]
        self.assertEqual((s[0]["driver"], s[0]["first"], s[0]["last"]), (self.a, 1, 25))      # earlier than the box lap: a swap
        self.assertEqual([x["driver"] for x in s[1:3]], ["Cas", self.a])
        self.assertEqual(s[2]["laps"], 12)
        box = self.hub.state()["cars"][0]["plan"]["box_lap"]
        self.assertEqual(self.plan(stints={"dry": [{"laps": 60}]})["stints"][0]["last"], box)  # the tank wins
        self.assertEqual(self.plan(stints={"dry": [{"laps": 10}]})["stints"][0]["last"], box)  # over it already

    def test_the_plan_page_without_practice(self):
        self.plan()                                                              # its only laps here are the race's own
        view = self.hub.plan_view(self.pid)
        self.assertTrue(view["dry"]["stints"])
        self.assertEqual(view["race"], {"car": self.car.key, "at": {"dry": 0, "wet": 0}})
        self.assertEqual(self.now()["planned_last"], view["dry"]["stints"][0]["last"])

    def test_who_is_there(self):
        now = time.time()
        t = self.car.race_t - self.car.race["green_t"]
        gone = {"drivers": [{"name": self.a}, {"name": self.b, "to": now - t + 300}, {"name": "Cas"}]}
        self.assertEqual(self.plan(**gone)["next"]["driver"], "Cas")

    def test_a_driver_who_isnt_in_the_plan(self):
        sp = self.plan(drivers=[{"name": self.b}, {"name": "Cas"}])
        self.assertEqual((sp["driver"], sp["in_plan"]), (self.a, False))
        self.assertIn(sp["next"]["driver"], (self.b, "Cas"))
        self.assertEqual(self.plan(drivers=[])["missing"], ["Add at least one driver."])

    def test_in_the_pits_it_stays(self):
        before = self.plan()
        self.car.stops.append({"id": 9, "t_in": self.car.race_t, "t_out": None, "driver_in": self.a})
        sp = self.now()
        self.assertTrue(sp["in_pits"])
        self.assertEqual(sp["next"], before["next"])

    def test_told_again_when_the_plan_changes(self):
        det = Detector(self.tmp.name)
        self.plan(stints={"dry": [{}, {"driver": self.b}]})
        kinds = lambda: [(e.about, e.title) for e in det.scan(self.hub) if e.kind == "next_driver"]
        self.assertEqual(kinds(), [])                                            # still more than 15 minutes
        self.hub.plans.put({**self.doc, "stints": {"dry": [{"laps": 25}, {"driver": self.b}]}}, self.pid, 1)
        got = kinds()
        self.assertEqual([a for a, _ in got], [self.b])
        self.assertIn("You drive next", got[0][1])
        self.assertEqual(kinds(), [])
        self.hub.plans.put({**self.doc, "stints": {"dry": [{"laps": 25}, {"driver": "Cas"}]}}, self.pid, 2)
        self.assertEqual([a for a, _ in kinds()], [self.b, "Cas"])
        self.assertEqual(Detector(self.tmp.name).seen[self.car.key]["@next"][1], "Cas")      # kept over a restart
        self.hub.plans.put({**self.doc, "stints": {"dry": [{"laps": 25}, {"driver": self.b}]}}, self.pid, 3)
        self.assertEqual([a for a, _ in kinds()], ["Cas", self.b])                            # back again: told again
        self.hub.plans.set_live(self.pid, False)
        self.assertEqual(kinds(), [])

    def test_only_to_the_driver(self):
        class Acc:
            def subscribers(self, tid, kind):
                return [{"user": 1, "name": "x", "iracing": "Cas", "email": "c@x", "url": "", "channels": {"email"}},
                        {"user": 2, "name": "cas", "iracing": "", "email": "n@x", "url": "", "channels": {"email"}},
                        {"user": 3, "name": "Bas", "iracing": "Bas", "email": "b@x", "url": "", "channels": {"email"}}]
        n = Notifier(type("T", (), {"accounts": Acc()})(), mailer=object())
        n.dispatch(1, self.hub, Event("next_driver", "k", "c", "t", "b", "s", about="Cas"))
        self.assertEqual([s["email"] for s in n.jobs.get_nowait()[2]], ["c@x", "n@x"])


if __name__ == "__main__":
    unittest.main()
