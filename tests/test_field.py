"""The opponents' pit-stop predictor: pitpredict's model in the agents (fieldwatch.py), and on the
hub the field store, the fuel data and the report."""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulate_field as F                    # noqa: E402
import simulate_team as S                     # noqa: E402
from agent import HubClient, TeamAgent, cap_backlog, import_fuel    # noqa: E402
from fieldreport import report_data           # noqa: E402
from fieldstore import Catalog, FieldSession, FuelConfig, validate  # noqa: E402
from fieldwatch import FieldWatcher           # noqa: E402
from hub import Hub, serve                    # noqa: E402
from pitcore import (STOP_KINDS, Config, EventLog, SessionMeta, Snapshot, Tracker, evaluate,   # noqa: E402
                     is_race_type, read_session_meta, read_snapshot, summarize)

MERCEDES = "Mercedes-AMG GT4"                # in the fake race, not in its fuel data
CATALOG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "iracing_catalog.json")


def reference_events(seed=7, meta_every_s=5.0):
    """The fake race through pitcore the way pitpredict's App drove it: no teamdash code."""
    ir, log, tr, last_meta, last_num = F.FakeIR(seed), EventLog(), None, -1e9, None
    while not ir.done:
        ir.step(0.1)
        now, snap = F.sim_clock(ir), read_snapshot(ir)
        switched = last_num is not None and snap.session_num != last_num
        last_num = snap.session_num
        if switched or now - last_meta >= (meta_every_s if tr else 1.0):
            last_meta = now
            meta = read_session_meta(ir, snap.session_num)
            if not is_race_type(meta.session_type):
                continue
            tr = tr or Tracker(Config(F.CONFIG), log)
            tr.set_meta(meta, snap.player_idx)
        if tr:
            tr.tick(snap)
    tr.finish_session("sim_end")
    return log.events


def fev(agent, seq, ev, sub=1, num=2, name=None):
    return {"type": "fev", "agent_id": agent, "from": name or agent, "sub": sub, "session_num": num,
            "car": 3, "seq": seq, "ev": ev}


def table(agent, sub=1, num=2):
    return {"type": "field", "agent_id": agent, "from": agent, "sub": sub, "session_num": num, "car": 3,
            "view": {"rows": []}, "cfg_version": "v1"}


def start_server(hub):
    srv = serve(hub, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def call(url, key=None, data=None, method=None, headers=None):
    """(status, headers, body) of a request."""
    h = dict(headers or {})
    if key:
        h["X-Team-Key"] = key
    if data is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


class FieldRace(unittest.TestCase):
    """The fake multiclass race through a FieldWatcher into the hub."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.hub = Hub("k", cls.tmp.name)
        cls.watcher = FieldWatcher("sim", "a1", Config(F.CONFIG))
        cls.before = {}                                  # the fuel data editor's session during practice/qualifying

        def look(ir):
            if ir["SessionNum"] in (0, 1):
                cls.before[ir["SessionNum"]] = cls.hub.fuel_doc()["session"]
        F.run([(cls.watcher, True, cls.hub.push)], on_step=look)
        cls.sess = cls.hub.field.get()
        cls.events = cls.sess.events()

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        cls.tmp.cleanup()

    def test_hub_has_exactly_what_pitcore_logged(self):
        self.assertEqual(json.loads(json.dumps(self.events)), json.loads(json.dumps(reference_events())))

    def test_one_session_for_the_race_only(self):
        self.assertEqual([s.key for s in self.hub.field.recent()], ["12345_2"])

    def test_report_scores_like_pitcore(self):
        rep, rows = report_data(self.events), evaluate(self.events)
        self.assertEqual(rep["summary"], summarize(rows))
        for k in rep["kinds"]:
            self.assertEqual({x: k.get(x) for x in summarize(rows, (k["kind"],))},
                             summarize(rows, (k["kind"],)))
        self.assertEqual([k["kind"] for k in rep["kinds"]], list(STOP_KINDS))
        self.assertEqual(sum(h["n"] for h in rep["horizon"]), rep["summary"]["n"])
        self.assertEqual(len(rep["stops"]), sum(1 for e in self.events if e["type"] == "stop"))
        bmw = next(c for c in rep["cars"] if c["car"] == 4)      # the BMW that stops 2.3 laps early
        self.assertEqual(bmw["scored"], rep["summary"]["n"])
        self.assertAlmostEqual(bmw["mae"], rep["summary"]["mae"])
        merc = next(c for c in rep["cars"] if c["model"] == MERCEDES)
        self.assertIn("no fuel data", merc["notes"])

    def test_report_history_and_own_car_check(self):
        rep = report_data(self.events)
        player = next(h for h in rep["history"] if h["player"])
        self.assertGreater(len(player["preds"]), 30)
        self.assertTrue(all(len(p) == 5 for p in player["preds"]))
        self.assertTrue(any(h["cautions"] for h in rep["history"]))
        fc = rep["fuel_check"]
        self.assertGreater(fc["n"], 30)
        self.assertLess(abs(fc["mean"]), 3.0)                    # the fill rate is right in the fuel data
        self.assertEqual(fc["from_team_laps"], 0)                # this PC drove all race

    def test_field_table(self):
        view = self.sess.view(time.time())
        f = view["field"]
        self.assertEqual(view["source"]["name"], "sim")
        self.assertEqual(len(f["rows"]), 11)
        self.assertEqual(f["unknown_cars"], [MERCEDES])
        states = {r["car"]: r["state"] for r in f["rows"]}
        self.assertEqual(states[11], "no_fuel_data")
        self.assertEqual(states[7], "out")                       # retired
        self.assertTrue(f["race_over"])
        self.assertEqual([r["pos"] for r in f["rows"] if r["state"] != "out"], list(range(1, 11)))

    def test_fuel_data_editor_gets_the_cars_before_the_race(self):
        race_cars = next(e for e in self.events if e["type"] == "meta")["cars"]
        want = {c["car_name"] for c in race_cars}
        for num, kind in ((0, "Practice"), (1, "Lone Qualify")):
            s = self.before[num]
            self.assertEqual((s["key"], s["session_type"], s["track"]), (f"12345_{num}", kind, self.sess.meta()["track"]))
            self.assertEqual({m["name"] for m in s["models"]}, want)
            self.assertEqual(sum(m["cars"] for m in s["models"]), len(race_cars))
            self.assertEqual([m["name"] for m in s["models"] if m["player"]],
                             [c["car_name"] for c in race_cars if c["player"]])
            self.assertEqual([a["name"] for a in s["agents"]], ["sim"])
        after = self.hub.fuel_doc()["session"]                   # the race, once it is predicted
        self.assertEqual((after["key"], after["session_type"]), ("12345_2", "Race"))

    def test_fuel_data_editor_offers_every_model_and_track_seen(self):
        meta = self.sess.meta()
        known = self.hub.fuel_doc()["known"]
        self.assertEqual(known["tracks"], [{"name": meta["track"], "path": "simraceway gp", "key": "simraceway gp"}])
        self.assertEqual({m["name"] for m in known["models"]}, {c["car_name"] for c in meta["cars"]})
        bmw = next(m for m in known["models"] if m["name"] == "BMW M4 GT3")
        self.assertEqual((bmw["path"], bmw["key"]), ("bmwm4gt3", "bmwm4gt3"))     # the sim's CarPath, in iRacing's list
        merc = next(m for m in known["models"] if m["name"] == MERCEDES)
        car = next(c for c in meta["cars"] if c["car_name"] == MERCEDES)
        self.assertEqual((merc["class"], merc["color"]), (car["class"], car["class_color"]))
        self.assertEqual([m["class"] for m in known["models"]], sorted(m["class"] for m in known["models"]))
        later = self.hub.fuel_doc(now=time.time() + 13 * 3600)          # the race is no current session
        self.assertIsNone(later["session"])
        self.assertEqual(later["known"], known)                           # its cars are still offered
        with contextlib.redirect_stdout(io.StringIO()):          # from the saved race, after a restart
            again = Hub("k", self.tmp.name)
        try:
            self.assertEqual(again.fuel_doc()["known"], known)
            again.field.ingest_cars({"type": "cars", "agent_id": "a9", "sub": 99, "session_num": 0,       # an older agent:
                                     "track": "Circuit de Spa-Francorchamps - Grand Prix Pits",       # names only
                                     "session_type": "Practice", "cars": [{"car_name": "Ford Mustang GT3", "class": "GT3"}]}, time.time())
            known2 = again.fuel_doc()["known"]
            self.assertEqual([(t["name"], t["key"]) for t in known2["tracks"]],
                             [("Circuit de Spa-Francorchamps - Grand Prix Pits", "spa 2024 up"), (meta["track"], "simraceway gp")])
            self.assertIn({"name": "Ford Mustang GT3", "path": None, "key": "fordmustanggt3", "class": "GT3", "color": None},
                          known2["models"])
            self.assertEqual(again.fuel_doc()["session"]["track_key"], "spa 2024 up")
        finally:
            again.close()

    def test_restarted_hub_reloads_the_field(self):
        with contextlib.redirect_stdout(io.StringIO()):
            again = Hub("k", self.tmp.name)
        try:
            self.assertEqual(again.cars, {})                     # field files are not team cars
            sess = again.field.get("12345_2")
            self.assertEqual(sess.events(), self.events)
            self.assertEqual(report_data(sess.events()), report_data(self.events))
        finally:
            again.close()


class OwnCarInPractice(unittest.TestCase):
    """Monza practice, 2026-12-18: the agent started while the car was in the garage, where the sim
    reads 0 L. That became our car's fuel, so at its stop it was at -64.7 L and its fuel per lap was
    cut from 3.4 to 2.72."""

    def test_fuel_from_the_gauge_once_the_car_is_out(self):
        porsche = "Porsche 911 GT3 R (992)"
        log = EventLog()
        tr = Tracker(Config({"cars": {porsche: {"fuel_per_lap": 3.4, "tank_l": 100}}}), log, practice=True)
        tr.set_meta(SessionMeta(track="Monza", track_len_m=5750.0, session_num=0, session_type="Practice",
                                drivers={0: {"CarIdx": 0, "UserName": "Jim", "CarScreenName": porsche}}), 0)
        clock = {"t": 0.0}

        def tick(surf, prog, on_pit, fuel):
            lc, pct = (int(prog), prog % 1.0) if prog is not None else (-1, -1.0)
            tr.tick(Snapshot(t=clock["t"], session_num=0, session_state=4, session_flags=0, time_remain=3600.0,
                             laps_remain=None, lap_completed=[lc], lap_dist_pct=[pct], surface=[surf],
                             on_pit_road=[on_pit], position=[1], class_position=[1], tire_compound=[0],
                             player_idx=0, player_fuel=fuel))
            clock["t"] += 0.1

        for _ in range(30):                     # in the garage
            tick(-1, None, False, 0.0)
        prog, fuel = 0.0, 60.0
        while prog < 5.2:                       # 5.2 laps of 100 s at 3.4 L a lap
            prog += 0.001
            fuel -= 0.0034
            tick(3, prog, False, fuel)
        at_stop = fuel
        for _ in range(20):                     # down the pit lane
            prog += 0.0002
            tick(2, prog, True, fuel)
        for _ in range(200):                    # 20 s in the stall at 2.5 L/s
            fuel += 0.25
            tick(1, prog, True, fuel)
        for _ in range(20):
            prog += 0.0002
            tick(2, prog, True, fuel)
        tick(3, prog + 0.001, False, fuel)
        stop = next(e for e in log.events if e["type"] == "stop" and e["car"] == 0)
        self.assertAlmostEqual(stop["fuel_before_est"], at_stop, delta=0.5)
        self.assertIsNone(stop["fpl_adjust"])
        self.assertFalse([e for e in log.events if e["type"] == "fpl_adjust"])
        self.assertAlmostEqual(stop["fill_rate"], 2.5, delta=0.01)       # learned from the gauge


class FuelDataDuringTheRace(unittest.TestCase):
    def run_race(self, add_at, start_late=False):
        """The Mercedes gets its fuel data (from the dashboard) at session time add_at."""
        cfg = Config(F.CONFIG)
        w, events = FieldWatcher("sim", "a1", cfg), []

        def send(msgs):
            events.extend(m["ev"] for m in msgs if m["type"] == "fev")

        def step(ir):
            if not ir.pre_left and ir.t >= add_at and "added" not in state:
                state["added"] = True
                w.set_config({**F.CONFIG, "cars": {**F.CONFIG["cars"], MERCEDES: {"fuel_per_lap": 2.40, "tank_l": 80}}}, "v2")
        state = {}
        if start_late:
            orig_tick = w.tick
            w.tick = lambda ir, now, drv: orig_tick(ir, now, drv) if ir.t >= 600 and not ir.pre_left else []
        F.run([(w, True, send)], on_step=step)
        return events

    def test_added_after_the_start_counts_from_the_start(self):
        events = self.run_race(add_at=1500)
        change = next(e for e in events if e["type"] == "config_change" and e["car"] == 11)
        self.assertTrue(change["new"])
        self.assertIsNotNone(change["assumed_start_fuel"])
        preds = [e for e in events if e["type"] == "pred" and e["car"] == 11]
        before = [p for p in preds if p["t"] < change["t"]]
        after = [p for p in preds if p["t"] > change["t"]]
        self.assertTrue(before and all(p["status"] == "no_fuel_data" for p in before))
        self.assertTrue(after and after[0]["status"] == "stop")
        first = next(e for e in events if e["type"] == "stop" and e["car"] == 11)
        self.assertLessEqual(abs(first["eval"]["5_laps"]["err"]), 1.0)

    def test_tracker_that_joined_late_waits_for_a_stop(self):
        events = self.run_race(add_at=1500, start_late=True)
        green = next(e for e in events if e["type"] == "green")
        self.assertTrue(green["joined_late"])
        change = next(e for e in events if e["type"] == "config_change" and e["car"] == 11)
        self.assertIsNone(change["assumed_start_fuel"])
        stop = next(e for e in events if e["type"] == "stop" and e["car"] == 11)
        after = [e for e in events if e["type"] == "pred" and e["car"] == 11 and change["t"] < e["t"] < stop["t"]]
        self.assertTrue(after and all(p["status"] == "fuel_unknown" for p in after))


class TeamRaceWithField(unittest.TestCase):
    """Two teammates' agents, each with its own tracker; they swap the car at every stop."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        with contextlib.redirect_stdout(io.StringIO()):
            cls.race, cls.hub, _ = S.run(fast=True, data_dir=os.path.join(cls.tmp.name, "hub"), field=True)
        cls.sess = cls.hub.field.get()

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        cls.tmp.cleanup()

    def test_two_sources_that_agree(self):
        srcs = list(self.sess.sources.values())
        self.assertEqual(sorted(s.name for s in srcs), ["Bas", "Jim"])
        stops = [[(e["car"], e["lap"]) for e in s.events if e["type"] == "stop"] for s in srcs]
        self.assertEqual(stops[0], stops[1])
        self.assertEqual(len(stops[0]), 14)                      # 3 each, the Mercedes 2: all found

    def test_crew_pc_sends_no_fuel_reading(self):
        for s in self.sess.sources.values():
            true = [e["fuel_true"] for e in s.events if e["type"] == "pred" and "fuel_true" in e]
            with self.subTest(source=s.name):
                self.assertTrue(true)                            # it drove some stints
                self.assertTrue(all(v > 0 for v in true))        # and sent nothing while the other drove

    def test_own_car_check_covers_every_driver(self):
        etag, make = self.hub.field_report()
        fc = make()["fuel_check"]
        self.assertGreater(fc["from_team_laps"], 30)
        self.assertGreater(fc["n"], 100)
        self.assertLess(abs(fc["mean"]), 2.0)

    def test_accuracy(self):
        summ = self.sess.summary(time.time())
        self.assertGreater(summ["n"], 200)
        self.assertLess(summ["mae"], 1.0)
        self.assertGreater(summ["within_1"], 0.85)

    def test_rivals_on_the_team_view(self):
        rivals = self.hub.state()["cars"][0]["rivals"]
        self.assertEqual([r["class_pos"] for r in rivals], [1, 2, 3, 4, 5])
        self.assertEqual([r["player"] for r in rivals].index(True), 2)


class PrimarySource(unittest.TestCase):
    def test_sticky_until_quiet_then_the_one_that_saw_the_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            fs = FieldSession(1, 2, tmp)
            fs.ingest(fev("late", 1, {"type": "green", "joined_late": True}), 0)
            fs.ingest(table("late"), 0)
            self.assertEqual(fs.primary(1).agent_id, "late")
            fs.ingest(fev("start", 1, {"type": "green", "joined_late": False}), 2)
            for t in range(2, 9):
                fs.ingest(table("start"), t)
                fs.ingest(table("late"), t)
            self.assertEqual(fs.primary(9).agent_id, "late")     # sticky while it sends
            for t in range(9, 25):
                fs.ingest(table("start"), t)
            self.assertEqual(fs.primary(20).agent_id, "start")   # late went quiet
            fs.ingest(table("late"), 25)
            self.assertEqual(fs.primary(25).agent_id, "start")   # and doesn't take over again
            self.assertEqual(fs.primary(1000).agent_id, "start")  # nobody live: the one that saw the start
            fs.close()

    def test_resent_events_are_stored_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            batch = [fev("a", i, {"type": "pred", "i": i}) for i in range(1, 6)]
            hub.push(batch)
            hub.push(batch[2:] + [fev("a", 6, {"type": "pred", "i": 6})])
            self.assertEqual([e["i"] for e in hub.field.get("1_2").events()], [1, 2, 3, 4, 5, 6])
            hub.close()
            with open(os.path.join(tmp, "field", "1_2_a.jsonl")) as f:
                self.assertEqual(len(f.readlines()), 6)

    def test_backlog_caps_keep_order(self):
        msgs = [{"type": "lap", "i": i} for i in range(600)] + [{"type": "fev", "i": i} for i in range(10)]
        msgs.insert(300, {"type": "fev", "i": -1})
        out = cap_backlog(msgs)
        self.assertEqual(sum(m["type"] == "lap" for m in out), 500)
        self.assertEqual(sum(m["type"] == "fev" for m in out), 11)
        self.assertEqual(out[0]["i"], 100)
        self.assertEqual([m["i"] for m in out if m["type"] == "fev"], [-1] + list(range(10)))


class FuelData(unittest.TestCase):
    def test_validation_names_the_field(self):
        bad = [({"cars": {}}, "unknown key 'cars'"),
               ({"defaults": {"reserve": 1}}, "defaults.reserve"),
               ({"defaults": {"reserve_laps": 9}}, "defaults.reserve_laps: 9 is outside"),
               ({"defaults": {"final_stop_guess": "early"}}, "defaults.final_stop_guess"),
               ({"defaults": {"practice": "yes"}}, "defaults.practice"),
               ({"models": {"BMW M4 GT3": {"tank": 100}}}, "models.BMW M4 GT3.tank"),
               ({"models": {"BMW M4 GT3": {"tank_l": "100"}}}, "must be a number"),
               ({"tracks": {"Spa": {"BMW M4 GT3": 0}}}, "tracks.Spa.BMW M4 GT3")]
        for doc, msg in bad:
            with self.subTest(doc=doc):
                with self.assertRaises(ValueError) as cm:
                    validate(doc)
                self.assertIn(msg, str(cm.exception))
        ok = validate({"defaults": {"reserve_laps": 0.3, "fill_rate_lps": None, "start_fuel": "full"},
                       "models": {"BMW M4 GT3": {"tank_l": 100, "usable_l": ""}}, "tracks": {"Spa": {"BMW M4 GT3": None}}})
        self.assertEqual(ok, {"defaults": {"reserve_laps": 0.3, "start_fuel": "full"},
                              "models": {"BMW M4 GT3": {"tank_l": 100.0}}, "tracks": {}})

    def test_resolve_per_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            fc = FuelConfig(tmp)
            v0 = fc.set({"defaults": {"reserve_laps": 0.3},
                         "models": {"BMW M4 GT3": {"tank_l": 100, "usable_l": 95}, "Porsche 911 GT3 R (992)": {"tank_l": 100}},
                         "tracks": {"Spa - GP": {"bmw m4 gt3": 3.25}, "Misano - GP": {"Porsche 911 GT3 R (992)": 2.7}}})
            version, cfg = fc.resolve("Spa - GP")
            self.assertEqual(cfg, {"defaults": {"reserve_laps": 0.3},
                                   "cars": {"bmw m4 gt3": {"fuel_per_lap": 3.25, "tank_l": 100.0, "usable_l": 95.0}}})
            self.assertEqual(Config(cfg).lookup("BMW M4 GT3")[0]["usable_l"], 95.0)
            self.assertEqual(fc.resolve("Nowhere")[1]["cars"], {})
            doc = json.loads(json.dumps(fc.doc))
            doc["tracks"]["Misano - GP"]["Porsche 911 GT3 R (992)"] = 2.8
            fc.set(doc, base=v0)
            self.assertEqual(fc.resolve("Spa - GP")[0], version)              # Spa didn't change
            self.assertNotEqual(fc.resolve("Misano - GP")[0], version)
            with self.assertRaises(LookupError):
                fc.set(doc, base=v0)                                          # someone saved in between
            self.assertEqual(FuelConfig(tmp).doc, fc.doc)                     # saved to disk

    def test_catalog_from_iracings_pages(self):
        import make_catalog as M
        td = '<td style="font-weight:{w};">{t}</td>'
        row = lambda name, path, bold=False: "<tr>" + td.format(w="bold" if bold else "normal", t=name) + td.format(w="normal", t=path) + "<td></td></tr>"
        cars = M.parse_cars("<table>" + row("Official Car Name", "Filepath") + row("Ferrari 296 GT3", "\\ferrari296gt3")
                            + row("Global Mazda MX-5 Cup", "\\mx5\\mx52016") + row("NASCAR Cup Series Ford Mustang", "\\stockcars\\fordmustang2019")
                            + row("[Legacy] Porsche 911 GT3 R", "\\porsche911rgt3") + row("Ferrari 296 GT3", "\\ferrari296gt3") + "</table>")
        self.assertEqual([(c["name"], c["path"], c["group"]) for c in cars],
                         [("Ferrari 296 GT3", "ferrari296gt3", "GT3"), ("Global Mazda MX-5 Cup", "mx5 mx52016", "Cup and one-make"),
                          ("NASCAR Cup Series Ford Mustang", "stockcars fordmustang2019", "Oval"),
                          ("[Legacy] Porsche 911 GT3 R", "porsche911rgt3", "Legacy")])
        tracks = M.parse_tracks("<table>" + row("Circuit de Spa-Francorchamps", "\\spa", True)
                                + row("Circuit de Spa-Francorchamps - Grand Prix Pits", "\\spa\\2024\\up")
                                + row("Mount Panorama Circuit", "\\bathurst", True)           # one layout: the heading
                                + row("Nürburgring", "\\nurburgring", True)                   # a parent folder
                                + row("Nürburgring Combined", "\\nurburgring\\combined", True)
                                + row("Nürburgring Combined - Gesamtstrecke 24h", "nurburgring\\combined") + "</table>")
        self.assertEqual([(t["venue"], t["layout"], t["path"]) for t in tracks],
                         [("Circuit de Spa-Francorchamps", "Grand Prix Pits", "spa 2024 up"),
                          ("Nürburgring Combined", "Gesamtstrecke 24h", "nurburgring combined"),
                          ("Mount Panorama Circuit", "", "bathurst")])

    def test_catalog_keys_match_what_the_sim_reports(self):
        cat = Catalog(CATALOG)
        # iRacing's list writes "Huracán", the sim "Huracan": both are the car with path lamborghinievogt3
        for name in ("Lamborghini Huracan GT3 EVO", "lamborghini huracán gt3 evo", "lamborghinievogt3", "LAMBORGHINIEVOGT3"):
            self.assertEqual(cat.car_key(name), "lamborghinievogt3", name)
        self.assertEqual(cat.car_key("Mercedes-AMG GT3"), "mercedesamggt3")             # the [Legacy] one, by its name
        self.assertEqual(cat.car_key("Some New Car"), "Some New Car")                   # not in the list: as given
        self.assertEqual(cat.track_key("Red Bull Ring - Grand Prix"), "spielberg gp")   # a real .ibt's TrackName
        self.assertEqual(cat.track_key("Virginia International Raceway - Full Course"), "virginia 2022 full")
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "fuel_config.json"), "w", encoding="utf-8") as f:   # a file from before
                json.dump({"defaults": {}, "models": {"Lamborghini Huracán GT3 EVO": {"tank_l": 120}},
                           "tracks": {"Red Bull Ring - Grand Prix": {"Lamborghini Huracán GT3 EVO": 3.0},
                                      "lemans full": {"Ferrari 296 GT3": 3.4}}}, f)
            fc = FuelConfig(tmp, cat)
            self.assertEqual(fc.doc["models"], {"lamborghinievogt3": {"tank_l": 120.0}})
            self.assertEqual(fc.doc["tracks"], {"spielberg gp": {"lamborghinievogt3": 3.0},
                                                "lemans full": {"ferrari296gt3": 3.4}})
            # an agent sends the session's track: by name (older agents) or with its path
            for track, path in (("Red Bull Ring - Grand Prix", None), ("Red Bull Ring - Grand Prix", "spielberg gp"),
                                ("red bull ring - grand prix", None)):
                cfg = Config(fc.resolve(track, path)[1])
                block, key = cfg.lookup("Lamborghini Huracan GT3 EVO", "lamborghinievogt3", "Lamborghini GT3")  # the sim's
                self.assertEqual((block, key), ({"fuel_per_lap": 3.0, "tank_l": 120.0}, "lamborghinievogt3"))
            # iRacing's list has "24 Heures du Man": the sim's name doesn't match it, the path does
            self.assertEqual(fc.resolve("Circuit des 24 Heures du Mans - 24 Heures du Mans")[1]["cars"], {})
            cars = fc.resolve("Circuit des 24 Heures du Mans - 24 Heures du Mans", "lemans full")[1]["cars"]
            self.assertEqual(set(cars), {"ferrari296gt3", "Ferrari 296 GT3"})              # path, and iRacing's name
            self.assertEqual(Config({"cars": cars}).lookup("Ferrari 296 GT3", "ferrari296gt3")[0]["fuel_per_lap"], 3.4)

    def test_the_sims_car_names_win_over_iracings_list(self):
        # seen at Monza (2026-12-16): iRacing's list (May 2026) says "BMW M4 GT3", the sim since its EVO
        # update "BMW M4 GT3 EVO" (same path); the Lamborghini Temerario GT3 is newer than the list
        bmw_old = {"car_name": "BMW M4 GT3", "car_path": "bmwm4gt3", "class": "GT3 Class"}
        bmw = {"car_name": "BMW M4 GT3 EVO", "car_path": "bmwm4gt3", "class": "GT3 Class"}
        lambo = {"car_name": "Lamborghini Temerario GT3", "car_path": "lamborghinitemerariogt3", "class": "GT3 Class"}
        self.assertEqual(Catalog(CATALOG).car_name("bmwm4gt3"), "BMW M4 GT3")
        self.assertIsNone(Catalog(CATALOG).car_name("lamborghinitemerariogt3"))
        with tempfile.TemporaryDirectory() as tmp:
            with contextlib.redirect_stdout(io.StringIO()):
                hub = Hub("k", tmp)
            try:
                hub.set_fuel({"defaults": {}, "models": {}, "tracks": {"monza full": {"BMW M4 GT3 EVO": 3.3}}})
                self.assertEqual(hub.fuel.doc["tracks"], {"monza full": {"BMW M4 GT3 EVO": 3.3}})  # no agent said it yet

                def lineup(aid, at, cars):
                    hub.field.ingest_cars({"type": "cars", "agent_id": aid, "sub": 1, "session_num": 0, "cars": cars,
                                           "track": "Autodromo Nazionale Monza", "track_path": "monza full",
                                           "session_type": "Practice"}, at)
                lineup("a1", time.time() - 60, [bmw_old])                 # a PC still in a session from before
                lineup("a2", time.time(), [bmw, lambo])
                d = hub.fuel_doc()
                models = {m["path"]: m for m in d["known"]["models"]}
                self.assertEqual(set(models), {"bmwm4gt3", "lamborghinitemerariogt3"})   # one entry per car
                self.assertEqual((models["bmwm4gt3"]["name"], models["bmwm4gt3"]["aka"]), ("BMW M4 GT3 EVO", ["BMW M4 GT3"]))
                self.assertEqual(models["lamborghinitemerariogt3"]["key"], "lamborghinitemerariogt3")
                self.assertEqual(d["doc"]["tracks"], {"monza full": {"bmwm4gt3": 3.3}})  # moved to the car's path
                with open(os.path.join(tmp, "fuel_config.json"), encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["tracks"], {"monza full": {"bmwm4gt3": 3.3}})
                doc = json.loads(json.dumps(d["doc"]))
                doc["tracks"]["monza full"]["Lamborghini Temerario GT3"] = 3.5        # e.g. --import-fuel
                hub.set_fuel(doc, d["version"])
                self.assertEqual(hub.fuel.doc["tracks"], {"monza full": {"bmwm4gt3": 3.3, "lamborghinitemerariogt3": 3.5}})
            finally:
                hub.close()


class OverHttp(unittest.TestCase):
    def test_agents_hubclient_and_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            hub.set_fuel(S.DEMO_FUEL)
            srv, base = start_server(hub)
            try:
                race = S.TeamRace(field=True)
                agents = [(TeamAgent(name), S.View(race, uid)) for uid, name in S.DRIVERS]
                watchers = [FieldWatcher(a.name, a.agent_id) for a, _ in agents]
                with contextlib.redirect_stdout(io.StringIO()):
                    clients = [HubClient(base, "k") for _ in agents]
                    while race.team.progress < 40.0:
                        race.step(0.1)
                        for (agent, view), w, client in zip(agents, watchers, clients):
                            client.track, client.track_path = w.track, w.track_path
                            fc = client.fuel_config
                            if fc and fc[0] != w.cfg_version:
                                w.set_config(fc[1], fc[0])
                            client.send(agent.tick(view, race.t) + w.tick(view, race.t, agent.driving))
                    for client in clients:
                        client.drain(15)
                    time.sleep(0.5)
                for client in clients:
                    client.close()
                sess = hub.field.get()
                version = hub.fuel_for(S.TRACK)[0]
                for w in watchers:
                    with self.subTest(agent=w.name):
                        self.assertEqual(w.cfg_version, version)
                        self.assertEqual(len(sess.sources[w.agent_id].events), len(w.tracker.log.events))
                        self.assertEqual(sess.sources[w.agent_id].cfg_version, version)

                # the dashboard's endpoints
                self.assertEqual(call(base + "/api/field")[0], 401)
                code, _, body = call(base + "/api/field", "k")
                view = json.loads(body)["view"]
                self.assertEqual((code, len(view["field"]["rows"])), (200, 5))
                code, h, body = call(base + "/api/field/report?key=k")
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body)["counts"]["cars"], 5)
                self.assertEqual(call(base + "/api/field/report", "k", headers={"If-None-Match": h["ETag"]})[0], 304)
                code, h, body = call(base + "/api/field/events", "k")
                self.assertEqual(len(body.decode().splitlines()), len(sess.events()))
                self.assertIn("attachment", h["Content-Disposition"])
                self.assertEqual(call(base + "/api/field/report?session=9_9", "k")[0], 404)

                # the fuel data: the editor, and the agents' version
                code, _, body = call(base + "/api/fuel-config", "k")
                doc = json.loads(body)
                self.assertEqual(doc["session"]["track"], S.TRACK)
                self.assertEqual([m["name"] for m in doc["session"]["models"]],
                                 ["BMW M4 GT3", "Ferrari 296 GT3", "Mercedes-AMG GT3 2020", "Porsche 911 GT3 R (992)"])
                self.assertEqual([m["key"] for m in doc["session"]["models"]],
                                 ["bmwm4gt3", "ferrari296gt3", "mercedesamgevogt3", "porsche992rgt3"])
                self.assertEqual((doc["session"]["track_path"], doc["session"]["track_key"]), (S.TRACK_PATH, S.TRACK_PATH))
                self.assertEqual(sorted(doc["doc"]["tracks"]), [S.TRACK_PATH])           # stored by path
                self.assertEqual(sorted(doc["doc"]["tracks"][S.TRACK_PATH]), ["bmwm4gt3", "ferrari296gt3", "porsche992rgt3"])
                self.assertEqual({a["cfg_version"] for a in doc["session"]["agents"]}, {doc["resolved_version"]})
                code, h, _ = call(base + "/api/fuel-config?track=" + urllib.request.quote(S.TRACK), "k")
                self.assertEqual(call(base + "/api/fuel-config?track=" + urllib.request.quote(S.TRACK), "k",
                                      headers={"If-None-Match": h["ETag"]})[0], 304)
                bad = {"doc": {"tracks": {S.TRACK: {"BMW M4 GT3": -1}}}, "base": doc["version"]}
                code, _, body = call(base + "/api/fuel-config", "k", bad, "PUT")
                self.assertEqual(code, 400)
                self.assertIn("BMW M4 GT3", json.loads(body)["error"])
                self.assertEqual(call(base + "/api/fuel-config", None, bad, "PUT")[0], 401)
                new = json.loads(json.dumps(doc["doc"]))
                new["tracks"][S.TRACK_PATH]["Mercedes-AMG GT3 2020"] = 2.78                   # a name: stored by path
                code, _, body = call(base + "/api/fuel-config", "k", {"doc": new, "base": doc["version"]}, "PUT")
                self.assertEqual(code, 200)
                self.assertEqual(call(base + "/api/fuel-config", "k", {"doc": new, "base": doc["version"]}, "PUT")[0], 409)

                # a pitpredict config file
                yml = os.path.join(tmp, "spa.yaml")
                with open(yml, "w") as f:
                    f.write('defaults:\n  reserve_laps: 0.25\n  fill_rate_lps: null\ncars:\n'
                            '  "BMW M4 GT3":\n    fuel_per_lap: 3.25\n    tank_l: 100\n')
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertIsNone(import_fuel(base, "k", yml, "Spa - GP"))
                self.assertEqual(hub.fuel.doc["tracks"]["Spa - GP"], {"bmwm4gt3": 3.25})   # not iRacing's name: kept
                self.assertEqual(hub.fuel.doc["defaults"]["reserve_laps"], 0.25)
                self.assertEqual(hub.fuel.doc["tracks"][S.TRACK_PATH]["mercedesamgevogt3"], 2.78)   # kept
                # the catalog, for the picklists
                code, h, body = call(base + "/api/catalog", "k")
                cat = json.loads(body)
                self.assertEqual(code, 200)
                self.assertIn({"name": "Ferrari 296 GT3", "path": "ferrari296gt3", "group": "GT3", "legacy": False}, cat["cars"])
                self.assertEqual(call(base + "/api/catalog", "k", headers={"If-None-Match": h["ETag"]})[0], 304)
                self.assertEqual(call(base + "/api/catalog")[0], 401)
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()


if __name__ == "__main__":
    unittest.main()
