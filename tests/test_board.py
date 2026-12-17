"""The Race tab's data: the track outline the driving PC draws, every car's laps and top speed,
the leaderboard (order, gaps, averages, pit stops) and the stored outlines."""
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulate_team as S                                  # noqa: E402
from agent import FieldBoard, TrackRecorder, track_outline  # noqa: E402
from board import ART_BASE, Board, TrackMaps, art_folders, car_logo, car_make  # noqa: E402


def drive(laps, v=44.0, hz=10.0, start=0.37, bad=None):
    """Samples of a car on the simulator's made-up track: (t, pct, vx, vy, yaw, on_pit, on_track).
    bad(lap progress) -> "pit" / "gap" / None spoils a stretch of a lap."""
    t, prog, out = 0.0, start, []
    while prog < start + laps:
        kind = bad(prog) if bad else None
        if kind != "gap":
            out.append((t, prog % 1.0, v, 0.0, S.track_point(prog)[2], kind == "pit", kind != "off"))
        t += 1.0 / hz
        prog += v / hz / S.TRACK_M
    return out


def record(samples):
    rec, got = TrackRecorder(), []
    for t, pct, vx, vy, yaw, pit, on in samples:
        out = rec.tick(t, pct, vx, vy, yaw, pit, True, S.TRACK_M, 3 if on else 0)
        if out:
            got.append((t, out))
    return got


def rms_vs_truth(points):
    n = len(points)
    truth = [S.track_point(k / n)[:2] for k in range(n)]
    cx, cy = sum(p[0] for p in points) / n, sum(p[1] for p in points) / n
    tx, ty = sum(p[0] for p in truth) / n, sum(p[1] for p in truth) / n
    return math.sqrt(sum((p[0] - cx - q[0] + tx) ** 2 + (p[1] - cy - q[1] + ty) ** 2 for p, q in zip(points, truth)) / n)


class Outline(unittest.TestCase):
    def test_one_clean_lap_draws_the_track(self):
        got = record(drive(2.2))
        self.assertEqual(len(got), 1)                       # the one whole lap
        out = got[0][1]
        self.assertEqual(len(out["points"]), 500)
        self.assertAlmostEqual(out["len_m"], S.TRACK_M, delta=0.01 * S.TRACK_M)
        self.assertLess(rms_vs_truth(out["points"]), 2.0)

    def test_three_laps_per_session_at_most(self):
        self.assertEqual(len(record(drive(6.2))), 3)

    def test_a_lap_through_the_pits_off_track_or_with_a_gap_doesnt_count(self):
        clean_at = record(drive(2.2))[0][0]
        kerb = record(drive(2.2, bad=lambda p: "off" if 1.30 < p < 1.30 + 30 / S.TRACK_M else None))
        self.assertEqual(kerb[0][0], clean_at)                  # 0.7 s over a kerb is fine
        for kind in ("pit", "off", "gap"):                      # 5 % of a lap: 9 s off track
            with self.subTest(kind=kind):
                got = record(drive(3.2, bad=lambda p, k=kind: k if 1.3 < p < 1.35 else None))
                self.assertEqual(len(got), 1)
                self.assertGreater(got[0][0], clean_at + 60)          # the next lap, not that one
                self.assertLess(rms_vs_truth(got[0][1]["points"]), 2.0)

    def test_a_lap_that_doesnt_close_is_refused(self):
        smp = [(t, t * 44.0 / S.TRACK_M, vx, vy, yaw) for t, _, vx, vy, yaw, _, _ in drive(1.02, start=0.0)]
        self.assertIsNotNone(track_outline(smp, S.TRACK_M))
        self.assertIsNone(track_outline(smp, S.TRACK_M * 1.2))                 # not this track's length
        skewed = [(t, p, vx, vy, yaw + 0.15 if p < 0.5 else yaw) for t, p, vx, vy, yaw in smp]
        self.assertIsNone(track_outline(skewed, S.TRACK_M))                    # heading off: doesn't close


    def test_turned_north_up_with_yaw_north(self):
        # the sim's frame turned by 0.7 rad against the compass: YawNorth (a compass heading) turns it back
        smp = [(t, t * 44.0 / S.TRACK_M, vx, vy, yaw + 0.7) for t, _, vx, vy, yaw, _, _ in drive(1.02, start=0.0)]
        plain = track_outline(smp, S.TRACK_M)
        self.assertFalse(plain["north"])
        self.assertGreater(rms_vs_truth(plain["points"]), 50)
        north = track_outline([s + ((math.pi / 2 - (s[4] - 0.7)) % (2 * math.pi),) for s in smp], S.TRACK_M)
        self.assertTrue(north["north"])
        self.assertLess(rms_vs_truth(north["points"]), 2.0)
        noisy = [s + (math.pi / 2 - s[4] + (0.1 if i % 2 else 0.0),) for i, s in enumerate(smp)]
        self.assertFalse(track_outline(noisy, S.TRACK_M)["north"])      # doesn't hold: left as it is


class CarLaps(unittest.TestCase):
    def test_every_cars_lap_with_its_top_speed_pit_and_stall(self):
        fb, track_m, v = FieldBoard(), 1000.0, 50.0                 # 20 s laps at 180 km/h
        drivers = {0: {"UserName": "Pace", "CarIsPaceCar": 1}, 7: {"UserName": "Ann"}}
        out, t, prog, stopped = [], 0.0, 0.5, 0.0
        while t < 80:
            lc, pct = int(prog), prog % 1.0
            stall = 1 if prog >= 1.6 and stopped < 3.0 else 3            # 3 s in the stall on lap 2
            last = 20.0 if lc >= 1 else -1.0
            out += fb.tick(t, drivers, [0, 0, 0, 0, 0, 0, 0, lc], [0] * 7 + [pct], [0] * 7 + [stall == 1],
                           [0] * 7 + [stall], [0] * 7 + [last], False, track_m)
            t += 0.1
            if stall == 1:
                stopped += 0.1
            else:
                prog += v * 0.1 / track_m
        self.assertEqual([r["lap"] for r in out], [1, 2, 3, 4])
        self.assertEqual({r["idx"] for r in out}, {7})                       # not the pace car
        self.assertFalse(out[0]["full"])                                      # joined mid-lap
        self.assertTrue(out[1]["full"])
        self.assertAlmostEqual(out[1]["vmax"], 180.0, delta=1.0)
        self.assertEqual((out[1]["pit"], out[1]["stall"]), (True, True))
        self.assertEqual(out[2]["stall"], False)
        self.assertEqual(out[2]["time"], 20.0)

    def test_board_and_lineup_in_the_snapshot(self):
        fb = FieldBoard()
        drivers = {3: {"UserName": "Ann", "CarNumber": "10", "TeamName": "BP", "CarScreenName": "Ferrari 296 GT3",
                       "CarPath": "ferrari296gt3", "CarClassShortName": "GT3", "CarClassColor": 0xffda59}}
        arr = lambda v: [None, None, None, v]
        parts = fb.snap_parts(100.0, 50.0, drivers, arr(4), arr(0.25), arr(False), arr(3), arr(2), arr(1),
                              arr(95.5), arr(94.25), arr(12.5))
        self.assertEqual(parts["board"]["idx"], [3])
        self.assertEqual((parts["board"]["pos"], parts["board"]["f2"], parts["board"]["stall"]), ([2], [12.5], [0]))
        self.assertEqual(parts["lineup"][0]["color"], "#ffda59")
        again = fb.snap_parts(100.5, 50.5, drivers, arr(4), arr(0.3), arr(False), arr(3), arr(2), arr(1),
                              arr(95.5), arr(94.25), arr(12.5))
        self.assertEqual(again, {})                                          # board 1/s, line-up 1/10 s


def olap(idx, lap, time, **kw):
    return {"idx": idx, "lap": lap, "time": time, "full": True, **kw}


class Leaderboard(unittest.TestCase):
    def board(self, race=True):
        b = Board()
        b.set_lineup([{"idx": 1, "num": "1", "driver": "A", "team": "Alpha", "car": "Aston Martin Vantage GT3 EVO",
                       "class": "GT3"},
                      {"idx": 2, "num": "2", "driver": "B", "team": "Beta", "car": "Ferrari 296 GT3", "class": "GT3"},
                      {"idx": 3, "num": "3", "driver": "C", "team": "Gamma", "car": "Porsche 911 GT3 Cup (992)",
                       "class": "Cup"}])
        b.set_pos({"idx": [1, 2, 3], "lc": [10, 10, 8], "pct": [0.5, 0.4, 0.9], "pos": [1, 2, 3], "cpos": [1, 2, 1],
                   "last": [90.0, 91.0, 99.0], "best": [89.0, 89.5, 98.0], "f2": [0.0, 9.1, 150.0],
                   "pit": [0, 0, 1], "stall": [0, 0, 1]} if race else
                  {"idx": [1, 2, 3], "lc": [3, 4, 2], "pct": [0.1, 0.2, 0.3], "pos": [2, 1, 3], "cpos": [2, 1, 1],
                   "last": [90.0, 89.0, 99.0], "best": [89.6, 89.1, 98.0], "f2": [-1, -1, -1],
                   "pit": [0, 0, 0], "stall": [0, 0, 0]}, 100.0, 1000.0)
        return b

    def test_race_order_gaps_and_classes(self):
        rows = self.board().rows("Race", us=2)
        self.assertEqual([r["idx"] for r in rows], [1, 2, 3])
        self.assertEqual((rows[0]["gap"], rows[1]["gap"], rows[2]["gap"]), (None, {"s": 9.1}, {"laps": 1}))
        self.assertEqual(rows[1]["int"], {"s": 9.1})
        self.assertTrue(rows[1]["us"])
        self.assertIsNone(rows[2]["cgap"])                                   # leads its own class
        self.assertEqual((rows[0]["make"], rows[1]["make"]), ("Aston Martin", "Ferrari"))
        self.assertEqual((rows[2]["on_pit"], rows[2]["in_stall"]), (True, True))

    def test_practice_by_best_lap(self):
        rows = self.board(race=False).rows("Practice")
        self.assertEqual([r["idx"] for r in rows], [2, 1, 3])
        self.assertEqual(rows[1]["gap"], {"s": 0.5})

    def test_averages_top_speed_and_stops(self):
        b = self.board()
        laps = [olap(1, 1, 99.0, vmax=150.0),                              # lap 1: not green
                olap(1, 2, 90.0, vmax=201.0), olap(1, 3, 91.0, vmax=200.0),
                olap(1, 4, 120.0, pit=True, stall=True, vmax=230.0),      # in-lap: no top speed from it
                olap(1, 5, 110.0, pit=True), olap(1, 6, 90.5), olap(1, 7, 89.5, caution=True),
                olap(1, 8, 130.0),                                         # a spin: too slow
                olap(1, 9, 90.0), olap(1, 10, 91.5), olap(1, 11, 90.0), olap(1, 12, 92.0, stall=True, pit=True)]
        for rec in laps:
            self.assertIsNotNone(b.add_lap(rec))
        row = next(r for r in b.rows("Race") if r["idx"] == 1)
        green = [90.0, 91.0, 90.5, 90.0, 91.5, 90.0]
        self.assertAlmostEqual(row["avg"], sum(green) / 6, places=3)
        self.assertAlmostEqual(row["avg5"], sum(green[-5:]) / 5, places=3)
        self.assertEqual((row["vmax"], row["stops"]), (201.0, 2))

    def test_agents_records_of_one_lap_are_merged(self):
        b = Board()
        self.assertIsNotNone(b.add_lap({"idx": 4, "lap": 9, "time": None, "full": False, "vmax": 150.0, "driver": "D"}))
        merged = b.add_lap({"idx": 4, "lap": 9, "time": 91.2, "full": True, "vmax": 190.0, "stall": True})
        self.assertEqual((merged["time"], merged["vmax"], merged["stall"], merged["driver"]), (91.2, 190.0, True, "D"))
        self.assertIsNone(b.add_lap({"idx": 4, "lap": 9, "time": 91.2, "full": True, "vmax": 190.0, "stall": True}))
        self.assertEqual(b.seen[4], ["D"])

    def test_makes(self):
        self.assertEqual([car_make(n) for n in ("Mercedes-AMG GT3 2020", "[Legacy] Audi R8 LMS GT3",
                                                "Global Mazda MX-5 Cup", "BMW M4 GT3 EVO", None)],
                         ["Mercedes-AMG", "Audi", "Mazda", "BMW", None])


class Outlines(unittest.TestCase):
    def test_the_best_closed_outline_is_kept_and_saved(self):
        pts = [[math.cos(k / 50 * 2 * math.pi) * 100, math.sin(k / 50 * 2 * math.pi) * 100] for k in range(50)]
        with tempfile.TemporaryDirectory() as tmp:
            maps = TrackMaps(tmp)
            first = {"track": "Spa", "track_path": "spa 2024 up", "len_m": 7000, "closure_m": 30.0, "points": pts}
            self.assertTrue(maps.offer(first))
            self.assertFalse(maps.offer({**first, "closure_m": 40.0}))         # closed worse
            self.assertTrue(maps.offer({**first, "closure_m": 5.0, "from": "Bas"}))
            self.assertFalse(maps.offer({**first, "points": pts[:10]}))         # too few points
            self.assertFalse(maps.offer({**first, "points": pts[:-1] + [["x", 1]]}))
            again = TrackMaps(tmp)
            self.assertEqual(again.get("SPA 2024 UP")["closure_m"], 5.0)
            self.assertEqual(again.get("spa 2024 up")["by"], "Bas")
            self.assertIsNone(again.get(None, "Spa"))                         # stored by its path
            self.assertIsNone(again.get("monza full"))
            self.assertTrue(maps.offer({**first, "closure_m": 9.0, "north": True}))    # north-up wins
            self.assertFalse(maps.offer({**first, "closure_m": 1.0}))
            self.assertTrue(TrackMaps(tmp).get("spa 2024 up")["north"])



class IracingArt(unittest.TestCase):
    def test_logos_only_for_makes_that_have_one(self):
        self.assertTrue(car_logo("Ferrari").endswith("/ferrari-logo.png"))
        self.assertTrue(car_logo("Aston Martin").endswith("/astonmartin-logo.png"))
        self.assertTrue(car_logo(car_make("Mercedes-AMG GT3 2020")).endswith("/mercedes-logo.png"))
        self.assertIsNone(car_logo("Super Formula"))
        self.assertIsNone(car_logo(None))

    def test_where_a_tracks_map_can_be(self):
        # checked on iRacing's CDN: VIR is tracks_virginia/465-virginia-2022-full/
        self.assertEqual(art_folders(465, "virginia 2022 full"),
                         [ART_BASE + f for f in ("tracks_virginia/465-virginia-2022-full/",
                                                 "tracks_virginia_2022/465-virginia-2022-full/",
                                                 "tracks_virginia_2022_full/465-virginia-2022-full/")])
        self.assertEqual(art_folders("7", "nurburgring gpshort")[0], ART_BASE + "tracks_nurburgring_gp/7-nurburgring-gpshort/")
        self.assertEqual(art_folders(3, "lime_rock full")[0], ART_BASE + "tracks_lime_rock/3-lime-rock-full/")
        self.assertEqual(art_folders(None, "spa"), [])
        self.assertEqual(art_folders(12, ""), [])
        self.assertEqual(art_folders("x", "spa"), [])


if __name__ == "__main__":
    unittest.main()
