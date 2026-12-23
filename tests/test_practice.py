"""Practice: an offline session (Offline Testing, no subsession ID in iRacing) is a session of its
own on the hub, every car's sector times, and the Drivers tab's comparison per track (sectors,
top speed, consistency)."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent import LOCAL_SESSION_S, FieldBoard, TeamAgent, sector_starts   # noqa: E402
from hub import Hub                                                         # noqa: E402
from teamcore import TeamCar, driver_stats                                  # noqa: E402

SECTORS = [0.0, 0.25, 0.6]
LAP_S, TRACK_M = 100.0, 4000.0


class OfflineIR:
    """One car (index 0) in Offline Testing: iRacing gives it SubSessionID 0, session 0, car 0, every
    time. The car laps at a steady LAP_S from `t0` (session time) on."""

    def __init__(self, uid, name, track="Watkins Glen", path="watkinsglen 2021 fullcourse", t0=60.0):
        self.uid, self.name, self.track, self.path, self.t0 = uid, name, track, path, t0
        self.t = 0.0

    def prog(self):
        return max(0.0, self.t - self.t0) / LAP_S + 0.9          # starts just before the line

    def __getitem__(self, key):
        p = self.prog()
        if key == "WeekendInfo":
            return {"TrackDisplayName": self.track, "TrackName": self.path, "TrackLength": f"{TRACK_M / 1000} km",
                    "SubSessionID": 0}
        if key == "SessionInfo":
            return {"Sessions": [{"SessionNum": 0, "SessionType": "Offline Testing"}]}
        if key == "SplitTimeInfo":
            return {"Sectors": [{"SectorNum": i, "SectorStartPct": s} for i, s in enumerate(SECTORS)]}
        if key == "DriverInfo":
            return {"DriverCarIdx": 0, "DriverUserID": self.uid, "DriverCarFuelMaxLtr": "100.0",
                    "Drivers": [{"CarIdx": 0, "UserName": self.name, "UserID": self.uid, "TeamName": self.name,
                                 "CarNumber": "64", "CarScreenName": "Porsche 911 GT3 R (992)",
                                 "CarPath": "porsche992rgt3"}]}
        lc = int(p)
        last = LAP_S if lc >= 2 else -1.0
        vals = {"SessionTime": self.t, "SessionNum": 0, "SessionState": 4, "IsOnTrack": True,
                "FuelLevel": 80.0 - p * 3.0, "Speed": TRACK_M / LAP_S, "PlayerCarIdx": 0,
                "CarIdxLapCompleted": [lc], "CarIdxLapDistPct": [p % 1.0], "CarIdxOnPitRoad": [False],
                "CarIdxTrackSurface": [3], "CarIdxLastLapTime": [last], "CarIdxBestLapTime": [last],
                "CarIdxPosition": [1], "CarIdxClassPosition": [1]}
        if key in vals:
            return vals[key]
        raise KeyError(key)


def drive(agent, ir, wall0, until, hz=10.0, sink=None):
    """Run the agent on ir from its session time now to `until`; wall = wall0 + session time."""
    out = []
    while ir.t < until:
        out += agent.tick(ir, wall0 + ir.t)
        ir.t += 1.0 / hz
    if sink is not None:
        sink.push(out)
    return out


class OfflineSessions(unittest.TestCase):
    """2026-12-23: Offline Testing on 21 and 22 Dec (Maurice) and 23 Dec (Martijn) were one session on
    the hub, `0_0_0`: laps on top of each other by number, and the newest session's snapshots
    ignored because their session time was below the day before's."""

    DAY = 86400.0

    def test_each_offline_session_is_its_own_on_the_hub(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            maurice = TeamAgent("Maurice")
            drive(maurice, OfflineIR(2, "Maurice Griet"), 1797840000.0, 700, sink=hub)
            drive(maurice, OfflineIR(2, "Maurice Griet"), 1797840000.0 + self.DAY, 500, sink=hub)   # iRacing again
            martijn = TeamAgent("Martijn")
            drive(martijn, OfflineIR(1, "Martijn"), 1797840000.0 + 2 * self.DAY, 400, sink=hub)
            cars = sorted(hub.cars.values(), key=lambda c: c.race_wall)
            self.assertEqual(len(cars), 3)
            self.assertTrue(all(c.key.startswith("-") for c in cars))
            self.assertEqual([sorted({l["driver"] for l in c.laps.values()}) for c in cars],
                             [["Maurice Griet"], ["Maurice Griet"], ["Martijn"]])
            self.assertEqual([len(c.laps) for c in cars], [7, 5, 4])          # lap 1: from just before the line
            # each one's newest snapshot is its own (Martijn's were refused: below Maurice's session time)
            self.assertEqual([round(c.race_t) for c in cars], [700, 500, 400])
            hub.close()

    def test_the_same_id_all_session_and_after_an_agent_restart(self):
        ir = OfflineIR(1, "Martijn")
        a = TeamAgent("Martijn")
        subs = {m["sub"] for m in drive(a, ir, 1797840003.0, 300)}
        self.assertEqual(len(subs), 1)
        sub = subs.pop()
        self.assertEqual(sub % LOCAL_SESSION_S, 0)
        self.assertAlmostEqual(-sub, 1797840003.0, delta=LOCAL_SESSION_S)
        later = {m["sub"] for m in drive(TeamAgent("Martijn"), ir, 1797840003.0 + 0.04, 400)}   # a little clock drift
        self.assertEqual(later, {sub})

    def test_a_new_track_or_a_session_with_an_id_of_its_own(self):
        a = TeamAgent("Martijn")
        first = {m["sub"] for m in drive(a, OfflineIR(1, "Martijn"), 1797840000.0, 200)}
        other = OfflineIR(1, "Martijn", track="Monza", path="monza full")
        other.t = 300.0                                         # session time still going up: another track
        second = {m["sub"] for m in drive(a, other, 1797840000.0, 400)}     # (even from the same second)
        self.assertEqual(len(first | second), 2)

        class Hosted(OfflineIR):
            def __getitem__(self, key):
                v = super().__getitem__(key)
                return {**v, "SubSessionID": 90863785} if key == "WeekendInfo" else v
        self.assertEqual({m["sub"] for m in drive(a, Hosted(1, "Martijn"), 1797840000.0, 100)}, {90863785})
        self.assertIsNone(a.local)

    def test_a_restarted_hub_finds_an_offline_sessions_predictions(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            hub.push([{"type": "fev", "sub": -1798018180, "session_num": 0, "car": 0, "agent_id": "ab12", "from": "M",
                       "seq": 1, "ev": {"t": 1.0, "type": "meta", "track": "Watkins Glen", "session_type": "Practice"}}])
            hub.close()
            again = Hub("k", tmp)
            sess = again.field.get("-1798018180_0")
            self.assertIsNotNone(sess)
            self.assertEqual(len(sess.events()), 1)
            again.close()

    def test_the_predictors_messages_follow(self):
        a = TeamAgent("Martijn")
        drive(a, OfflineIR(1, "Martijn"), 1797840000.0, 100)
        msgs = a.own_session([{"type": "fev", "sub": 0, "session_num": 0}, {"type": "fev", "sub": 777}])
        self.assertEqual([m["sub"] for m in msgs], [a.local["id"], 777])


def lap_samples(fb, laps=3.2, v=40.0, hz=10.0, track_m=TRACK_M, start=0.5, bad=None, speed=None):
    """One car (index 7) at v m/s; bad(progress) -> "gap" / "jump" spoils a moment of a lap."""
    drivers = {7: {"UserName": "Ann"}}
    out, t, prog, jumped = [], 0.0, start, False
    lap_s = track_m / v
    while prog < start + laps:
        kind = bad(prog) if bad else None
        if kind == "jump" and not jumped:
            prog += 0.2                                           # a reset: 800 m further on at once
            jumped = True
        if kind != "gap":
            lc = int(prog)
            out += fb.tick(t, drivers, [0] * 7 + [lc], [0] * 7 + [prog % 1.0], [0] * 8, [0] * 7 + [3],
                           [0] * 7 + [lap_s if lc >= 1 else -1.0], False, track_m, sectors=SECTORS,
                           own=(7, speed(prog) if speed else None))
        t += 1.0 / hz
        prog += v / hz / track_m
    return out


class SectorTimes(unittest.TestCase):
    def test_sectors_of_every_whole_lap(self):
        out = lap_samples(FieldBoard())
        self.assertEqual([r["lap"] for r in out], [1, 2, 3])
        self.assertNotIn("sec", out[0])                          # joined mid-lap
        for r in out[1:]:
            self.assertEqual(len(r["sec"]), 3)
            for got, want in zip(r["sec"], [25.0, 35.0, 40.0]):  # 100 s laps: 25 %, 35 %, 40 %
                self.assertAlmostEqual(got, want, delta=0.005)
            self.assertNotIn("smin", r)                          # not our car's speed: none

    def test_our_cars_speed_per_sector(self):
        # 30 m/s in the middle of sector 2, 40 elsewhere
        out = lap_samples(FieldBoard(), speed=lambda p: 30.0 if 0.40 < p % 1.0 < 0.45 else 40.0)
        self.assertEqual(out[1]["smin"], [144.0, 108.0, 144.0])
        self.assertEqual(out[1]["smax"], [144.0, 144.0, 144.0])

    def test_a_gap_or_a_jump_spoils_that_lap_only(self):
        for kind in ("gap", "jump"):
            with self.subTest(kind=kind):
                out = lap_samples(FieldBoard(), laps=4.2, bad=lambda p, k=kind: k if 1.40 < p < 1.42 else None)
                got = {r["lap"]: r.get("sec") for r in out}
                self.assertIsNone(got[2])                        # the lap from 1.0 to 2.0
                self.assertEqual(len(got[3]), 3)

    def test_the_team_lap_gets_them(self):
        fb = FieldBoard()
        out = lap_samples(fb)
        self.assertEqual(fb.lap_info(7, 2)["sec"], out[1]["sec"])
        self.assertIsNone(fb.lap_info(7, 9))

    def test_iracings_sector_list(self):
        info = {"Sectors": [{"SectorNum": 1, "SectorStartPct": 0.5}, {"SectorNum": 0, "SectorStartPct": 0.0}]}
        self.assertEqual(sector_starts(info), [0.0, 0.5])
        for bad in (None, {}, [], "x", {"Sectors": [{"SectorStartPct": 0.0}]}, {"Sectors": [{"SectorStartPct": "x"}]},
                    {"Sectors": ["x"]},
                    {"Sectors": [{"SectorStartPct": 0.1}, {"SectorStartPct": 0.5}]}):
            self.assertIsNone(sector_starts(bad))

    def test_sectors_from_offline_testing_reach_the_team_lap(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            drive(TeamAgent("Martijn"), OfflineIR(1, "Martijn"), 1797840000.0, 500, sink=hub)
            car = next(iter(hub.cars.values()))
            self.assertEqual(car.meta["sectors"], SECTORS)
            whole = [l for l in car.laps.values() if l.get("sec")]
            self.assertGreaterEqual(len(whole), 3)
            for l in whole:
                self.assertAlmostEqual(sum(l["sec"]), l["lap_time"], delta=0.01)
                self.assertEqual(l["smin"], [144.0] * 3)
            hub.close()


def team_car(key, driver, laps, sectors=None):
    """A session with these laps: (lap time, sector times or None, top speed or None)."""
    c = TeamCar(key)
    c.meta.update(track="Watkins Glen - Boot", car_name="Porsche 911 GT3 R (992)", session_type="Offline Testing",
                  **({"sectors": sectors} if sectors else {}))
    for n, (lt, sec, vmax) in enumerate(laps, start=2):
        c.ingest({"type": "lap", "lap": n, "driver": driver, "lap_time": lt, "pit": False, "t": n * 100.0,
                  "sec": sec, "vmax": vmax}, 0.0)
    return c


class TrackCompare(unittest.TestCase):
    def test_where_the_time_goes(self):
        a = team_car("-100_0_0", "Maurice", [(105.5, [30.0, 40.0, 35.5], 258.0), (105.8, [30.2, 39.8, 35.8], 257.0),
                                             (106.0, [30.1, 40.2, 35.7], 256.0), (130.0, [30.0, 60.0, 40.0], 200.0)],
                     SECTORS)
        b = team_car("-200_0_0", "Martijn", [(107.6, [30.5, 41.0, 36.1], 255.0), (107.3, [30.4, 40.9, 36.0], 254.0),
                                             (107.0, [30.6, 40.5, 35.9], 256.0)], SECTORS)
        old = team_car("-300_0_0", "Martijn", [(106.9, None, None)])          # an agent from before: no sectors
        t = driver_stats([a, b, old], kind="all")["tracks"][0]
        self.assertEqual((t["sectors"], t["sector_starts"]), (3, SECTORS))
        self.assertEqual(t["sec_fastest"], [30.0, 39.8, 35.5])
        rows = {r["driver"]: r for r in t["drivers"]}
        m, j = rows["Maurice"], rows["Martijn"]
        self.assertEqual(m["sec_best"], [30.0, 39.8, 35.5])
        self.assertEqual(m["ideal"], 105.3)
        self.assertEqual(j["sec_best"], [30.4, 40.5, 35.9])
        self.assertEqual(j["ideal"], 106.8)
        self.assertEqual(j["best"], 106.9)                     # the lap without sectors still counts
        self.assertEqual(m["sec_avg"], [30.1, 40.0, 35.667])   # green laps: not the 130 s one
        self.assertEqual((m["vmax"], m["vmax_med"]), (258.0, 256.5))
        self.assertAlmostEqual(m["sd"], 0.252, places=3)
        self.assertEqual(m["sec_laps"], 4)

    def test_practice_rolled_up_per_track(self):
        a = team_car("-100_0_0", "Maurice", [(105.5, None, None), (105.8, None, None)])
        b = team_car("-200_0_0", "Martijn", [(107.6, None, None)])
        race = team_car("90863785_2_6", "Maurice", [(104.0, None, None)])
        race.meta["session_type"] = "Race"
        monza = team_car("-50_0_0", "Martijn", [(110.0, None, None)])
        monza.meta["track"] = "Monza"
        a.race_wall, b.race_wall, race.race_wall, monza.race_wall = 1000.0, 3000.0, 4000.0, 2000.0
        d = driver_stats([a, b, race, monza], kind="practice")
        self.assertEqual([t["track"] for t in d["tracks"]], ["Watkins Glen - Boot", "Monza"])    # practised last first
        wg = d["tracks"][0]
        self.assertEqual([s["key"] for s in wg["sessions"]], ["-200_0_0", "-100_0_0"])           # not the race
        self.assertEqual((wg["first"], wg["last"]), (1000.0, 3000.0))
        self.assertEqual({r["driver"]: r["best"] for r in wg["drivers"]}, {"Maurice": 105.5, "Martijn": 107.6})
        self.assertEqual(driver_stats([a, b, race, monza], kind="race")["tracks"][0]["drivers"][0]["best"], 104.0)
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            hub.cars = {c.key: c for c in (a, b, race, monza)}
            self.assertEqual(hub.drivers("practice")["kind"], "practice")
            self.assertEqual(hub.drivers("nonsense")["kind"], "race")
            hub.close()

    def test_the_ideal_lap_is_never_slower_than_the_best(self):
        a = team_car("-100_0_0", "Maurice", [(100.0, [30.0, 35.0, 35.004], None), (101.0, [30.5, 35.5, 35.0], None)])
        self.assertEqual(driver_stats([a], kind="all")["tracks"][0]["drivers"][0]["ideal"], 100.0)

    def test_top_speed_from_the_board_for_laps_from_before(self):
        a = team_car("-100_0_7", "Maurice", [(105.5, None, None), (105.8, None, None)])
        a.ingest({"type": "olap", "idx": 7, "lap": 2, "time": 105.5, "vmax": 251.5, "full": True}, 0.0)
        r = driver_stats([a], kind="all")["tracks"][0]["drivers"][0]
        self.assertEqual(r["vmax"], 251.5)
        self.assertIsNone(r["sec_best"])

    def test_nonsense_from_an_agent_is_dropped(self):
        c = team_car("-1_0_0", "X", [(100.0, ["a", 1], 9999.0), (100.0, [1.0] * 31, -3)])
        self.assertTrue(all(l.get("sec") is None and l.get("vmax") is None for l in c.laps.values()))


if __name__ == "__main__":
    unittest.main()
