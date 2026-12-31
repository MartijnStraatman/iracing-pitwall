"""iRacing's season schedule (season.py): reading a PDF laid out as iRacing's, what the hub makes of it for
the Stint plan page, and the hub fetching it (from a stand-in for iRacing's server)."""
import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import season                                  # noqa: E402
import simulate_team as S                      # noqa: E402
from hub import Hub, Teams                     # noqa: E402
from schedpdf import TRACKS, schedule_pdf      # noqa: E402
from test_hub import drive, start_server       # noqa: E402

FIRST = dt.date(2026, 12, 19)                  # a Saturday
utc = lambda *a: dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp()


class Read(unittest.TestCase):
    def test_every_race(self):
        d = season.read(schedule_pdf(FIRST))
        self.assertEqual((d["series"], d["season"]), ("GT Endurance Series by Somebody", "2027 Season 1"))
        self.assertEqual([w["track"] for w in d["weeks"]], TRACKS)          # a long name on two lines, an umlaut, over two pages
        self.assertEqual([w["week"] for w in d["weeks"]], [1, 2, 3, 4, 5, 6])
        self.assertEqual({w["minutes"] for w in d["weeks"]}, {180})
        self.assertEqual(d["weeks"][2]["starts"], [utc(2027, 1, 2, 9), utc(2027, 1, 2, 19), utc(2027, 1, 3, 17)])

    def test_when_a_series_races(self):
        sat = dt.date(2027, 1, 2)
        for when, want in (("Races every other Saturday at 2, 7, 18 GMT and Sunday at 14 GMT",
                            [utc(2027, 1, 2, 2), utc(2027, 1, 2, 7), utc(2027, 1, 2, 18), utc(2027, 1, 3, 14)]),
                           ("Races Saturday at 9:30 GMT", [utc(2027, 1, 2, 9, 30)]),
                           ("Races every 2 hours at :15 past", [])):
            self.assertEqual(season.starts(when, sat), want, when)
        self.assertEqual(season.starts("Races Friday at 19 GMT, Saturday at 7 GMT", dt.date(2027, 1, 1)), [utc(2027, 1, 1, 19), utc(2027, 1, 2, 7)])

    def test_rather_nothing_than_something_wrong(self):
        good = schedule_pdf(FIRST)
        for bad, why in ((b"<html>", "not a PDF"), (b"%PDF-1.4\n", "isn't in"), (good[:len(good) // 3], "isn't in|damaged|week"),
                         (schedule_pdf(FIRST, name="Another Name"), "isn't in"), (schedule_pdf(FIRST, when="Races every 2 hours"), "different"),
                         (schedule_pdf(FIRST, when="Races every 2 hours GMT"), "week 1")):
            with self.assertRaisesRegex(ValueError, why):
                season.read(bad)

    def test_a_huge_one_is_refused(self):
        real, season.MAX_TEXT = season.MAX_TEXT, 2000
        try:
            with self.assertRaisesRegex(ValueError, "too big"):
                season.read(schedule_pdf(FIRST))
        finally:
            season.MAX_TEXT = real


class OnTheHub(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub("k", self.tmp.name)
        self.addCleanup(lambda: self.hub.close())
        self.hub.season.put(schedule_pdf(FIRST), now=utc(2026, 12, 31, 12))

    def drive(self, laps=6):
        """Our simulated race's car: its session can be made any track's."""
        drive(S.TeamRace(), self.hub, laps)
        return next(iter(self.hub.cars.values()))

    def doc(self, car, track, start):
        return {"track": track, "car": self.hub.fuel.catalog.car_key(car.meta.get("car_path") or car.meta["car_name"]), "start": start,
                "minutes": 180, "drivers": [{"name": n} for _, n in S.DRIVERS]}

    def test_the_next_race_and_its_plan(self):
        v = self.hub.season_view(utc(2027, 1, 2, 12))
        self.assertEqual([w["track"] for w in v["weeks"]][:4], ["monza full", "roadamerica full", "Circuit Paul Ricard - Grand Prix", "lemans full"])
        w = v["weeks"][2]
        self.assertEqual([s["over"] for s in w["starts"]], [True, False, False])
        self.assertEqual(w["starts"][1]["green"] - w["starts"][1]["at"], season.GREEN_S)
        self.assertEqual({s["plan"] for w in v["weeks"] for s in w["starts"]}, {None})
        pid, _ = self.hub.plans.put({"track": w["track"], "car": "ferrari296gt3", "start": w["starts"][1]["green"], "minutes": 180})
        self.hub.plans.put({"track": "monza full", "car": "ferrari296gt3", "start": w["starts"][2]["green"], "minutes": 180})     # not its track
        self.assertEqual([s["plan"] for s in self.hub.season_view(utc(2027, 1, 2, 12))["weeks"][2]["starts"]], [None, pid, None])

    def test_our_coming_race(self):
        """For Home: the race we made a plan for, also when the season has one before it; without a plan the season's next."""
        plan = lambda w, start, **k: self.hub.plans.put({"track": w["track"], "car": "ferrari296gt3", "start": start, "minutes": 180, **k})[0]
        drivers = [{"name": n, "dry": {"lap": 115.0, "fpl": 3.4}} for n in ("Jim", "Bas")]
        nr = lambda *a: self.hub.next_race(utc(*a))
        w3, w4 = self.hub.season_view(utc(2027, 1, 1))["weeks"][2:4]
        r = nr(2027, 1, 1)
        self.assertEqual((r["track_name"], r["week"], r["weeks"], r["plan"], len(r["starts"]), r["at"]), ("Circuit Paul Ricard - Grand Prix", 3, 6, None, 3, utc(2027, 1, 2, 9)))
        self.assertEqual(len(nr(2027, 1, 2, 12)["starts"]), 2)                       # Saturday morning's is over
        pid = plan(w3, w3["starts"][1]["green"] + 300, drivers=drivers)              # Saturday evening, the green flag set 5 minutes later
        r = nr(2027, 1, 1)
        self.assertEqual((r["at"], r["green"], r["plan"]["id"], r["plan"]["drivers"]), (utc(2027, 1, 2, 19), w3["starts"][1]["green"] + 300, pid, ["Jim", "Bas"]))
        s = r["plan"]["stints"]
        self.assertEqual((s[0]["driver"], s[0]["from"], s[-1]["to"], len(s) - 1), ("Jim", r["green"], r["plan"]["finish"], r["plan"]["stops"]))
        self.assertEqual(self.hub.next_race(r["green"] - 1)["week"], 3)
        self.assertEqual(self.hub.next_race(r["green"] + 1)["week"], 4)              # we raced: not Sunday's start of the same week
        own = plan({"track": "spa 2024 up"}, utc(2027, 1, 1, 18))                    # a race of our own, before it; no drivers yet
        r = nr(2027, 1, 1)
        self.assertEqual((r["track"], r["week"], r["at"], r["plan"]["id"], r["plan"]["stints"]), ("spa 2024 up", None, None, own, []))
        self.assertTrue(r["plan"]["missing"])
        self.hub.plans.delete(own)
        later = plan(w4, w4["starts"][0]["green"])
        self.assertEqual((nr(2027, 1, 1)["week"], nr(2027, 1, 1)["plan"]["id"]), (3, pid))        # two planned: the first
        self.hub.plans.delete(pid)
        r = nr(2027, 1, 1)                                                           # week 3 isn't planned: not our race
        self.assertEqual((r["week"], r["plan"]["id"], r["at"], len(r["starts"])), (4, later, utc(2027, 1, 9, 9), 1))
        r = nr(2027, 1, 9, 12)                                                       # raced it: without another plan the season's next
        self.assertEqual((r["week"], r["plan"], len(r["starts"])), (5, None, 3))
        self.assertIsNone(nr(2028, 1, 1))

    def test_no_season_and_no_plan(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(Hub("k", d).next_race())

    def test_due_once_a_day_and_kept(self):
        t = utc(2026, 12, 31, 12)
        self.assertFalse(self.hub.season.due(t + 3600))
        self.assertTrue(self.hub.season.due(t + 90000))
        with self.assertRaises(ValueError):
            self.hub.season.put(b"%PDF nothing", now=t + 90000)
        self.assertEqual(len(Hub("k", self.tmp.name).season_view(t)["weeks"]), 6)

    def test_green_as_in_our_own_race(self):
        c = self.drive()
        green = utc(2026, 12, 19, 19, 17)
        c.race, c.race_wall = {**c.race, "green_t": c.race_t - 600}, green + 620                  # a race in this series: 17 minutes and 20 s after 19:00
        v = self.hub.season_view(utc(2027, 1, 1))
        self.assertEqual((v["green_after"], v["green_races"]), (17 * 60, 1))
        c.race_wall = utc(2026, 12, 23, 20)                                                       # some other race
        self.assertEqual(self.hub.season_view(utc(2027, 1, 1))["green_races"], 0)

    def test_a_track_iracings_list_lacks(self):
        """A plan made by the schedule's name, before anyone drove there: practice there must still count, and
        so must fuel data given before and after."""
        name, path = "Circuit Paul Ricard - Grand Prix", "somepath gp"
        self.assertIn(name, [t["key"] for t in self.hub.fuel_doc()["known"]["tracks"]])           # to give fuel data for
        c = self.drive()
        doc = self.doc(c, name, time.time() + 86400)
        self.hub.set_fuel({"defaults": {}, "models": {}, "tracks": {name: {doc["car"]: 3.33}}})
        pid, _ = self.hub.plans.put(doc)
        fuel = lambda: {n: x["dry"]["fpl"] for n, x in self.hub.plan_view(pid)["numbers"]["drivers"].items()}
        self.assertEqual({(x["v"], x["from"]) for x in fuel().values()}, {(3.33, "fuel data")})
        c.meta.update(track=name, track_path=path)                                                # and now we drove there
        self.assertTrue(any(x["from"].endswith("laps") for x in fuel().values()), fuel())
        self.assertEqual(self.hub.season_view(utc(2027, 1, 1))["weeks"][2]["track"], path)
        self.hub.fuel_doc()
        self.assertEqual(list(self.hub.fuel.doc["tracks"]), [path])
        c.laps.clear()
        self.assertEqual({(x["v"], x["from"]) for x in fuel().values()}, {(3.33, "fuel data")})
        self.assertTrue(self.hub._plan_same(doc, c.meta))
        self.assertFalse(self.hub._plan_same(doc, {**c.meta, "track": "Misano", "track_path": "misano gp"}))

    def test_the_dashboard_gets_it(self):
        srv, url = start_server(self.hub)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        def get(path):
            with urllib.request.urlopen(urllib.request.Request(url + path, headers={"X-Team-Key": "k"}), timeout=5) as r:
                return json.loads(r.read())
        self.assertIn("race", get("/api/next-race"))
        s = get("/api/plans")["season"]
        self.assertEqual((len(s["weeks"]), s["error"], s["read_at"]), (6, None, utc(2026, 12, 31, 12)))


class Fetch(unittest.TestCase):
    """The hub gets the PDF from iRacing's server: here one that gives what `answer` says."""

    def setUp(self):
        test = self
        self.answer, self.asked = (200, schedule_pdf(FIRST)), []

        class Server(BaseHTTPRequestHandler):
            def do_GET(self):
                test.asked.append(self.path)
                code, body = test.answer
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(OSError):               # the hub stops reading a file that's too big
                    self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.srv = HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.set("URL", f"http://127.0.0.1:{self.srv.server_address[1]}/SeasonSchedule.pdf")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def set(self, name, value):
        self.addCleanup(setattr, season, name, getattr(season, name))
        setattr(season, name, value)

    def fetch(self, store, now=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return store.fetch(now), out.getvalue()

    def test_what_goes_wrong_leaves_the_schedule_as_it_was(self):
        s = season.SeasonStore(self.dir)
        ok, said = self.fetch(s, 1000.0)
        self.assertTrue(ok)
        self.assertIn("2027 Season 1: 6 weeks", said)
        for answer, why in (((403, b"no"), "iRacing answered 403"), ((200, b"<html>"), "not a PDF"), ((200, b"%PDF" + bytes(season.MAX_FILE)), "too big")):
            self.answer = answer
            ok, said = self.fetch(s, 90000.0)
            self.assertFalse(ok)
            self.assertRegex(s.error, why)
            self.assertIn(s.error, said)
            self.assertEqual(self.fetch(s, 90000.0), (False, ""))           # said once
            self.assertEqual((len(s.doc["weeks"]), s.read_at), (6, 1000.0))
        self.answer = 200, schedule_pdf(FIRST, tracks=TRACKS[:3])
        self.assertTrue(self.fetch(s, 90000.0)[0])
        self.assertEqual((s.error, len(s.doc["weeks"]), season.SeasonStore(self.dir).read_at), (None, 3, 90000.0))

    def test_no_way_out(self):
        self.set("URL", "http://127.0.0.1:9/SeasonSchedule.pdf")             # nobody listens there
        hub = Hub("k", self.dir)
        self.addCleanup(hub.close)
        self.assertFalse(self.fetch(hub.season)[0])
        v = hub.season_view()
        self.assertEqual((v["series"], v["weeks"]), (None, []))
        self.assertIn("can't be fetched", v["error"])

    def test_by_itself_for_every_team(self):
        self.set("RETRY_S", 0.02)
        self.answer = 503, b""
        teams = Teams(self.dir, "k")
        self.addCleanup(teams.close)
        tid = teams.accounts.create_team("Second")

        def until(what):
            for _ in range(500):
                if what():
                    return
                time.sleep(0.01)
            self.fail("not in 5 s")
        with contextlib.redirect_stdout(io.StringIO()):
            teams.season.start()
            until(lambda: len(self.asked) >= 2)                              # tries again
            self.answer = 200, schedule_pdf(FIRST)
            until(lambda: teams.season.doc)
            for t in (1, tid):
                self.assertEqual(len(teams.hub(t).season_view()["weeks"]), 6)
            n = len(self.asked)
            time.sleep(0.2)
            self.assertEqual(len(self.asked), n)                             # and not again that day
            teams.season.read_at -= 90000
            until(lambda: len(self.asked) > n and not teams.season.due(time.time()))    # asked and saved: its folder goes next


if __name__ == "__main__":
    unittest.main()
