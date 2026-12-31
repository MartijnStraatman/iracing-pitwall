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


class ImageFiles(unittest.TestCase):
    """The hub runs from its image (Dockerfile): every module of ours it imports must be copied in,
    and the agent's files too (hashed by the hub: which agents are out of date)."""

    def test_the_image_has_every_file_the_hub_needs(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "Dockerfile"), encoding="utf-8") as f:
            text = f.read().replace("\\\n", " ")
        files = [w for line in re.findall(r"^COPY (.+)$", text, re.M) for w in line.split()[:-1]]
        for name in ("hub.py", "dashboard.html", "iracing_catalog.json", *hubmod.AGENT_FILES):
            self.assertIn(name, files)
        todo, seen = ["hub.py"], set()
        while todo:                                  # hub.py and what it imports, and so on
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            self.assertIn(name, files, "the hub needs it")
            with open(os.path.join(root, name), encoding="utf-8") as f:
                for mod in re.findall(r"^\s*(?:from|import) (\w+)", f.read(), re.M):
                    if os.path.exists(os.path.join(root, mod + ".py")):
                        todo.append(mod + ".py")
        for d in re.findall(r"(\w+)/", " ".join(files)):
            self.assertTrue(os.path.isdir(os.path.join(root, d)), d)
        self.assertIn("static/", files)
        for name, _ in hubmod.STATIC.values():      # what the hub serves from it is there
            self.assertTrue(os.path.isfile(os.path.join(root, "static", name)), name)

    def test_the_dashboard_has_every_file_and_page_that_is_linked(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "dashboard.html"), encoding="utf-8") as f:
            page = f.read()
        fonts = re.findall(r"url\((/[^)]+)\)", page)
        self.assertEqual(len(fonts), 1)
        for path in fonts:                           # its fonts come from the hub, no font CDN
            self.assertIn(path, hubmod.STATIC)
        tabs = re.search(r"const TABS = \{(.*?)\};", page, re.S).group(1)
        pages = set(re.findall(r"(\w+): \{every", tabs))
        with open(os.path.join(root, "notify.py"), encoding="utf-8") as f:
            text = f.read()
        linked = set(re.findall(r'tab(?:: str)?\s*=\s*"(\w+)"', text)) | set(re.findall(r"/#(\w+)", text))
        self.assertLessEqual({"team", "drivers", "sessions", "account"}, linked)
        linked |= {"race", "field", "report", "compare", "coach", "fuel"}          # bookmarks from before the menu
        linked |= set(re.findall(r'href="#(\w+)"', page))
        self.assertLessEqual(linked, pages)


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
                self.assertEqual(status(base + "/api/state", "rïght"), 401)     # not ASCII: refused, no crash
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()



class Browser:
    """The dashboard in one browser: keeps the login cookie and sends the page's header."""

    def __init__(self, base, team=None):
        self.base, self.team, self.cookie = base, team, None

    def __call__(self, path, body=None, method=None, page=True, key=None):
        h = {"X-Teamdash": "1"} if page else {}
        if self.cookie:
            h["Cookie"] = self.cookie
        if self.team:
            h["X-Team"] = str(self.team)
        if key:
            h["X-Team-Key"] = key
        data = json.dumps(body).encode() if body is not None else (b"" if method is None and path in POSTS else None)
        req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                code, headers, raw = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            code, headers, raw = e.code, e.headers, e.read()
        self.set_cookie = headers.get("Set-Cookie")
        if self.set_cookie:
            v = self.set_cookie.split(";")[0]
            self.cookie = v if v.split("=", 1)[1] else None
        return code, json.loads(raw) if raw else None


POSTS = ("/api/logout",)


class Logins(unittest.TestCase):
    """Users and teams over HTTP: setting up team 1 with the hub's key, invites, agent keys, every
    team seeing only its own data, roles, resets, logging out."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = Hub("k", self.tmp.name)
        self.srv, self.base = start_server(self.hub)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        self.tmp.cleanup()

    def setup_bas(self):
        bas = Browser(self.base)
        self.assertEqual(bas("/api/setup", {"key": "k", "name": "Bas", "password": "bas-secret"})[0], 200)
        return bas

    def join(self, owner, name, password, role=None):
        token = owner("/api/team/invites", {"role": role} if role else {})[1]["token"]
        b = Browser(self.base, owner.team)
        code, _ = b("/api/link", {"token": token, "name": name, "password": password})
        self.assertEqual(code, 200)
        b.team = None
        return b

    def test_setup_and_login(self):
        b = Browser(self.base)
        self.assertEqual(b("/api/me"), (401, {"error": "not logged in", "setup": True}))
        self.assertEqual(b("/api/state")[0], 401)
        self.assertEqual(b("/api/setup", {"key": "wrong", "name": "Bas", "password": "bas-secret"})[0], 403)
        self.assertEqual(b("/api/setup", {"key": "k", "name": "Bas", "password": "short"})[0], 400)
        self.assertEqual(b("/api/setup", {"key": "k", "name": "<b>", "password": "bas-secret"})[0], 400)
        self.assertEqual(b("/api/setup", {"key": "k", "name": "Bas", "password": "bas-secret"}, page=False)[0], 403)
        self.assertEqual(b("/api/setup", {"key": "k", "name": "Bas", "password": "bas-secret"})[0], 200)
        for part in ("teamdash_session=", "Path=/", f"Max-Age={400 * 86400}", "HttpOnly", "SameSite=Strict"):
            self.assertIn(part, b.set_cookie)
        self.assertNotIn("Secure", b.set_cookie)                        # plain http (a hub on a PC)
        code, me = b("/api/me")
        self.assertEqual((code, me["user"]["name"], me["user"]["admin"]), (200, "Bas", True))
        self.assertEqual([(t["id"], t["role"]) for t in me["teams"]], [(1, "owner")])
        self.assertEqual(b("/api/state")[0], 200)
        self.assertEqual(status(self.base + "/api/state", "k"), 200)    # agents: the hub's key as before

        other = Browser(self.base)
        self.assertEqual(other("/api/me"), (401, {"error": "not logged in", "setup": False}))
        self.assertEqual(other("/api/setup", {"key": "k", "name": "Eve", "password": "eve-secret"})[0], 403)
        self.assertEqual(other("/api/login", {"name": "bas", "password": "wrong-one"})[0], 401)
        self.assertEqual(other("/api/login", {"name": " bas ", "password": "bas-secret"})[0], 200)   # any case
        for _ in range(5):
            self.assertEqual(Browser(self.base)("/api/login", {"name": "Bas", "password": "guess-1234"})[0], 401)
        self.assertEqual(Browser(self.base)("/api/login", {"name": "Bas", "password": "bas-secret"})[0], 429)

        self.assertEqual(other("/api/logout")[0], 200)
        self.assertIsNone(other.cookie)
        self.assertEqual(b("/api/me")[0], 200)                         # only that browser logged out

    def test_secure_cookie_behind_https(self):
        self.setup_bas()
        req = urllib.request.Request(self.base + "/api/login", json.dumps({"name": "Bas", "password": "bas-secret"}).encode(),
                                     {"X-Teamdash": "1", "X-Forwarded-Proto": "https"})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertIn("; Secure", r.headers["Set-Cookie"])

    def test_invites_keys_and_roles(self):
        bas = self.setup_bas()
        code, link = Browser(self.base)("/api/link?token=nope")
        self.assertEqual(code, 404)
        token = bas("/api/team/invites", {})[1]["token"]
        code, link = Browser(self.base)("/api/link?token=" + token)
        self.assertEqual((code, link["kind"], link["role"]), (200, "invite", "member"))
        jim = Browser(self.base)
        self.assertEqual(jim("/api/link", {"token": token, "name": "bas", "password": "jim-secret"})[0], 403)  # taken
        self.assertEqual(jim("/api/link", {"token": token, "name": "Jim", "password": "jim-secret"})[0], 200)
        self.assertEqual(Browser(self.base)("/api/link", {"token": token, "name": "Eve", "password": "eve-secret"})[0], 404)
        code, me = jim("/api/me")
        self.assertEqual(([(t["id"], t["role"]) for t in me["teams"]], me["user"]["admin"]), ([(1, "member")], False))

        self.assertEqual(jim("/api/team/invites", {})[0], 403)          # members don't invite
        self.assertEqual(jim("/api/team/keys", {"team_wide": True})[0], 403)
        jkey = jim("/api/team/keys", {})[1]["token"]
        body = json.dumps({"messages": []}).encode()
        self.assertEqual(status(self.base + "/api/push", jkey, body), 200)
        mine = jim("/api/team")[1]
        self.assertEqual([(k["label"], k["mine"]) for k in mine["keys"]], [("Jim's PC", True)])
        self.assertEqual(mine["invites"], [])
        self.assertEqual([(m["name"], m["role"]) for m in mine["members"]], [("Bas", "owner"), ("Jim", "member")])
        team = bas("/api/team")[1]
        self.assertEqual(sorted(k["label"] for k in team["keys"]), ["Jim's PC", "The hub's team key"])
        hub_key = next(k for k in team["keys"] if k["hub"])
        self.assertEqual(bas(f"/api/team/keys/{hub_key['id']}", method="DELETE")[0], 403)
        self.assertEqual(Browser(self.base)("/api/team", key="k")[0], 403)   # an agent key isn't a login

        jim_id = next(m["id"] for m in team["members"] if m["name"] == "Jim")
        bas_id = next(m["id"] for m in team["members"] if m["name"] == "Bas")
        self.assertEqual(bas(f"/api/team/members/{bas_id}", {"role": "member"})[0], 403)   # the last owner
        self.assertEqual(bas(f"/api/team/members/{bas_id}", method="DELETE")[0], 403)
        self.assertEqual(jim(f"/api/team/members/{bas_id}", method="DELETE")[0], 403)     # members can't
        self.assertEqual(bas(f"/api/team/members/{jim_id}", {"role": "owner"})[0], 200)
        self.assertEqual(jim("/api/team")[1]["team"]["role"], "owner")
        self.assertEqual(jim(f"/api/team/members/{jim_id}", {"role": "member"})[0], 200)
        self.assertEqual(bas("/api/team", {"name": "BP-Racing"})[0], 200)
        self.assertEqual(jim("/api/me")[1]["teams"][0]["name"], "BP-Racing")

        # a reset link: a new password, and Jim's other logins end
        reset = bas(f"/api/team/members/{jim_id}/reset", {})[1]["token"]
        self.assertEqual(Browser(self.base)("/api/link?token=" + reset)[1]["user_name"], "Jim")
        fresh = Browser(self.base)
        self.assertEqual(fresh("/api/link", {"token": reset, "password": "jim-new-secret"})[0], 200)
        self.assertEqual(jim("/api/me")[0], 401)
        self.assertEqual(fresh("/api/me")[1]["user"]["name"], "Jim")
        self.assertEqual(Browser(self.base)("/api/login", {"name": "Jim", "password": "jim-new-secret"})[0], 200)

        # changing the password keeps this login, ends the others
        other = Browser(self.base)
        other("/api/login", {"name": "Jim", "password": "jim-new-secret"})
        self.assertEqual(fresh("/api/password", {"old": "nope-nope", "new": "jim-third-one"})[0], 403)
        self.assertEqual(fresh("/api/password", {"old": "jim-new-secret", "new": "jim-third-one"})[0], 200)
        self.assertEqual((fresh("/api/me")[0], other("/api/me")[0]), (200, 401))

        # leaving the team takes Jim's agent key with him
        self.assertEqual(fresh(f"/api/team/members/{jim_id}", method="DELETE")[0], 200)
        self.assertEqual(fresh("/api/me")[1]["teams"], [])
        self.assertEqual(fresh("/api/state"), (403, {"error": "You're not in a team yet.", "team": True}))
        self.assertEqual(fresh("/api/password", {"old": "jim-third-one", "new": "jim-fourth-1"})[0], 200)  # no team needed
        self.assertEqual(status(self.base + "/api/push", jkey, body), 401)

    def test_teams_see_only_their_own(self):
        bas = self.setup_bas()
        drive(S.TeamRace(), self.hub, 3)                                 # team 1's race
        self.assertEqual(len(bas("/api/state")[1]["cars"]), 1)
        code, made = bas("/api/admin/teams", {"name": "Other Racing"})
        self.assertEqual(code, 200)
        ann = Browser(self.base)
        self.assertEqual(ann("/api/link", {"token": made["token"], "name": "Ann", "password": "ann-secret"})[0], 200)
        code, me = ann("/api/me")
        self.assertEqual([(t["name"], t["role"]) for t in me["teams"]], [("Other Racing", "owner")])
        self.assertEqual(ann("/api/admin/teams")[0], 403)
        self.assertEqual([t["name"] for t in bas("/api/admin/teams")[1]["teams"]], ["Our team", "Other Racing"])

        self.assertEqual(ann("/api/state")[1]["cars"], [])
        ann.team = 1
        self.assertEqual(ann("/api/state"), (403, {"error": "You're not in this team.", "team": True}))
        ann.team = None
        akey = ann("/api/team/keys", {})[1]["token"]
        req = urllib.request.Request(self.base + "/api/state", headers={"X-Team-Key": akey})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(json.loads(r.read())["cars"], [])
        self.assertTrue(os.path.isdir(os.path.join(self.tmp.name, "teams", str(made["id"]))))

        doc = ann("/api/fuel-config")[1]
        before = bas("/api/fuel-config")[1]["version"]
        doc["doc"].setdefault("models", {})["ferrari296gt3"] = {"tank_l": 104.0}
        self.assertEqual(ann("/api/fuel-config", {"doc": doc["doc"], "base": doc["version"]}, method="PUT")[0], 200)
        self.assertEqual(bas("/api/fuel-config")[1]["version"], before)

        # Bas joins Ann's team with his account (an invite and his own password)
        token = ann("/api/team/invites", {})[1]["token"]
        self.assertEqual(Browser(self.base)("/api/link", {"token": token, "name": "Bas", "password": "wrong-pass"})[0], 403)
        self.assertEqual(bas("/api/link", {"token": token, "name": "Bas", "password": "bas-secret"})[0], 200)
        self.assertEqual([t["name"] for t in bas("/api/me")[1]["teams"]], ["Other Racing", "Our team"])
        bas.team = made["id"]
        self.assertEqual(bas("/api/state")[1]["cars"], [])
        bas.team = 1
        self.assertEqual(len(bas("/api/state")[1]["cars"]), 1)
        # Ann owns only her team: Bas (the admin, also in team 1) is out of her reach
        bas_id = bas("/api/me")[1]["user"]["id"]
        self.assertEqual(ann(f"/api/team/members/{bas_id}/reset", {})[0], 403)

    def test_changes_need_the_page_header(self):
        bas = self.setup_bas()
        self.assertEqual(bas("/api/laps/x", method="DELETE", page=False)[0], 403)
        self.assertEqual(bas("/api/laps/x", method="DELETE")[0], 404)
        self.assertEqual(bas("/api/laps", {}, page=False)[0], 403)
        self.assertEqual(bas("/api/laps", {})[0], 400)
        self.assertEqual(bas("/api/fuel-config", {}, method="PUT", page=False)[0], 403)
        self.assertEqual(bas("/api/team/invites", {}, page=False)[0], 403)
        self.assertEqual(status(self.base + "/api/push", "k", json.dumps({"messages": []}).encode()), 200)  # agents: no header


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


class RaceResult(unittest.TestCase):
    """Where we ended, in the list of sessions: for the last session's card on Home."""

    def result(self, classes, meta="Race", **race):
        cars = [{"idx": 5 + i, "num": str(i), "class": c} for i, c in enumerate(classes)]     # ours is index 10
        m = snap(10.0, race, session_type=meta)
        m["lineup"] = cars
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            hub.push([m, {**m, "type": "lap", "lap": 1, "driver": "Jim", "lap_time": 96.0, "t": 106.0}])
            hub.close()
            hub = Hub("k", tmp)                                       # a race from before: as it was saved
            try:
                now = time.time()
                return [hub.sessions(at)["sessions"][0]["result"] for at in (now + 1, now + 13 * 3600)]
            finally:
                hub.close()

    def test_after_the_flag(self):
        want = {"pos": 10, "cars": 12, "cpos": 10, "class_cars": 12, "flag": True}
        self.assertEqual(self.result(["GT3"] * 12, state=6, pos=10, class_pos=10), [want, want])

    def test_our_class_among_others(self):
        _, r = self.result(["GTP"] * 4 + ["GT3"] * 8, state=6, pos=7, class_pos=3)
        self.assertEqual(r, {"pos": 7, "cars": 12, "cpos": 3, "class_cars": 8, "flag": True})

    def test_the_agents_stopped_before_the_flag(self):
        during, after = self.result(["GT3"] * 12, state=4, pos=4, class_pos=4, finish_in_s=3000.0)
        self.assertIsNone(during)                                     # it still runs
        self.assertEqual((after["pos"], after["flag"]), (4, False))

    def test_without_a_line_up_or_a_position(self):
        self.assertEqual(self.result([], state=6, pos=4, class_pos=4)[1],
                         {"pos": 4, "cars": None, "cpos": 4, "class_cars": None, "flag": True})
        for pos in (None, 0, -1):
            self.assertEqual(self.result(["GT3"] * 12, state=6, pos=pos, class_pos=pos), [None, None])

    def test_practice_has_no_result(self):
        self.assertEqual(self.result(["GT3"] * 12, meta="Practice", state=6, pos=1, class_pos=1), [None, None])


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


class PitEventsAroundTheGarage(unittest.TestCase):
    """Monza practice, 2026-12-18: joining from the garage, a reset into the pits and a trip to the
    garage from the stall each made a stop on the hub, the last with 0 L (the sim's reading there)."""
    GARAGE = (-1, False, 0.0)

    def run_agent(self, stype, steps, hub=None):
        """steps: (CarIdxTrackSurface, CarIdxOnPitRoad, FuelLevel), 30 s apart; -> the pit events."""
        agent, events = TeamAgent("Jim"), []
        for i, (surf, on_pit, fuel) in enumerate(steps):
            ir = {"DriverInfo": {"DriverCarIdx": 0, "DriverUserID": 1,
                                 "Drivers": [{"CarIdx": 0, "UserID": 1, "UserName": "Jim"}]},
                  "WeekendInfo": {"SubSessionID": 5},
                  "SessionInfo": {"Sessions": [{"SessionNum": 0, "SessionType": stype}]},
                  "SessionNum": 0, "SessionTime": 30.0 * i, "SessionState": 4,
                  "CarIdxLapCompleted": [3], "CarIdxLapDistPct": [0.5], "CarIdxOnPitRoad": [on_pit],
                  "CarIdxTrackSurface": [surf], "FuelLevel": fuel, "IsOnTrack": surf != -1,
                  "PlayerCarInPitStall": surf == 1}
            msgs = agent.tick(ir, 30.0 * i)
            if hub:
                hub.push(msgs)
            events += [(m["phase"], m["fuel"]) for m in msgs if m["type"] == "pit"]
        return events

    def test_practice(self):
        steps = [self.GARAGE, self.GARAGE, (1, True, 60.0), (1, True, 60.0), (2, True, 60.0), (3, False, 60.0),  # joins
                 (2, True, 40.0), (1, True, 40.0), (1, True, 55.0), (2, True, 70.0), (3, False, 70.0),        # a stop
                 (3, False, 69.0), (1, True, 69.0), (1, True, 69.0), (3, False, 69.0),                       # a reset
                 (2, True, 30.0), (1, True, 30.0), (1, True, 45.0), self.GARAGE, self.GARAGE,                # a stop,
                 (1, True, 100.0), (2, True, 100.0), (3, False, 100.0)]                                      # the garage
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            events = self.run_agent("Practice", steps, hub)
            stops = next(iter(hub.cars.values())).stops
            hub.close()
        self.assertEqual(events, [("in", 40.0), ("out", 70.0), ("in", 30.0), ("out", None)])
        self.assertEqual([(s["fuel_in"], s["fuel_out"], s["fuel_added"]) for s in stops],
                         [(40.0, 70.0, 30.0), (30.0, None, None)])

    def test_race(self):
        # a tow into the stall is a visit with repairs (and maybe fuel): it stays a stop in a race
        self.assertEqual(self.run_agent("Race", [(3, False, 50.0), (3, False, 50.0), (1, True, 50.0),
                                                 (1, True, 80.0), (2, True, 80.0), (3, False, 80.0)]),
                         [("in", 50.0), ("out", 80.0)])

    def test_agent_started_during_a_stop(self):
        steps = [(1, True, 50.0), (1, True, 70.0), (3, False, 70.0)]
        self.assertEqual(self.run_agent("Race", steps), [("out", 70.0)])       # the hub still gets its end
        self.assertEqual(self.run_agent("Practice", steps), [])                # just joined, most likely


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
