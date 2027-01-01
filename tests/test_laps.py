"""Compare laps: laps from .ibt files (as the dashboard sends them), stored on the hub and compared."""
import gzip
import http.client
import json
import math
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub import Hub, serve                    # noqa: E402
from laps import STEP, LapStore, brake_zones, compare, validate   # noqa: E402

L = 2000.0                                    # a made-up 2 km track: two corners


def start_server(hub):
    srv = serve(hub, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def ramp(d, d0, d1, v0, v1):
    return v0 + (v1 - v0) * (d - d0) / (d1 - d0)


def make_lap(late=False, lap=5, driver="Bas", t_start=100.0):
    """B (late=False): brakes at 400 m from 250 to 100 km/h at the apex (480 m), full throttle at
    490 m, 240 km/h at the end of the straight, then a second corner (brakes at 1400 m, 120 km/h
    at 1460 m). A (late=True): brakes 12 m earlier, 4 km/h slower at the apex, full throttle 20 m
    later and 6 km/h slower at the end of the straight; the same second corner."""
    a = late
    bp, vmin, full, vtop = (388, 96, 510, 234) if a else (400, 100, 490, 240)
    n = int(L // STEP) + 1
    ch = {k: [] for k in ("t", "v", "thr", "brk", "gear", "ax", "lat", "lon")}
    t, prev = 0.0, None
    r = L / (2 * math.pi)
    for i in range(n):
        d = i * STEP
        if d < bp:
            v = 250
        elif d < 480:
            v = ramp(d, bp, 480, 250, vmin)
        elif d < 1000:
            v = ramp(d, 480, 1000, vmin, vtop)
        elif d < 1400:
            v = vtop
        elif d < 1460:
            v = ramp(d, 1400, 1460, vtop, 120)
        else:
            v = ramp(d, 1460, L, 120, 250)
        if prev is not None:
            t += STEP / ((v + prev) / 2 / 3.6)
        prev = v
        ch["t"].append(t)
        ch["v"].append(v)
        ch["brk"].append(80 if bp <= d < 470 else 70 if 1400 <= d < 1455 else 0)
        ch["thr"].append(0 if bp <= d < full or 1400 <= d < 1470 else 100)
        ch["gear"].append(3 if 470 <= d < 600 else 6)
        ch["ax"].append(-1.5 if bp <= d < 480 else 0.4)
        th = 2 * math.pi * d / L                 # round, r metres across, at 45 N
        ch["lat"].append(45 + math.degrees(r * math.sin(th) / 6378137.0))
        ch["lon"].append(7 + math.degrees(r * math.cos(th) / 6378137.0) / math.cos(math.radians(45)))
    return {"driver": driver, "driver_id": 11 if driver == "Bas" else 22, "car": "Ferrari 296 GT3",
            "car_path": "ferrari296gt3", "track": "Test Ring", "track_path": "testring full", "track_id": 465,
            "track_len_m": L, "sub": 900, "session_num": 0, "session_type": "Practice", "start": 1797500000,
            "lap": lap, "lap_time": round(t, 3), "t_start": t_start, "off_s": 0.0, "incidents": 0,
            "step": STEP, "ch": ch}


class Validate(unittest.TestCase):
    def test_a_good_lap_passes(self):
        m = validate(make_lap())
        self.assertEqual(len(m["ch"]["v"]), 1001)
        self.assertEqual(m["track_path"], "testring full")

    def test_bad_laps_are_refused(self):
        def bad(change):
            lap = make_lap()
            change(lap)
            with self.assertRaises(ValueError):
                validate(lap)
        bad(lambda m: m.pop("driver"))
        bad(lambda m: m["ch"]["v"].__setitem__(10, float("nan")))
        bad(lambda m: m["ch"]["v"].__setitem__(10, True))
        bad(lambda m: m["ch"]["v"].__setitem__(10, 900))                 # out of range
        bad(lambda m: m["ch"]["thr"].pop())                               # lengths differ
        bad(lambda m: m["ch"].pop("brk"))                                 # required
        bad(lambda m: m["ch"].pop("lon"))                                 # lat without lon
        bad(lambda m: m["ch"]["t"].__setitem__(500, 0.0))                 # time runs backwards
        bad(lambda m: m.__setitem__("track_len_m", 5000.0))               # points don't fit the track
        bad(lambda m: m.__setitem__("step", 1.0))
        bad(lambda m: m.__setitem__("lap_time", "fast"))

    def test_optional_channels_can_be_left_out(self):
        lap = make_lap()
        for k in ("gear", "ax", "lat", "lon"):
            lap["ch"].pop(k)
        self.assertNotIn("lat", validate(lap)["ch"])


class Store(unittest.TestCase):
    def test_add_again_reload_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = LapStore(tmp)
            lid, new = st.add(make_lap())
            self.assertTrue(new)
            self.assertEqual(st.add(make_lap()), (lid, False))                 # the same lap again
            self.assertNotEqual(st.add(make_lap(lap=6, t_start=200.0))[0], lid)
            self.assertEqual(len(LapStore(tmp).list()), 2)                    # from disk
            os.remove(os.path.join(tmp, "laps", "index.json"))
            again = LapStore(tmp)                                             # the index is rebuilt
            self.assertEqual({s["id"] for s in again.list()}, {s["id"] for s in st.list()})
            s = next(s for s in again.list() if s["id"] == lid)
            self.assertEqual((s["driver"], s["lap"], s["top_speed"], s["line"]), ("Bas", 5, 250, True))
            self.assertEqual(again.get(lid)["ch"]["v"][0], 250)
            self.assertIsNone(again.get("../../etc/passwd"))
            self.assertTrue(again.delete(lid))
            self.assertFalse(again.delete(lid))
            self.assertEqual(len(LapStore(tmp).list()), 1)

    def test_a_full_hub_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = LapStore(tmp)
            st.MAX_LAPS = 1
            st.add(make_lap())
            with self.assertRaises(OverflowError):
                st.add(make_lap(lap=6, t_start=200.0))


class WithSetup(unittest.TestCase):
    """A lap's "rig" (the setup it was driven on): kept, completed later, never in the lap's way."""
    RIG = {"v": 1, "setup": {"Chassis/LeftFront/Camber": "-3.8 deg"}, "name": "base", "modified": False, "dc": {"bias": 50.0},
           "air": 19.0, "track_temp": 27.0, "fuel": 60.0}

    def test_a_lap_without_it_is_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = LapStore(tmp)
            lid, _ = st.add(make_lap())                                        # added by hand
            before, up = st.version, st.get(lid)["uploaded"]
            self.assertEqual(st.rig_v(lid), 0)
            self.assertEqual(st.add({**make_lap(), "rig": self.RIG}), (lid, False))      # the agent's
            self.assertNotEqual(st.version, before)
            for s in (st, LapStore(tmp)):
                one, = s.list()
                self.assertEqual((one["setup_name"], one["fuel"], one["rig_v"], one["car"], one["track"]), ("base", 60.0, 1, "Ferrari 296 GT3", "Test Ring"))
                self.assertEqual((s.get(lid)["rig"]["setup"], s.get(lid)["uploaded"]), (self.RIG["setup"], up))
            lap = {k: make_lap()[k] for k in ("driver", "driver_id", "sub", "session_num", "start", "lap", "t_start")}
            self.assertEqual(st.complete(lap, self.RIG), (lid, False))             # nothing new
            self.assertEqual(st.complete(lap, {**self.RIG, "v": 2, "name": "newer"}), (lid, True))
            self.assertEqual(st.complete(lap, self.RIG), (lid, False))             # an older agent doesn't undo it
            self.assertEqual(st.list()[0]["setup_name"], "newer")
            self.assertIsNone(st.complete({**lap, "lap": 77}, self.RIG))
            st.delete(lid)
            self.assertIsNone(st.complete(lap, self.RIG))
            self.assertEqual(st.list(), [])

    def test_a_bad_one_doesn_t_cost_the_lap(self):
        for bad in ("x", {}, {**self.RIG, "v": 0}, {**self.RIG, "setup": {}}, {**self.RIG, "setup": {"a": 1}}, {**self.RIG, "dc": {"bias": "50"}},
                    {**self.RIG, "fuel": float("nan")}, {**self.RIG, "setup": {str(i): "x" for i in range(201)}}, {**self.RIG, "name": 5}):
            self.assertNotIn("rig", validate({**make_lap(), "rig": bad}), bad)
            with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
                LapStore(tmp).complete(make_lap(), bad)


class Compare(unittest.TestCase):
    def setUp(self):
        self.a, self.b = validate(make_lap(late=True, driver="Jim")), validate(make_lap())
        self.c = compare(self.a, self.b)

    def test_the_gap_adds_up(self):
        c = self.c
        total = round(self.a["lap_time"] - self.b["lap_time"], 3)
        self.assertGreater(total, 0)                                  # A is slower
        self.assertEqual(c["ref"], "b")
        self.assertEqual(c["gap"][-1], total)
        self.assertAlmostEqual(sum(x["time"] for x in c["corners"]), total, places=2)
        self.assertAlmostEqual(sum(s["time"] for s in c["segments"]), total, places=2)
        self.assertEqual(len(c["gap"]), c["n"] + 1)

    def test_corner_one_says_what_a_does_differently(self):
        c1, c2 = self.c["corners"]
        self.assertEqual((c1["brake_d"], c1["apex_d"]), (400.0, 480.0))
        self.assertEqual((c1["a"]["brake_d"], c1["b"]["brake_d"]), (388.0, 400.0))
        self.assertEqual((c1["a"]["apex_v"], c1["b"]["apex_v"]), (96.0, 100.0))
        self.assertEqual((c1["a"]["full_d"], c1["b"]["full_d"]), (510.0, 490.0))
        self.assertEqual((c1["a"]["top_v"], c1["b"]["top_v"]), (234.0, 240.0))
        self.assertEqual((c1["a"]["brake_v"], c1["b"]["brake_v"]), (250.0, 250.0))
        self.assertEqual(c1["a"]["peak"], 80.0)
        self.assertLess(c1["a"]["exit_v"], c1["b"]["exit_v"] - 2)
        r = c1["reasons"]
        self.assertIn("brakes 12 m earlier", r)
        self.assertIn("4 km/h slower at the apex", r)
        self.assertIn("full throttle 20 m later", r)
        self.assertIn("6 km/h slower at the end of the straight", r)
        self.assertTrue(any(x.endswith("slower on exit") for x in r))
        self.assertIn("6 km/h slower into the braking", c2["reasons"])          # off the slower straight
        self.assertEqual(self.c["worst"][0], 1)
        self.assertGreater(c1["time"], c2["time"])

    def test_speed_and_lines(self):
        c = self.c
        self.assertEqual(c["top"], {"a": 250.0, "b": 250.0})
        seg = next(s for s in c["segments"] if s["from_d"] == 1100.0)           # on the straight
        self.assertEqual(seg["dv"], -6.0)
        r = L / (2 * math.pi)
        for x, y in c["lines"]["a"][::100]:                                    # metres from the centre
            self.assertAlmostEqual(math.hypot(x, y), r, delta=0.5)
        self.assertEqual(c["trace"]["a"]["v"][0], 250.0)

    def test_off_the_brake_and_on_again_is_one_corner(self):
        lap = make_lap()
        brk, thr = lap["ch"]["brk"], lap["ch"]["thr"]
        for d in range(430, 440, 2):                    # a lift off the brake (and a touch of throttle)
            brk[d // 2], thr[d // 2] = 0, 20
        lap["ch"]["v"][216] = lap["ch"]["v"][215]        # it doesn't slow down there
        zs = brake_zones(lap["ch"]["v"], thr, brk)
        self.assertEqual([(z["start"] * STEP, z["apex"] * STEP) for z in zs], [(400.0, 480.0), (1400.0, 1460.0)])

    def test_a_touch_of_the_brake_before_the_apex_is_not_the_brake_point(self):
        # Watkins Glen 2026-12-28: off the brake, then 11 % again just before the apex
        a = make_lap(late=True)
        for d in range(440, 480, 2):
            a["ch"]["brk"][d // 2] = 11 if 460 <= d < 470 else 0
        for x, y, side in ((a, self.b, "a"), (self.b, a, "b")):
            c1 = compare(x, y)["corners"][0]
            self.assertEqual((c1[side]["brake_d"], c1[side]["brake_v"], c1[side]["peak"]), (388.0, 250.0, 80.0))
        self.assertIn("brakes 12 m earlier", compare(a, self.b)["corners"][0]["reasons"])

    def test_braking_before_the_car_speeds_up_again_is_another_corner(self):
        a = make_lap(late=True)
        ch = a["ch"]
        for d in range(300, 320, 2):                    # a dab on the straight, then back up to speed
            ch["brk"][d // 2] = 20
            ch["v"][d // 2] = 240
        self.assertEqual(compare(a, self.b)["corners"][0]["a"]["brake_d"], 388.0)

    def test_a_corner_only_the_slower_lap_brakes_for(self):
        a = make_lap(late=True)
        ch = a["ch"]
        for d in range(800, 900, 2):
            ch["v"][d // 2] -= ramp(d, 800, 900, 0, 60)
            ch["brk"][d // 2] = 20
        for x, y, only, none in ((a, self.b, "a", "b"), (self.b, a, "b", "a")):
            c = compare(x, y)
            self.assertEqual([k["n"] for k in c["corners"]], [1, 2, 3])
            self.assertEqual(c["corners"][1][only]["brake_d"], 800.0)
            self.assertIsNone(c["corners"][1][none]["brake_d"])
            self.assertAlmostEqual(sum(k["time"] for k in c["corners"]), c["gap"][-1], places=2)

    def test_other_track_is_refused(self):
        other = dict(self.b, track_path="spa 2024 up")
        with self.assertRaises(ValueError):
            compare(self.a, other)


class OverHttp(unittest.TestCase):
    def test_upload_list_compare_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            srv, base = start_server(hub)
            try:
                def call(path, data=None, key="k", method=None, headers=None):
                    h = dict(headers or {})
                    if key:
                        h["X-Team-Key"] = key
                    req = urllib.request.Request(base + path, data=data, headers=h, method=method)
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            body = r.read()
                            if r.headers.get("Content-Encoding") == "gzip":
                                body = gzip.decompress(body)
                            return r.status, json.loads(body)
                    except urllib.error.HTTPError as e:
                        return e.code, None

                up = lambda lap, key="k": call("/api/laps", json.dumps({"lap": lap}).encode(), key)
                self.assertEqual(up(make_lap(), key=None)[0], 401)
                code, a = up(make_lap(late=True, driver="Jim"))
                self.assertEqual((code, a["new"]), (200, True))
                code, b = up(make_lap())
                self.assertEqual(up(make_lap())[1], {"id": b["id"], "new": False})
                bad = make_lap()
                bad["ch"]["v"][3] = -5
                self.assertEqual(up(bad)[0], 400)
                conn = http.client.HTTPConnection(base[7:], timeout=5)     # too big: refused unread
                conn.putrequest("POST", "/api/laps")
                conn.putheader("X-Team-Key", "k")
                conn.putheader("Content-Length", "4000001")
                conn.endheaders()
                self.assertEqual(conn.getresponse().status, 413)
                conn.close()
                self.assertEqual(call("/api/laps", key=None)[0], 401)
                code, lst = call("/api/laps")
                self.assertEqual(sorted(x["driver"] for x in lst["laps"]), ["Bas", "Jim"])
                code, cmp_ = call(f"/api/laps/compare?a={a['id']}&b={b['id']}", headers={"Accept-Encoding": "gzip"})
                self.assertEqual(code, 200)
                self.assertEqual(cmp_["corners"][0]["n"], 1)
                self.assertEqual(cmp_["art"]["id"], 465)
                self.assertTrue(cmp_["art"]["folders"][0].endswith("/465-testring-full/"))
                self.assertEqual(call(f"/api/laps/compare?a={a['id']}&b=0000000000000000")[0], 404)
                self.assertEqual(call(f"/api/laps/{b['id']}")[1]["driver"], "Bas")
                self.assertEqual(call(f"/api/laps/{b['id']}", method="DELETE", key=None)[0], 401)
                self.assertEqual(call(f"/api/laps/{b['id']}", method="DELETE")[0], 200)
                self.assertEqual(call(f"/api/laps/{b['id']}")[0], 404)
                self.assertEqual(len(call("/api/laps")[1]["laps"]), 1)
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()


if __name__ == "__main__":
    unittest.main()
