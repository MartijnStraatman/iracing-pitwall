"""The Coach page: typical laps against each other (coach.py), iRacing's lap files (olap.py), Claude's
advice (advisor.py, the real SDK against a stand-in for Anthropic's API) and the endpoints."""
import copy
import json
import math
import os
import random
import struct
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import advisor                               # noqa: E402
import coach                                 # noqa: E402
import olap                                  # noqa: E402
from hub import Hub, Teams                   # noqa: E402
from laps import LapStore                    # noqa: E402
from tests.olapfile import lap_file          # noqa: E402
from tests.test_hub import Browser           # noqa: E402
from tests.test_laps import make_lap, start_server      # noqa: E402

try:
    import anthropic
    import httpx2
except ImportError:
    anthropic = None

TRACK, CAR = "testring full", "ferrari296gt3"


def stretched(lap, s, d0=1000.0):
    """The lap losing s seconds evenly from d0 metres to the line."""
    lap = copy.deepcopy(lap)
    t, i0 = lap["ch"]["t"], int(d0 // 2)
    for i in range(i0, len(t)):
        t[i] += s * (i - i0) / (len(t) - 1 - i0)
    lap["lap_time"] = round(lap["lap_time"] + s, 3)
    return lap


def drive(driver, late, n=6, seed=1):
    """n laps of one driver: make_lap's, each up to 0.05 s slower in the second corner."""
    rnd, out = random.Random(seed), []
    for k in range(n):
        lap = stretched(make_lap(late=late, driver=driver, lap=k + 1, t_start=100.0 * k), rnd.random() * 0.05)
        lap["id"] = f"{driver}-{k}"
        out.append(lap)
    return sorted(out, key=lambda x: x["lap_time"])


REPORT = {"headline": "Brake later for corner 1.", "summary": "You brake too early in corner 1.",
          "corners": [{"corner": 1, "what": "You brake at 388 m.", "do": "Brake at 400 m."}],
          "strengths": "Corner 2 is as good.", "plan": [{"step": "Drive 5 laps on corner 1 only.", "check": "100 km/h at the slowest point."}]}


class Analysis(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jim, cls.bas = drive("Jim", True), drive("Bas", False, seed=2)
        cls.a = coach.analyze(cls.jim, cls.bas)

    def test_the_corner_that_costs_time_and_what_to_do(self):
        a = self.a
        self.assertEqual((len(a["corners"]), a["worst"], a["main"]["corner"]), (2, [1, 2], 1))       # 2: slower onto the straight before it
        c = a["corners"][0]
        self.assertEqual((c["mine"]["brake_d"], c["ref"]["brake_d"]), (388, 400))
        self.assertEqual((c["mine"]["apex_v"], c["ref"]["apex_v"]), (96, 100))
        for t in ("brake 12 m later", "carry more speed: 100 km/h at the slowest point, not 96", "get to full throttle 20 m sooner"):
            self.assertIn(t, c["todo"])
        self.assertTrue(c["sure"])
        self.assertIn("brake 12 m earlier", c["diffs"])
        self.assertGreater(c["loss"], 2 * a["corners"][1]["loss"])

    def test_everything_adds_up_to_the_typical_laps(self):
        a = self.a
        for c in a["corners"]:
            self.assertAlmostEqual(c["entry"] + c["exit"], c["loss"], delta=0.0021)
        self.assertAlmostEqual(sum(c["loss"] for c in a["corners"]), a["mine"]["typical"] - a["ref"]["typical"], delta=0.003)
        five = [x["lap_time"] for x in self.jim[:5]]
        self.assertAlmostEqual(a["mine"]["typical"], sum(five) / 5, delta=0.001)
        self.assertLessEqual(a["mine"]["ideal"], a["mine"]["best"])

    def test_the_other_way_round_is_where_youre_faster(self):
        a = coach.analyze(self.bas, self.jim)
        self.assertEqual((a["worst"], a["better"], a["main"]), ([], [1, 2], None))
        self.assertEqual(a["corners"][0]["todo"], [])

    def test_against_your_own_best_corners(self):
        laps = drive("Jim", False, 4) + drive("Jim", True, 1)       # one lap with a bad first corner
        a = coach.analyze(sorted(laps, key=lambda x: x["lap_time"]), None, "self")
        self.assertEqual(a["ref"]["best"], a["mine"]["ideal"])
        self.assertTrue(all(c["loss"] >= -0.001 for c in a["corners"]))
        self.assertEqual(a["habits"], [])

    def test_habits(self):
        jim = copy.deepcopy(self.jim)
        for lap in jim:                                             # never quite off the throttle
            lap["ch"]["thr"] = [max(9, x) for x in lap["ch"]["thr"]]
            lap["ch"]["brk"] = [x * 0.8 for x in lap["ch"]["brk"]]
        h = {x["key"]: x for x in coach.analyze(jim, self.bas)["habits"]}
        self.assertEqual((h["overlap"]["mine"], h["overlap"]["ref"]), (100, 0))
        self.assertIn("calibration", h["overlap"]["text"])
        self.assertEqual((h["peak"]["mine"], h["peak"]["ref"], h["peak"]["bad"]), (60, 75, True))
        self.assertFalse(any(x["bad"] for x in coach.analyze(self.bas, self.bas)["habits"]))

    def test_fuel_only_when_every_lap_has_it(self):
        fuel = {x["id"]: 60.0 for x in self.jim[:5]} | {x["id"]: 40.0 for x in self.bas[:5]}
        a = coach.analyze(self.jim, self.bas, fuel=fuel)
        self.assertEqual((a["mine"]["fuel"], a["ref"]["fuel"]), (60, 40))
        fuel.pop(self.jim[0]["id"])
        self.assertIsNone(coach.analyze(self.jim, self.bas, fuel=fuel)["mine"]["fuel"])

    def test_one_lap_each(self):
        with self.assertRaisesRegex(ValueError, "One clean lap"):
            coach.analyze(self.jim[:1], None, "self")
        a = coach.analyze(self.jim[:1], self.bas[:1])
        self.assertEqual(a["worst"][0], 1)
        self.assertIsNone(a["grades"][2]["grade"])

    def test_the_trace_has_speed_throttle_and_brake(self):
        a = coach.analyze(drive("Jim", True), drive("Bas", False))
        t = a["traces"][1]
        for p in (t, t["thr"], t["brk"]):
            self.assertEqual({len(p["mine"]), len(p["ref"])}, {len(t["d"])})
        i = t["d"].index(396)                                    # Jim (388 m) is braking, Bas (400 m) not yet
        self.assertEqual((t["brk"]["mine"][i], t["brk"]["ref"][i], t["thr"]["mine"][i], t["thr"]["ref"][i]), (80, 0, 0, 100))

    def test_the_map(self):
        # make_lap drives a circle; a point every 10 m, so a corner's place is points[apex_d / step]
        mine = drive("Jim", True)
        a = coach.analyze(mine, drive("Bas", False))
        m, r = a["map"], a["len_m"] / (2 * math.pi)
        self.assertEqual((m["step"], len(m["points"])), (10, math.ceil(len(mine[0]["ch"]["t"]) / 5)))
        for x, y in m["points"]:
            self.assertAlmostEqual(math.hypot(x, y), r, delta=r * 0.02)
        for p, q in zip(m["points"], m["points"][1:]):
            self.assertAlmostEqual(math.dist(p, q), 10, delta=0.5)
        self.assertNotIn("points", json.dumps(advisor.facts(a)))              # not for Claude
        for x in mine:                                                       # laps without GPS: no map, the rest the same
            del x["ch"]["lat"], x["ch"]["lon"]
        b = coach.analyze(mine, drive("Bas", False))
        self.assertEqual((b["map"], b["corners"]), (None, a["corners"]))

    def test_nothing_to_compare(self):
        for args in (([], self.bas), (self.jim, []), (self.jim, None)):
            with self.assertRaises(ValueError):
                coach.analyze(*args)
        flat = copy.deepcopy(self.jim[:1])
        flat[0]["ch"]["brk"] = [0] * len(flat[0]["ch"]["brk"])
        with self.assertRaisesRegex(ValueError, "no corner"):
            coach.analyze(flat * 2, None, "self")


class Choosing(unittest.TestCase):
    def setUp(self):
        self.index = [{**{k: v for k, v in x.items() if k != "ch"}, "id": x["id"]} for x in drive("Jim", True) + drive("Bas", False)]

    def test_only_clean_laps_at_pace(self):
        self.index[0]["incidents"] = 1
        self.index[1]["off_s"] = 0.8
        self.index[2]["lap_time"] *= 1.05
        self.assertEqual(len(coach.pick(self.index, TRACK, CAR, "jim")), 3)

    def test_what_it_starts_with(self):
        o = coach.options(self.index)
        self.assertEqual([d["name"] for d in o[0]["drivers"]], ["Bas", "Jim"])
        self.assertEqual(coach.choose(o, "jim"), {"track": TRACK, "car": CAR, "driver": "Jim", "ref": "driver:Bas"})
        self.assertEqual(coach.choose(o, "Bas")["ref"], "driver:Jim")
        self.assertEqual(coach.choose(o, "Bas", driver="Jim", ref="self")["ref"], "self")
        self.assertEqual(coach.choose(o, "Bas", ref="driver:Bas")["ref"], "driver:Jim")          # not against yourself
        self.assertEqual(coach.choose(o, "Bas", ref="ghost:0123456789abcdef")["ref"], "driver:Jim")     # gone, or not yours
        ghost = {"id": "0123456789abcdef", "track_path": TRACK, "car_path": CAR}
        self.assertEqual(coach.choose(o, "Bas", ref="ghost:0123456789abcdef", ghosts=[ghost])["ref"], "ghost:0123456789abcdef")
        self.assertEqual(coach.choose(o, "Bas", ref="ghost:0123456789abcdef", ghosts=[{**ghost, "car_path": "x"}])["ref"], "driver:Jim")
        self.assertIsNone(coach.choose([], "Bas"))

    def test_sessions(self):
        for s in self.index[:3]:
            s["sub"], s["start"] = 901, s["start"] + 86400
        p = coach.sessions(self.index, TRACK, CAR, "Jim")
        self.assertEqual([x["laps"] for x in p], [3, 3])
        self.assertLess(p[0]["start"], p[1]["start"])


class LapFiles(unittest.TestCase):
    def test_a_lap_file_is_the_lap(self):
        lap = make_lap()
        g = olap.read(lap_file(lap, track="testring\\full", driver="Pro"))
        self.assertEqual((g["track_path"], g["car_path"], g["driver"], g["kind"]), (TRACK, CAR, "Pro", "olap"))
        self.assertEqual((g["lap_time"], g["track_len_m"]), (lap["lap_time"], 2000.0))
        self.assertEqual(len(g["ch"]["t"]), len(lap["ch"]["t"]))
        for i in range(0, 1001, 50):
            self.assertAlmostEqual(g["ch"]["t"][i], lap["ch"]["t"][i], delta=0.003)
            self.assertAlmostEqual(g["ch"]["v"][i], lap["ch"]["v"][i], delta=6)
            if lap["ch"]["brk"][i - 1] == lap["ch"]["brk"][i]:       # not where it's just pressed
                self.assertAlmostEqual(g["ch"]["brk"][i], lap["ch"]["brk"][i], delta=0.5)
        a = coach.analyze(drive("Jim", True), [g], "ghost")
        self.assertEqual(a["worst"][0], 1)
        self.assertTrue(any("later" in t for t in a["corners"][0]["todo"]), a["corners"][0]["todo"])

    def test_any_number_of_sectors(self):
        lap = make_lap()
        for n in (1, 2, 3, 4, 5, 6, 7, 13):                         # Misano has 3, as the 3 before the number; Watkins Glen 5, Bathurst 6
            with self.subTest(sectors=n):
                data = lap_file(lap, kind=b"BLAP", sectors=n)
                self.assertEqual(struct.unpack_from("<II", data, 0x5B8), (3, n))
                g = olap.read(data)
                self.assertEqual((g["lap_time"], g["track_len_m"], len(g["ch"]["t"])), (lap["lap_time"], 2000.0, 1001))
                self.assertLess(max(abs(a - b) for a, b in zip(g["ch"]["t"], lap["ch"]["t"])), 0.005)
                for k in ("thr", "brk"):                            # its samples lie between the lap's points
                    for i, x in enumerate(g["ch"][k]):
                        near = lap["ch"][k][max(0, i - 2):i + 3]
                        self.assertTrue(min(near) - 0.3 <= x <= max(near) + 0.3, (k, i, x, near))

    def test_names_with_accents(self):
        for names in ("utf-8", "latin-1"):                          # iRacing's newer files and those of before
            self.assertEqual(olap.read(lap_file(make_lap(), driver="Jos\u00e9 M\u00fcller", names=names))["driver"], "Jos\u00e9 M\u00fcller")

    def test_it_says_what_it_does_not_know(self):
        good = lap_file(make_lap(), version=4)
        self.assertEqual(olap.read(good)["lap_time"], make_lap()["lap_time"])             # another version with the same layout: fine
        moved = good[:0x5B0] + bytes(8) + good[0x5B0:]
        joins = good[:0x5C0] + struct.pack("<f", 300.0) + good[0x5C4:]
        late = good[:0x5B4] + struct.pack("<f", 99.0) + good[0x5B8:]
        nowhere = good[:0x53E] + bytes(64) + good[0x57E:]
        for data, why in ((moved, "no lap time or sectors"), (joins, "sectors don't join"), (late, "times don't add up"), (nowhere, "no car or track")):
            with self.assertRaisesRegex(ValueError, r"layout this hub doesn't know \(version 4: .*" + why):
                olap.read(data)
        with self.assertRaisesRegex(ValueError, "cut short"):
            olap.read(good[:-28])

    def test_speeds_are_measured_the_same_way_against_a_lap_file(self):
        lap = make_lap(driver="Jim")
        g = olap.read(lap_file(lap))                                # the same lap, so nowhere faster or slower
        for i in range(225, 276):                                   # round the first corner's slowest point: on the inside, 5 % fewer metres
            lap["ch"]["v"][i] *= 0.95
        a = coach.analyze([lap], [g], "ghost")
        c = a["corners"][0]
        self.assertAlmostEqual(c["mine"]["apex_v"], c["ref"]["apex_v"], delta=1.5)       # a lap file's is over 8 m, and this corner is a sharp V
        self.assertEqual((c["diffs"], a["worst"]), ([], []))
        m = coach.analyze([lap], [make_lap()], "driver")["corners"][0]["mine"]
        self.assertAlmostEqual(m["apex_v"], 95, delta=0.1)          # against a teammate: both cars' own meters
        self.assertAlmostEqual(lap["ch"]["v"][240], 95, delta=0.1)  # and the lap itself stays as it was

    def test_a_track_length_a_few_metres_off(self):
        lap = make_lap()
        lap["track_len_m"] = 2010.0                                 # the same lap on a slightly longer grid
        a = coach.analyze(drive("Bas", False), [lap], "ghost")
        self.assertLess(abs(a["corners"][0]["mine"]["brake_d"] - a["corners"][0]["ref"]["brake_d"]), 5)
        lap["track_len_m"] = 2400.0
        with self.assertRaisesRegex(ValueError, "another layout"):
            coach.analyze(drive("Bas", False), [lap], "ghost")

    def test_other_files_are_refused(self):
        good = lap_file(make_lap())
        rnd = random.Random(4)
        for data in (b"", b"PK\x03\x04" * 100, good[:4], good[:0x5BC], good[:-500], b"OLAP" + bytes(3000),
                     good[:0x5BC] + b"\xff\xff\xff\xff" + good[0x5C0:], good[:0x90] + bytes(64) + good[0xD0:]):
            with self.assertRaises(ValueError):
                olap.read(data)
        for _ in range(200):                                        # damaged: refused or read, never anything else
            bad = bytearray(good)
            for _ in range(20):
                bad[rnd.randrange(len(bad))] = rnd.randrange(256)
            try:
                olap.read(bytes(bad))
            except ValueError:
                pass

    def test_each_users_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = olap.GhostStore(tmp)
            data = lap_file(make_lap())
            gid, new = st.add(1, data, "pro.olap")
            self.assertEqual((new, st.add(1, data)), (True, (gid, False)))
            self.assertEqual([g["name"] for g in st.list(1)], ["pro.olap"])
            self.assertNotIn("ch", st.list(1)[0])
            self.assertEqual(st.list(2), [])
            self.assertIsNone(st.get(2, gid))
            self.assertFalse(st.delete(2, gid))
            self.assertIsNone(st.get(1, "../1/" + gid))
            self.assertEqual(len(olap.GhostStore(tmp).get(1, gid)["ch"]["t"]), 1001)      # after a restart
            self.assertTrue(st.delete(1, gid))
            self.assertEqual(st.list(1), [])


class Facts(unittest.TestCase):
    def setUp(self):
        self.a = coach.analyze(drive("Jim", True), drive("Bas", False))
        self.f = advisor.facts(self.a)

    def test_no_names_and_no_telemetry(self):
        for a, kind in ((self.a, "driver"), (coach.analyze(drive("Jim", True), None, "self"), "self"),
                        (coach.analyze(drive("Jim", True), drive("Bas", False)[:1], "ghost"), "ghost")):
            text = json.dumps(advisor.facts(a))
            for word in ("Jim", "Bas", "Test Ring", "testring", "traces"):
                self.assertNotIn(word, text, kind)
            self.assertLess(len(text), 8000)

    def test_numbers_that_arent_measurements(self):
        self.assertEqual(advisor.strange_numbers(REPORT, self.f), [])
        rep = {**REPORT, "headline": "Gain 0.7 s: brake at 412 m, not 388.",
               "summary": "Repeat for 15 minutes, then 3 to 5 clean laps. Full throttle is 100 %."}
        self.assertEqual(advisor.strange_numbers(rep, self.f), ["0.7", "412"])
        best = advisor._clock(self.a["mine"]["best"])
        self.assertEqual(advisor.strange_numbers({**REPORT, "summary": f"Your best is {best}, not 9:59.999."}, self.f), ["9:59.999"])

    def test_only_corners_that_exist(self):
        rep = advisor.check({**REPORT, "corners": [{"corner": 9, "what": "x", "do": "y"}, *REPORT["corners"]]}, self.f)
        self.assertEqual([c["corner"] for c in rep["corners"]], [1])
        for bad in (None, [], {}, {"headline": "x"}):
            with self.assertRaises(ValueError):
                advisor.check(bad, self.f)


@unittest.skipIf(anthropic is None, "needs the hub group (anthropic)")
class Asking(unittest.TestCase):
    """advisor.Claude with the real SDK; the answers come from here."""

    def setUp(self):
        self.f = advisor.facts(coach.analyze(drive("Jim", True), drive("Bas", False)))
        self.sent, self.answers = [], []

    def claude(self, *answers):
        self.answers = list(answers)

        def answer(req):
            self.sent.append((req, json.loads(req.content)))
            code, body = self.answers.pop(0)
            return httpx2.Response(code, json=body)
        c = advisor.Claude("test-key", http_client=httpx2.Client(transport=httpx2.MockTransport(answer)))
        c.client = c.client.with_options(max_retries=0)
        return c

    @staticmethod
    def says(rep, stop="end_turn"):
        return 200, {"id": "msg_1", "type": "message", "role": "assistant", "model": advisor.MODEL, "stop_reason": stop, "stop_sequence": None,
                     "content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                                 {"type": "text", "text": rep if isinstance(rep, str) else json.dumps(rep)}],
                     "usage": {"input_tokens": 1000, "output_tokens": 200}}

    def test_a_report(self):
        rep, used = self.claude(self.says(REPORT)).write(self.f)
        self.assertEqual((rep["headline"], rep["unchecked"]), (REPORT["headline"], []))
        self.assertEqual(used, {"model": advisor.MODEL, "in": 1000, "out": 200})
        req, body = self.sent[0]
        self.assertEqual((req.url.path, req.headers["authorization"]), ("/v1/messages", "Bearer test-key"))
        self.assertIn("server-side-fallback-2026-07-01", req.headers["anthropic-beta"])
        self.assertEqual((body["model"], body["fallbacks"], body["output_config"]["effort"]), (advisor.MODEL, "default", "medium"))
        self.assertEqual(body["output_config"]["format"]["type"], "json_schema")
        self.assertNotIn("Jim", req.content.decode())

    def test_a_made_up_number_is_corrected_once(self):
        wrong = {**REPORT, "headline": "Gain 0.7 s in corner 1."}
        rep, used = self.claude(self.says(wrong), self.says(REPORT)).write(self.f)
        self.assertEqual((rep["headline"], rep["unchecked"], used["in"]), (REPORT["headline"], [], 2000))
        msgs = self.sent[1][1]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(msgs[1]["content"][0]["signature"], "sig")           # its thinking goes back unchanged
        self.assertIn("0.7", msgs[2]["content"])
        rep, _ = self.claude(self.says(wrong), self.says(wrong)).write(self.f)
        self.assertEqual(rep["unchecked"], ["0.7"])                           # still there: shown as such
        rep, _ = self.claude(self.says(wrong), (529, {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})).write(self.f)
        self.assertEqual(rep["unchecked"], ["0.7"])

    def test_what_can_go_wrong(self):
        err = lambda code, kind: (code, {"type": "error", "error": {"type": kind, "message": "no"}})
        for answer, words, billed in (
                (err(401, "authentication_error"), "API key", False), (err(429, "rate_limit_error"), "Too many", False),
                (err(529, "overloaded_error"), "isn't available", False), (err(400, "invalid_request_error"), "refused the request", False),
                (self.says("", "refusal"), "declined", True), (self.says('{"headl', "max_tokens"), "too long", True),
                (self.says("", "schema_enforcement_failed"), "wasn't usable", True), (self.says("{}"), "wasn't usable", True)):
            with self.assertRaisesRegex(advisor.AdviceError, words) as e:
                self.claude(answer).write(self.f)
            self.assertEqual(e.exception.billed, billed, words)

    def test_off_without_a_key(self):
        self.assertIsNone(advisor.Claude.from_env({}))
        self.assertEqual(advisor.Claude.from_env({"ANTHROPIC_API_KEY": "x"}).model, advisor.MODEL)


class Writer:
    """Stands in for advisor.Claude."""
    model = "test-model"

    def __init__(self):
        self.seen, self.fail = [], None

    def write(self, f):
        self.seen.append(f)
        if self.fail:
            raise self.fail
        return {**copy.deepcopy(REPORT), "unchecked": []}, {"model": self.model, "in": 10, "out": 5}


class OverHttp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        store = LapStore(self.tmp.name)
        for lap in drive("Jim", True) + drive("Bas", False):
            lap.pop("id")
            store.add(lap)
        self.teams = Teams(self.tmp.name, "k", first=Hub("k", self.tmp.name))
        self.srv, self.base = start_server(self.teams)
        self.jim = Browser(self.base)
        self.assertEqual(self.jim("/api/setup", {"key": "k", "name": "Jim", "password": "jim-secret"})[0], 200)
        token = self.jim("/api/team/invites", {})[1]["token"]
        self.bas = Browser(self.base)
        self.assertEqual(self.bas("/api/link", {"token": token, "name": "Bas", "password": "bas-secret"})[0], 200)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.teams.close()

    def upload(self, who, data, headers=None):
        h = {"Cookie": who.cookie, "X-Teamdash": "1", "Content-Type": "application/octet-stream", **(headers or {})}
        req = urllib.request.Request(self.base + "/api/coach/ghosts?name=pro%20lap.olap", data=data, headers={k: v for k, v in h.items() if v})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait(self, who, q=""):
        for _ in range(200):
            v = who("/api/coach" + q)[1]
            if not v["advice"]["running"]:
                return v
            time.sleep(0.02)
        self.fail("still writing")

    def test_the_page(self):
        code, v = self.jim("/api/coach")
        self.assertEqual((code, v["sel"]["driver"], v["sel"]["ref"], v["mine"]), (200, "Jim", "driver:Bas", True))
        self.assertEqual(v["analysis"]["main"]["corner"], 1)
        self.assertEqual((v["advice"]["on"], v["advice"]["report"]), (False, None))
        self.assertEqual(self.bas("/api/coach")[1]["sel"]["driver"], "Bas")
        self.assertEqual(self.jim("/api/coach?ref=self")[1]["analysis"]["kind"], "self")
        self.assertEqual(Browser(self.base)("/api/coach")[0], 401)
        v = Browser(self.base)("/api/coach", key="k")[1]                      # an agent key: no user, no advice
        self.assertEqual((v["advice"], v["ghosts"], v["analysis"] is not None), (None, [], True))
        self.assertEqual(self.jim("/api/coach/advice", {})[0], 503)
        self.assertEqual(Browser(self.base)("/api/coach/advice", {}, key="k")[0], 403)

    def test_a_lap_file_is_only_its_uploaders(self):
        code, d = self.upload(self.jim, lap_file(make_lap(), track="testring\\full"))
        self.assertEqual((code, d["new"], d["ghost"]["name"]), (200, True, "pro lap.olap"))
        ref = "ghost:" + d["ghost"]["id"]
        v = self.jim("/api/coach?ref=" + ref)[1]
        self.assertEqual((v["sel"]["ref"], v["analysis"]["kind"], v["ghosts"][0]["fits"]), (ref, "ghost", True))
        v = self.bas("/api/coach?driver=Jim&ref=" + ref)[1]
        self.assertEqual((v["sel"]["ref"], v["ghosts"]), ("driver:Bas", []))
        self.assertEqual(self.bas("/api/coach/ghosts/" + d["ghost"]["id"], method="DELETE")[0], 404)
        self.assertEqual(self.upload(self.jim, b"nonsense")[0], 400)
        self.assertEqual(self.upload(self.jim, b"x", {"X-Teamdash": None})[0], 403)
        self.assertEqual(self.upload(self.jim, b"x", {"Cookie": None})[0], 401)
        self.assertEqual(self.jim("/api/coach/ghosts/" + d["ghost"]["id"], method="DELETE")[0], 200)
        self.assertEqual(self.jim("/api/coach?ref=" + ref)[1]["sel"]["ref"], "driver:Bas")

    def test_the_advice_is_written_once_and_kept(self):
        w = self.teams.claude = Writer()
        self.teams.ai_monthly = 3
        self.assertEqual(self.jim("/api/coach")[1]["advice"]["left"], 3)
        self.assertEqual(self.jim("/api/coach/advice", {"driver": "Jim", "ref": "driver:Bas"})[0], 202)
        s = self.wait(self.jim)["advice"]
        self.assertEqual((s["report"]["headline"], s["current"], s["left"], s["error"]), (REPORT["headline"], True, 2, None))
        self.assertNotIn("Jim", json.dumps(w.seen[0]))
        self.assertIsNone(self.bas("/api/coach?driver=Jim&ref=driver:Bas")[1]["advice"]["report"])     # only its user's
        self.assertIsNone(self.jim("/api/coach?ref=self")[1]["advice"]["report"])                       # another comparison
        lap = stretched(make_lap(late=True, driver="Jim", lap=50, t_start=9000), -0.4)
        lap["sub"] = 901
        self.assertEqual(self.jim("/api/laps", {"lap": lap})[0], 200)
        s = self.jim("/api/coach")[1]["advice"]
        self.assertEqual((s["report"]["headline"], s["current"]), (REPORT["headline"], False))           # new laps since

        w.fail = advisor.AdviceError("Claude isn't available.")
        self.jim("/api/coach/advice", {})
        s = self.wait(self.jim)["advice"]
        self.assertEqual((s["error"], s["left"], s["report"]["headline"]), ("Claude isn't available.", 2, REPORT["headline"]))
        w.fail = RuntimeError("a bug")
        self.jim("/api/coach/advice", {})
        self.assertIn("went wrong", self.wait(self.jim)["advice"]["error"])
        w.fail = advisor.AdviceError("declined", billed=True)
        self.jim("/api/coach/advice", {})
        self.assertEqual(self.wait(self.jim)["advice"]["left"], 1)
        w.fail = None
        self.jim("/api/coach/advice", {})
        self.assertEqual(self.wait(self.jim)["advice"]["left"], 0)
        self.assertEqual(self.jim("/api/coach/advice", {})[0], 429)
        self.assertEqual(self.bas("/api/coach/advice", {})[0], 429)                                       # the team's limit

    def test_fuel_from_the_teams_laps(self):
        hub = self.teams.hub(1)
        for i, name, litres in ((0, "Bas", 50.0), (1, "Jim", 70.0)):
            car = hub._car(f"900_0_{i}")
            for k in range(1, 7):
                car.laps[k] = {"lap": k, "driver": name, "fuel_start": litres}
        a = self.jim("/api/coach")[1]["analysis"]
        self.assertEqual((a["mine"]["fuel"], a["ref"]["fuel"]), (70, 50))
        car.laps[1]["driver"] = "Someone else"
        hub.coached.clear()
        ids = [s for s in hub.laps.list() if s["driver"] == "Jim"]
        self.assertEqual(len(hub.lap_fuel(ids)), 5)


if __name__ == "__main__":
    unittest.main()
