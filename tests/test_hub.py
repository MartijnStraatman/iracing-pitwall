"""Hub and agent behaviour around the edges: team key, restarts, a driver's PC dropping out,
pit events outside racing, and the real HTTP path."""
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

import simulate_team as S                     # noqa: E402
from agent import HubClient, TeamAgent        # noqa: E402
from hub import Hub, serve                    # noqa: E402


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
                car = hub.state()["cars"][0]
                self.assertEqual(len(car["laps"]), 39)
                stop, truth = car["stops"][0], race.truth_stops[0]
                self.assertEqual((stop["lap"], stop["driver_in"], stop["driver_out"]), (truth["lap"], "Jim", "Bas"))
                self.assertAlmostEqual(stop["fuel_added"], truth["target"] - truth["fuel_in"], delta=0.5)
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()


if __name__ == "__main__":
    unittest.main()
