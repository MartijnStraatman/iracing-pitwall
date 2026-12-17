"""Hub and agent behaviour around the edges: team key, restarts, a driver's PC dropping out,
pit events outside racing, and the real HTTP path."""
import contextlib
import io
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent                                  # noqa: E402
import hub as hubmod                          # noqa: E402
import simulate_team as S                     # noqa: E402
from agent import HubClient, TeamAgent        # noqa: E402
from board import ART_BASE                    # noqa: E402
from hub import Hub, serve                    # noqa: E402
from teamcore import TeamCar                  # noqa: E402


def drive(race, hub, until_lap, skip=None):
    """Step the simulated race until the team car reaches until_lap; skip(name, lap) -> True mutes a PC."""
    agents = [(TeamAgent(name), S.View(race, uid), name) for uid, name in S.DRIVERS]
    while race.team.progress < until_lap and not race.finished:
        race.step(0.1)
        for agent, view, name in agents:
            if skip and skip(name, race.team.progress):
                continue
            hub.push(agent.tick(view, race.t))


def start_server(hub):
    srv = serve(hub, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def status(url, key=None, data=None):
    req = urllib.request.Request(url, data=data, headers={"X-Team-Key": key} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


class ConfigMapFiles(unittest.TestCase):
    """The hub's files go into a ConfigMap (kustomization.yaml): YAML refuses some characters, and
    the build then fails in the cluster only (U+FFFF in dashboard.html did, 2026-12-16)."""

    # YAML 1.2 printable: tab, LF, CR, x20-x7E, x85, xA0-xD7FF, xE000-xFFFD, x10000-x10FFFF
    NOT_YAML = re.compile("[^\t\n\r\x20-\x7e\x85%s-%s%s-%s%s-%s]" % tuple(
        chr(c) for c in (0xA0, 0xD7FF, 0xE000, 0xFFFD, 0x10000, 0x10FFFF)))

    def test_files_are_valid_yaml_text(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "kustomization.yaml"), encoding="utf-8") as f:
            text = f.read()
        files = re.findall(r"^ +- (\S+\.(?:py|html|json))\b", text.split("configMapGenerator:", 1)[1], re.M)
        self.assertIn("hub.py", files)
        self.assertIn("dashboard.html", files)
        self.assertIn("iracing_catalog.json", files)
        for name in hubmod.AGENT_FILES:              # hashed by the hub: which agents are out of date
            self.assertIn(name, files)
        for name in files:                           # every module of ours the hub imports is there too
            if name.endswith(".py") and name not in hubmod.AGENT_FILES:
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    for mod in re.findall(r"^(?:from|import) (\w+)", f.read(), re.M):
                        if os.path.exists(os.path.join(root, mod + ".py")):
                            self.assertIn(mod + ".py", files, f"{name} imports {mod}")
        for name in files:
            with open(os.path.join(root, name), encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    bad = self.NOT_YAML.search(line)
                    self.assertIsNone(bad, f"{name}:{n}: {bad and repr(bad.group())} is not allowed in YAML")


class IracingMap(unittest.TestCase):
    def test_the_race_says_where_iracings_map_can_be(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            drive(S.TeamRace(), hub, until_lap=2)
            art = hub.race()["art"]
            self.assertEqual(art["id"], S.TRACK_ID)
            self.assertEqual(art["folders"][0], f"{ART_BASE}tracks_misano/{S.TRACK_ID}-misano-gp/")
            hub.cars[hub.race()["session"]].meta.pop("track_id")            # an agent from before
            self.assertIsNone(hub.race()["art"])
            hub.close()

    def test_the_demo_on_vir_draws_vir(self):
        S.use_track("vir")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                hub = Hub("k", tmp)
                drive(S.TeamRace(), hub, until_lap=3)
                # the folder checked on iRacing's CDN
                self.assertEqual(hub.race()["art"]["folders"][0], ART_BASE + "tracks_virginia/465-virginia-2022-full/")
                tm = hub.track_map("virginia 2022 full")
                self.assertTrue(tm["north"])
                # the outline the agent drew from the simulated laps is the .ibt's, north up: point i at
                # lap progress i/500 on both, once their centres are put together: 1.1 m RMS, 2.1 m at most
                # (the .ibt's own outline was 1.3 m RMS off its GPS)
                pts, ref = tm["points"], [S.track_point(i / len(tm["points"]))[:2] for i in range(len(tm["points"]))]
                cx = [sum(p[k] for p in ref) / len(ref) - sum(p[k] for p in pts) / len(pts) for k in (0, 1)]
                err = [math.hypot(p[0] + cx[0] - r[0], p[1] + cx[1] - r[1]) for p, r in zip(pts, ref)]
                self.assertLess(math.sqrt(sum(e * e for e in err) / len(err)), 1.5)
                self.assertLess(max(err), 3.0)
                hub.close()
        finally:
            S.use_track("misano")
        self.assertEqual((S.TRACK_PATH, S.TRACK_M), ("misano gp", 4226.0))


class TeamKey(unittest.TestCase):
    def test_key_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("right", tmp)
            srv, base = start_server(hub)
            try:
                body = json.dumps({"messages": []}).encode()
                self.assertEqual(status(base + "/api/health"), 200)
                self.assertEqual(status(base + "/"), 200)
                self.assertEqual(status(base + "/api/state"), 401)
                self.assertEqual(status(base + "/api/state", "wrong"), 401)
                self.assertEqual(status(base + "/api/state", "right"), 200)
                self.assertEqual(status(base + "/api/state?key=right"), 200)
                self.assertEqual(status(base + "/api/push", "wrong", body), 401)
                self.assertEqual(status(base + "/api/push", "right", body), 200)
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()


class Restart(unittest.TestCase):
    def test_restarted_hub_reloads_laps_and_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            race = S.TeamRace()
            hub = Hub("k", tmp)
            with contextlib.redirect_stdout(io.StringIO()):
                drive(race, hub, 40.0)
                again = Hub("k", tmp)
            before, after = hub.state()["cars"][0], again.state()["cars"][0]
            hub.close()
            again.close()
            self.assertEqual(len(after["laps"]), len(before["laps"]))
            self.assertEqual([s["fuel_added"] for s in after["stops"]], [s["fuel_added"] for s in before["stops"]])
            self.assertEqual(len(after["stops"]), 1)

    def test_race_clock_survives_a_restart(self):
        # A hub restarted mid-race (pod moved) with every agent down: the race clock it saved says
        # the race is still on, so the session stays frozen instead of ending after 15 minutes.
        with tempfile.TemporaryDirectory() as tmp:
            race = S.TeamRace()
            hub = Hub("k", tmp)
            with contextlib.redirect_stdout(io.StringIO()):
                drive(race, hub, 40.0)
                hub.close()
                again = Hub("k", tmp)
            car = next(iter(again.cars.values()))
            again.close()
            self.assertEqual(car.race["state"], 4)
            self.assertGreater(car.race["finish_in_s"], 3600)
            self.assertEqual(car.freshness(time.time() + 20 * 60)["state"], "frozen")
            self.assertEqual(car.freshness(time.time() + car.race["finish_in_s"] + 11 * 60)["state"], "ended")


def snap(t, race=None, priv=None, session_type="Race", role="driver"):
    return {"type": "snap", "t": t, "agent_id": "a1", "from": "Jim", "role": role, "sub": 1, "session_num": 0,
            "car": 10, "meta": {"session_type": session_type, "current_driver": "Jim"},
            "race": {"state": 4, "our_prog": t / 100, **(race or {})}, "priv": priv}


class Freshness(unittest.TestCase):
    """live / frozen / ended, which the dashboard draws as live, greyed out, or a review."""

    def state(self, car, at):
        f = car.freshness(at)
        return f["state"], f["ended_by"]

    def test_race_frozen_until_the_clock_runs_out(self):
        car = TeamCar("1_0_10")
        car.ingest(snap(500.0, {"finish_in_s": 3600.0}), 1000.0)
        self.assertEqual(self.state(car, 1009.0), ("live", None))
        self.assertEqual(self.state(car, 1011.0), ("frozen", None))
        self.assertEqual(self.state(car, 1000.0 + 3600 + 599), ("frozen", None))   # agents may be back
        self.assertEqual(self.state(car, 1000.0 + 3600 + 601), ("ended", "clock"))
        self.assertEqual(car.freshness(1011.0)["since"], 1000.0)

    def test_chequered_flag(self):
        car = TeamCar("1_0_10")
        car.ingest(snap(500.0, {"state": 5, "finish_in_s": 0.0}), 1000.0)
        self.assertEqual(self.state(car, 1005.0), ("live", None))     # our last lap after the leader's flag
        self.assertEqual(self.state(car, 1011.0), ("ended", "flag"))  # quiet after the flag: drivers left
        car.ingest(snap(510.0, {"state": 6}), 1020.0)
        self.assertEqual(self.state(car, 1021.0), ("ended", "flag"))  # cool-down, agents still sending

    def test_practice_without_a_clock_ends_after_15_minutes(self):
        car = TeamCar("1_0_10")
        car.ingest(snap(500.0, session_type="Offline Testing"), 1000.0)
        self.assertEqual(self.state(car, 1000.0 + 899), ("frozen", None))
        self.assertEqual(self.state(car, 1000.0 + 901), ("ended", "quiet"))

    def test_fuel_reading_goes_stale_first(self):
        car = TeamCar("1_0_10")
        car.ingest(snap(500.0, priv={"fuel": 50.0}), 1000.0)
        car.ingest(snap(507.0, role="crew"), 1007.0)                  # only a crew PC still sending
        f = car.freshness(1007.5)
        self.assertEqual((f["state"], f["fuel_fresh"]), ("live", False))
        self.assertTrue(car.freshness(1005.0)["fuel_fresh"])


class SessionList(unittest.TestCase):
    """What the dashboard gets: no session that ended without a lap, nothing older than 12 h."""

    def test_old_and_empty_sessions_are_left_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            now = time.time()
            test_drive = dict(snap(10.0, session_type="Offline Testing"), sub=7)
            pit_in = {**test_drive, "type": "pit", "phase": "in", "t": 99.6, "progress": 0.9, "driver": "Jim"}
            hub.push([test_drive, pit_in])                            # drove into the pits, never a lap
            race = snap(10.0, {"finish_in_s": 3000.0})
            hub.push([race, {**race, "type": "lap", "lap": 1, "driver": "Jim", "lap_time": 96.0, "t": 106.0}])
            keys = lambda at: [c["key"] for c in hub.state(at)["cars"]]
            self.assertEqual(keys(now + 60), ["1_0_10", "7_0_10"])       # both frozen, newest first
            self.assertEqual(keys(now + 16 * 60), ["1_0_10"])            # the test drive ended, lapless
            self.assertEqual([c["fresh"]["state"] for c in hub.state(now + 61 * 60)["cars"]], ["ended"])  # clock + 10 min
            self.assertEqual(keys(now + 13 * 3600), [])                  # no fallback to an old session
            hub.close()

    def test_every_session_is_in_the_sessions_tab(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            now = time.time()
            test_drive = dict(snap(10.0, session_type="Offline Testing"), sub=7)
            hub.push([test_drive])                                    # never a lap
            race = snap(10.0, {"finish_in_s": 3000.0})
            pit = {**race, "type": "pit", "phase": "in", "t": 99.6, "progress": 0.9, "driver": "Jim"}
            hub.push([race, {**race, "type": "lap", "lap": 1, "driver": "Jim", "lap_time": 96.0, "t": 106.0},
                      {**race, "type": "lap", "lap": 2, "driver": "Bas", "lap_time": 95.5, "t": 201.5}, pit])
            later = now + 13 * 3600                                    # gone from the Team car tab
            self.assertEqual(hub.state(later)["cars"], [])
            listed = hub.sessions(later)["sessions"]
            self.assertEqual([s["key"] for s in listed], ["1_0_10"])  # not the lapless test drive
            s = listed[0]
            self.assertEqual((s["session_type"], s["laps"], s["stops"], s["drivers"], s["best"], s["recent"], s["state"]),
                             ("Race", 2, 1, ["Jim", "Bas"], 95.5, False, "ended"))
            self.assertIsNone(s["field"])                              # the agents predicted no opponents
            self.assertTrue(hub.sessions(now + 60)["sessions"][0]["recent"])
            # opened from there: the Team car tab gets it as one more session
            self.assertEqual([c["key"] for c in hub.state(later, session="1_0_10")["cars"]], ["1_0_10"])
            self.assertEqual(hub.state(later, session="9_9_9")["cars"], [])
            self.assertEqual([c["key"] for c in hub.state(now + 60, session="1_0_10")["cars"]], ["1_0_10", "7_0_10"])
            srv, base = start_server(hub)
            try:
                self.assertEqual(status(base + "/api/sessions"), 401)
                req = urllib.request.Request(base + "/api/state?session=1_0_10", headers={"X-Team-Key": "k"})
                with urllib.request.urlopen(req, timeout=3) as r:
                    self.assertIn("1_0_10", [c["key"] for c in json.loads(r.read())["cars"]])
                req = urllib.request.Request(base + "/api/sessions", headers={"X-Team-Key": "k"})
                with urllib.request.urlopen(req, timeout=3) as r:
                    self.assertEqual([s["key"] for s in json.loads(r.read())["sessions"]], ["1_0_10", "7_0_10"])
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()


class DriverPcDropsOut(unittest.TestCase):
    def test_plan_continues_on_an_estimate(self):
        with tempfile.TemporaryDirectory() as tmp:
            race = S.TeamRace()
            hub = Hub("k", tmp)
            # Bas drives laps 36-72; his PC stops sending at lap 40
            drive(race, hub, 45.0, skip=lambda name, lap: name == "Bas" and lap >= 40)
            car = next(iter(hub.cars.values()))
            pl = car.view(time.time() + 8)["plan"]          # 8 s later: the private data is stale
            hub.close()
            self.assertTrue(pl.get("estimated"))
            self.assertAlmostEqual(pl["est_laps"], 5.0, delta=0.5)
            self.assertAlmostEqual(pl["fuel"], race.team.fuel, delta=0.5)
            self.assertIn(pl["box_lap"], (71, 72))          # the full race's second stop is on lap 72


class PitEventsOnlyWhileRacing(unittest.TestCase):
    def test_no_stops_before_green_or_after_the_flag(self):
        base = {"DriverInfo": {"DriverCarIdx": 0, "DriverUserID": 1,
                               "Drivers": [{"CarIdx": 0, "UserID": 1, "UserName": "Jim"}]},
                "WeekendInfo": {"SubSessionID": 5},
                "SessionInfo": {"Sessions": [{"SessionNum": 0, "SessionType": "Race"}]},
                "SessionNum": 0, "CarIdxLapCompleted": [0], "CarIdxLapDistPct": [0.5],
                "FuelLevel": 50.0, "IsOnTrack": True}
        agent, events = TeamAgent("Jim"), []
        steps = [(1, True), (1, True), (3, False), (3, False), (4, False), (4, True), (4, False), (5, True)]
        for i, (state, on_pit) in enumerate(steps):
            ir = dict(base, SessionTime=float(i), SessionState=state, CarIdxOnPitRoad=[on_pit])
            events += [(m["phase"], state) for m in agent.tick(ir, float(i)) if m["type"] == "pit"]
        self.assertEqual(events, [("in", 4), ("out", 4)])


class AgentVersion(unittest.TestCase):
    """Agents send a hash of their code; the hub knows the one it was deployed with, so the
    dashboard and the agent itself can say that a PC missed a `git pull`."""

    def test_hub_and_agent_hash_the_same_code(self):
        self.assertEqual(hubmod.AGENT_FILES, agent.AGENT_FILES)
        self.assertEqual(hubmod.agent_version(), agent.code_version())
        self.assertEqual(agent.CODE_VERSION, agent.code_version())
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(hubmod.agent_version(tmp))                # not deployed with the agent's files
            for name in agent.AGENT_FILES:                              # a Windows checkout: CRLF
                with open(os.path.join(agent.HERE, name), "rb") as f, open(os.path.join(tmp, name), "wb") as g:
                    g.write(f.read().replace(b"\n", b"\r\n"))
            self.assertEqual(agent.code_version(tmp), agent.CODE_VERSION)
            self.assertEqual(hubmod.agent_version(tmp), agent.CODE_VERSION)
            with open(os.path.join(tmp, "fieldwatch.py"), "ab") as g:   # any change counts
                g.write(b"# local edit\r\n")
            self.assertNotEqual(agent.code_version(tmp), agent.CODE_VERSION)

    def test_an_agent_from_before_sends_no_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            try:
                hub.push([snap(100.0)])                                 # no "ver"
                state = hub.state()
                self.assertEqual(state["agent_version"], agent.CODE_VERSION)
                self.assertEqual([a["ver"] for a in state["cars"][0]["agents"]], [None])
            finally:
                hub.close()


class PitMenuInPractice(unittest.TestCase):
    def test_the_reading_without_a_planned_stop(self):
        car = TeamCar("1_0_10")
        priv = {"fuel": 50.0, "usable": 104.0, "pit_sv_fuel": 30.0, "pit_sv_flags": 0x3F}
        car.ingest(snap(100.0, priv=priv, session_type="Practice"), 1000.0)
        pl = car.view(1001.0)["plan"]
        self.assertNotIn("add_at_box", pl)
        self.assertEqual(pl["pit_menu"], {"l": 30.0, "fuel_on": True, "check": None})
        self.assertNotIn("pit_menu", car.view(1020.0)["plan"])           # the driving PC went quiet


class OverHttp(unittest.TestCase):
    def test_agents_through_hubclient(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            srv, base = start_server(hub)
            try:
                race = S.TeamRace()
                agents = [(TeamAgent(name), S.View(race, uid)) for uid, name in S.DRIVERS]
                with contextlib.redirect_stdout(io.StringIO()):
                    clients = [HubClient(base, "k") for _ in agents]
                    while race.team.progress < 40.0:
                        race.step(0.1)
                        for (agent, view), client in zip(agents, clients):
                            client.send(agent.tick(view, race.t))
                    deadline = time.time() + 15
                    while time.time() < deadline and len(hub.state()["cars"][0]["laps"]) < 39:
                        time.sleep(0.2)
                    time.sleep(1.5)
                for client in clients:
                    client.close()
                    self.assertEqual(client.hub_version, hub.agent_version)    # from every push's answer
                car = hub.state()["cars"][0]
                self.assertEqual({a["ver"] for a in car["agents"]}, {hub.agent_version})
                self.assertEqual(len(car["laps"]), 39)
                stop, truth = car["stops"][0], race.truth_stops[0]
                self.assertEqual((stop["lap"], stop["driver_in"], stop["driver_out"]), (truth["lap"], "Jim", "Bas"))
                self.assertAlmostEqual(stop["fuel_added"], truth["target"] - truth["fuel_in"], delta=0.5)
                # the Race tab: leaderboard, the outline the driving PC drew, the Drivers tab
                self.assertEqual(status(base + "/api/race"), 401)
                req = urllib.request.Request(base + "/api/race", headers={"X-Team-Key": "k"})
                with urllib.request.urlopen(req, timeout=3) as r:
                    rd = json.loads(r.read())
                rows = rd["rows"]
                self.assertEqual(len(rows), len(race.cars))
                self.assertEqual([x["key"] for x in rd["sessions"]], [rd["session"]])
                self.assertTrue(rd["has_board"] and rd["map"]["north"])
                us = next(r for r in rows if r["us"])
                self.assertEqual((us["num"], us["stops"], us["laps"]), ("10", 1, 39))
                self.assertTrue(all(r["avg"] and r["vmax"] for r in rows))
                url = base + "/api/trackmap?" + urllib.parse.urlencode({"path": S.TRACK_PATH})
                with urllib.request.urlopen(urllib.request.Request(url, headers={"X-Team-Key": "k"}), timeout=3) as r:
                    etag, tm = r.headers["ETag"], json.loads(r.read())
                self.assertEqual(len(tm["points"]), 500)
                req = urllib.request.Request(url, headers={"X-Team-Key": "k", "If-None-Match": etag})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(ctx.exception.code, 304)
                self.assertEqual(status(base + "/api/trackmap?path=monza+full", "k"), 404)
                req = urllib.request.Request(base + "/api/drivers", headers={"X-Team-Key": "k"})
                with urllib.request.urlopen(req, timeout=3) as r:
                    d = json.loads(r.read())
                per_driver = {}
                for lap in car["laps"]:
                    per_driver[lap["driver"]] = per_driver.get(lap["driver"], 0) + 1
                self.assertEqual({x["driver"]: x["laps"] for x in d["drivers"]}, per_driver)
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()


if __name__ == "__main__":
    unittest.main()
