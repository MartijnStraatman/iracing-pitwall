"""Where we come out of a stop (board.rejoin; TeamCar.fill_rate, stop_loss, rejoin) and the team's
incidents against the race's limits (the agent's limits, TeamCar.incidents), on made-up numbers and
on the simulated race: the prediction made as the car comes in against where it really came out."""
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulate_team as S          # noqa: E402
from agent import inc_limit         # noqa: E402
from board import rejoin            # noqa: E402
from teamcore import TeamCar        # noqa: E402


def row(idx, prog, cls="GT3", lap=100.0, us=False):
    return {"idx": idx, "prog": prog, "cls": cls, "avg5": lap, "lap_s": lap, "us": us, "num": str(idx),
            "team": f"Team {idx}", "driver": f"D{idx}", "on_pit": False, "in_stall": False}


class WhereWeComeOut(unittest.TestCase):
    """Us at 10.50 laps, 100 s a lap; a stop that costs 30 s puts our ghost at 10.20."""

    ROWS = [row(1, 10.60), row(3, 10.50, us=True), row(2, 10.30), row(4, 10.00), row(5, 9.21),
            row(6, 10.215, cls="GTP"), row(7, 10.12, cls="GTP")]

    def test_position_and_the_cars_around(self):
        r = rejoin(self.ROWS, 30.0, 100.0)
        self.assertAlmostEqual(r["ghost"], 10.20)
        self.assertEqual((r["pos_now"], r["pos"]), (2, 4))           # 2 and the GTP 6 get past
        self.assertEqual((r["cpos_now"], r["cpos"]), (2, 3))         # in our class only 2
        self.assertEqual((r["ahead"]["idx"], r["ahead"]["gap_s"]), (2, 10.0))
        self.assertEqual((r["behind"]["idx"], r["behind"]["gap_s"]), (4, 20.0))
        self.assertEqual(r["after"], {"cls": 2, "all": 6})           # the Race tab's ghost row goes after these
        # on the road, whatever the laps: the GTP 1.5 s ahead, the lapped 5 1 s ahead; 7 is 8 s behind
        self.assertEqual([(t["idx"], t["gap_s"]) for t in r["traffic"]], [(6, 1.5), (5, 1.0)])

    def test_later_the_others_at_their_pace(self):
        rows = [dict(x) for x in self.ROWS] + [row(8, 10.48, lap=80.0)]   # 2 s behind us, 20 s a lap faster
        now = rejoin(rows, 30.0, 100.0)
        later = rejoin(rows, 30.0, 100.0, ahead_s=100.0)               # a lap from now
        self.assertEqual(now["cpos_now"], 2)
        self.assertEqual(later["cpos_now"], 3)                         # 8 got past by then
        self.assertEqual(later["ghost"], 11.20)

    def test_nothing_without_our_car(self):
        self.assertIsNone(rejoin([r for r in self.ROWS if not r["us"]], 30.0, 100.0))
        self.assertIsNone(rejoin([dict(row(3, None), us=True)], 30.0, 100.0))


def stop(i, lane, pin, pout, added, penalty=False):
    return {"id": i, "t_in": 1000.0 * (i + 1), "t_out": 1000.0 * (i + 1) + lane, "lane_s": lane, "progress": pin,
            "progress_out": pout, "fuel_added": added, "penalty": penalty, "stall": {}}


class StopLoss(unittest.TestCase):
    def car(self):
        c = TeamCar("777_0_3")
        # 100 s a lap, 0.10 lap of pit lane: 10 s at race pace; a penalty is no measure of a stop
        c.stops = [stop(0, 80.0, 36.95, 37.05, 100.0), stop(1, 82.0, 72.95, 73.05, 100.0),
                   stop(2, 120.0, 80.95, 81.05, 0.0, penalty=True)]
        return c

    def test_the_fuel_moves_the_loss(self):
        c = self.car()
        c.fill = [2.5] * 5
        self.assertAlmostEqual(c.stop_loss(None, 100.0)[0], 71.0)      # the median of 70 and 72
        loss, how = c.stop_loss(50.0, 100.0)
        self.assertAlmostEqual(loss, 51.0)                             # 50 L less: 20 s less at 2.5 L/s
        self.assertEqual(how, {"stops": 2, "fill_lps": 2.5, "fill_from": "measured"})
        self.assertAlmostEqual(c.pit_loss(100.0), 71.0)                # the finish lap's: as before

    def test_without_stops_the_setting(self):
        c = TeamCar("777_0_3", {"pit_loss_s": 60.0})
        loss, how = c.stop_loss(40.0, 100.0)
        self.assertEqual((loss, how["stops"], how["fill_from"]), (60.0, 0, "default"))

    def test_fill_rate_from_the_driving_pc_in_the_stall(self):
        c = TeamCar("777_0_3")

        def snap(t, fuel, stall, agent="a", role="driver"):
            c.ingest({"type": "snap", "t": t, "agent_id": agent, "from": agent, "role": role,
                      "priv": {"fuel": fuel, "in_stall": stall}}, 1000.0 + t)
        snap(0.0, 5.0, False)
        for i in range(1, 30):                                         # 2.4 L/s for 14.5 s
            snap(i * 0.5, 5.0 + 2.4 * i * 0.5, True)
        snap(15.5, 100.0, False)                                       # out of the stall: no sample
        rate, src = c.fill_rate()
        self.assertAlmostEqual(rate, 2.4, places=3)
        self.assertEqual(src, "measured")
        # kept with the stop as it ends: a restarted hub still has it
        c.ingest({"type": "pit", "phase": "in", "t": 0.0, "progress": 36.95, "agent_id": "a", "role": "driver"}, 1000.0)
        c.ingest({"type": "pit", "phase": "out", "t": 30.0, "progress": 37.05, "agent_id": "a", "role": "driver"}, 1030.0)
        again = TeamCar("777_0_3")
        again.load("stop", c._stop_rec(c.stops[0]))
        self.assertAlmostEqual(again.fill_rate()[0], 2.4, places=3)


class Incidents(unittest.TestCase):
    def car(self, n, **limits):
        c = TeamCar("777_0_3")
        c.meta.update(limits)
        c._count_incidents(n)
        return c

    def test_the_steps(self):
        lim = {"inc_limit": 17, "inc_warn": 10, "inc_warn_every": 5}
        i = self.car(6, **lim).incidents()
        self.assertEqual((i["next"], i["near"], i["reached"]), ({"kind": "penalty", "at": 10, "left": 4}, True, []))
        i = self.car(10, **lim).incidents()
        self.assertEqual((i["next"], i["near"], i["reached"]), ({"kind": "penalty", "at": 15, "left": 5}, False, [10]))
        i = self.car(16, **lim).incidents()
        self.assertEqual((i["next"], i["near"], i["reached"]), ({"kind": "limit", "at": 17, "left": 1}, True, [10, 15]))
        i = self.car(18, **lim).incidents()
        self.assertEqual((i["next"], i["reached"]), (None, [10, 15, "limit"]))

    def test_a_limit_only_or_nothing(self):
        i = self.car(3, inc_limit=25).incidents()
        self.assertEqual(i["next"], {"kind": "limit", "at": 25, "left": 22})
        self.assertEqual(self.car(3).incidents()["next"], None)        # unlimited: the count alone
        self.assertIsNone(TeamCar("777_0_3").incidents())

    def test_the_count_only_goes_up(self):
        c = self.car(4)
        c._count_incidents(2, None, True, -1, "8")                     # an older reading, rubbish
        self.assertEqual(c.inc_team, 4)
        c._count_incidents(None, 6)
        self.assertEqual(c.inc_team, 6)

    def test_the_session_settings(self):
        self.assertEqual([inc_limit(v) for v in ("unlimited", 25, "17", 0, None, "17 x")], [None, 25, 17, None, None, 17])


class SimulatedRace(unittest.TestCase):
    """The simulated race (the opponents don't stop): the prediction as the car comes in, against
    where it came out, and the incidents the sim gives the team car (laps 15, 40, 66)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.out, cls.box, cls.race_api = [], {}, []
        st = {"prev": "track", "pred": None, "entry": None, "exit_t": None, "hub": None}
        real = S.Hub

        class Watched(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                st["hub"] = self

        def tick(race):
            hub, c = st["hub"], race.team
            car = hub.cars.get(f"777_0_{S.TEAM}") if hub else None
            if car is None:
                return
            if c.state == "track" and round(race.t * 10) % 20 == 0:     # every 2 s, as the dashboard
                now = time.time()
                rj = car.view(now)["rejoin"]
                if rj:
                    st["pred"] = (race.t, rj)
                    if rj["box"]:
                        cls.box.setdefault(rj["box"]["lap"], rj["box"])
                if round(race.t * 10) % 3000 == 0:
                    cls.race_api.append(hub.race(now=now))
            if st["prev"] == "track" and c.state == "lane_in":
                st["entry"] = (race.t, st["pred"])
            if st["prev"] == "lane_out" and c.state == "track":
                st["exit_t"] = race.t
            if st["exit_t"] is not None and race.t - st["exit_t"] >= 5 and st["entry"]:
                order = sorted(race.cars, key=lambda x: -x.progress)
                i = order.index(c)
                cls.out.append({"lap": c.lc, "pos": i + 1, "ahead": order[i - 1].idx if i else None,
                                "gap": (order[i - 1].progress - c.progress) * c.lap_s if i else None,
                                "entry_t": st["entry"][0], "pred_t": st["entry"][1][0], "pred": st["entry"][1][1]})
                st["exit_t"], st["entry"] = None, None
            st["prev"] = c.state
        S.Hub = Watched
        try:
            cls.race, cls.hub, _ = S.run(fast=True, data_dir=os.path.join(cls.tmp, "hub"), tick=tick)
        finally:
            S.Hub = real

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_a_prediction_before_every_stop(self):
        self.assertEqual(len(self.out), len(self.race.truth_stops))
        for o in self.out:
            self.assertLess(o["entry_t"] - o["pred_t"], 5.0)

    def test_where_the_car_came_out(self):
        first, *rest = self.out
        self.assertEqual(first["pred"]["loss_from"]["stops"], 0)       # the setting until a stop is measured
        self.assertTrue(rest)
        for o in rest:
            p = o["pred"]["now"]
            self.assertEqual(o["pred"]["loss_from"]["fill_from"], "measured")
            self.assertEqual(p["cpos"], o["pos"], o)
            self.assertEqual(p["ahead"]["idx"], o["ahead"], o)
            self.assertLess(abs(p["ahead"]["gap_s"] - o["gap"]), 2.5, o)
        last = rest[-1]["pred"]["now"]                                 # a short last fill costs less
        self.assertLess(last["loss_s"], rest[0]["pred"]["now"]["loss_s"] - 25)
        # each stop keeps the prediction as the car came in, to check it afterwards
        stops = sorted(self.hub.cars[f"777_0_{S.TEAM}"].stops, key=lambda x: x["t_in"])
        self.assertEqual(len(stops), len(self.out))
        for st, o in zip(stops[1:], rest):
            self.assertEqual(st["rejoin"]["cpos"], o["pos"])
            self.assertEqual(st["rejoin"]["ahead"]["idx"], o["ahead"])
            self.assertLess(abs(st["rejoin"]["ahead"]["gap_s"] - o["gap"]), 2.5)

    def test_the_box_lap_ahead(self):
        for s in self.race.truth_stops[1:]:
            self.assertIn(s["lap"], self.box)

    def test_the_race_tab_has_it(self):
        live = [d for d in self.race_api if d and d.get("rejoin")]
        self.assertTrue(live)
        self.assertEqual(live[-1]["rejoin"]["now"]["after"]["all"] in {r["idx"] for r in live[-1]["rows"]} | {None}, True)

    def test_the_incidents(self):
        car = self.hub.cars[f"777_0_{S.TEAM}"]
        self.assertEqual({k: car.meta.get(k) for k in ("inc_limit", "inc_warn", "inc_warn_every")},
                         {"inc_limit": 17, "inc_warn": 10, "inc_warn_every": 5})
        i = car.incidents()
        self.assertEqual((i["team"], i["reached"], i["next"]), (10, [10], {"kind": "penalty", "at": 15, "left": 5}))
        self.assertEqual(car.race["team_inc"], 10)                     # the session info's, any PC


if __name__ == "__main__":
    unittest.main()
