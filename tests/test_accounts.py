"""Users and teams (accounts.py) and the hub's teams (hub.Teams): passwords, links that expire or
are used up, idle logins, the hub's key, who may reset whose password, and team 1 keeping the
data a hub had before teams."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulate_team as S                     # noqa: E402
from accounts import (INVITE_S, RESET_S, SESSION_IDLE_S, Accounts, Throttled,  # noqa: E402
                      check_password, hash_password)
from hub import Hub, Teams                    # noqa: E402
from tests.test_hub import drive              # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class AccountsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.acc = Accounts(os.path.join(self.tmp.name, "accounts.db"), self.clock)
        self.acc.ensure_first_team("hub-key")

    def tearDown(self):
        self.acc.close()
        self.tmp.cleanup()

    def test_passwords(self):
        h = hash_password("correct horse")
        self.assertTrue(check_password("correct horse", h))
        self.assertFalse(check_password("correct hors", h))
        self.assertFalse(check_password("x", "garbage"))
        self.assertNotEqual(h, hash_password("correct horse"))         # salted
        uid = self.acc.create_user("Jürgen O'Neil", "pässwörd-1")
        self.assertEqual(self.acc.login("jürgen o'neil", "pässwörd-1"), uid)
        self.assertIsNone(self.acc.login("Jürgen O'Neil", "wrong-pass"))
        self.assertIsNone(self.acc.login("nobody", "pässwörd-1"))
        with self.assertRaises(ValueError):
            self.acc.create_user("JÜRGEN o'neil", "another-1")         # names are the same in any case
        for bad in ("x", "a" * 33, "<script>", " ", "two  spaces ok?"):
            with self.assertRaises(ValueError, msg=bad):
                self.acc.create_user(bad, "long enough")
        self.assertEqual(self.acc.user(self.acc.create_user("  Ann   Lee ", "long enough"))["name"], "Ann Lee")

    def test_wrong_passwords_wait(self):
        self.acc.create_user("Bas", "bas-secret")
        for _ in range(5):
            self.assertIsNone(self.acc.login("Bas", "nope-nope"))
        with self.assertRaises(Throttled):
            self.acc.login("Bas", "bas-secret")
        ann = self.acc.create_user("Ann", "ann-secret")
        self.assertEqual(self.acc.login("Ann", "ann-secret"), ann)      # other names aren't held up
        self.clock.t += 901
        self.assertIsNotNone(self.acc.login("Bas", "bas-secret"))

    def test_sessions_end_when_idle(self):
        uid = self.acc.create_user("Bas", "bas-secret")
        tok = self.acc.new_session(uid)
        self.assertEqual(self.acc.session(tok)["name"], "Bas")
        self.clock.t += SESSION_IDLE_S - 10                             # used now and then: stays
        self.assertIsNotNone(self.acc.session(tok))
        self.clock.t += SESSION_IDLE_S - 10
        self.assertIsNotNone(self.acc.session(tok))
        self.clock.t += SESSION_IDLE_S + 1
        self.assertIsNone(self.acc.session(tok))
        self.assertIsNone(self.acc.session("made-up"))
        tok = self.acc.new_session(uid)
        self.acc.logout(tok)
        self.assertIsNone(self.acc.session(tok))

    def test_links_expire_and_work_once(self):
        tok = self.acc.new_link("invite", 1)
        self.assertEqual(self.acc.link(tok)["team_name"], "Our team")
        self.clock.t += INVITE_S + 1
        self.assertIsNone(self.acc.link(tok))
        with self.assertRaises(LookupError):
            self.acc.redeem(tok, "Jim", "jim-secret")
        tok = self.acc.new_link("invite", 1)
        uid = self.acc.redeem(tok, "Jim", "jim-secret")
        self.assertEqual(self.acc.role(1, uid), "member")
        with self.assertRaises(LookupError):
            self.acc.redeem(tok, "Eve", "eve-secret")

        old = self.acc.new_link("reset", 1, uid)
        new = self.acc.new_link("reset", 1, uid)
        self.assertIsNone(self.acc.link(old))                           # only the newest reset works
        self.clock.t += RESET_S - 1
        self.assertEqual(self.acc.redeem(new, None, "jim-new-pass"), uid)
        self.assertEqual(self.acc.login("Jim", "jim-new-pass"), uid)

    def test_hub_key(self):
        self.assertTrue(self.acc.has_hub_key())
        self.assertEqual(self.acc.key("hub-key")["team"], 1)
        self.acc.ensure_first_team("hub-key")                           # the same at every start
        self.assertEqual(len(self.acc.keys(1)), 1)
        self.acc.ensure_first_team("new-key")                           # the hub restarted with another
        self.assertIsNone(self.acc.key("hub-key"))
        self.assertEqual(self.acc.key("new-key")["team"], 1)
        self.acc.ensure_first_team(None)                                # no --key: the last one stays
        self.assertIsNotNone(self.acc.key("new-key"))

    def test_setup_once(self):
        self.assertTrue(self.acc.needs_setup())
        with self.assertRaises(PermissionError):
            self.acc.claim("wrong", "Bas", "bas-secret")
        bas = self.acc.claim("hub-key", "Bas", "bas-secret")
        self.assertEqual((self.acc.role(1, bas), self.acc.user(bas)["admin"]), ("owner", True))
        self.assertFalse(self.acc.needs_setup())
        with self.assertRaises(PermissionError):
            self.acc.claim("hub-key", "Eve", "eve-secret")

    def test_who_may_reset(self):
        bas = self.acc.claim("hub-key", "Bas", "bas-secret")            # admin, owns team 1
        t2 = self.acc.create_team("Other Racing")
        ann = self.acc.redeem(self.acc.new_link("invite", t2, role="owner"), "Ann", "ann-secret")
        jim = self.acc.redeem(self.acc.new_link("invite", t2), "Jim", "jim-secret")
        self.assertTrue(self.acc.may_reset(ann, jim))                   # only in Ann's team
        self.acc.add_member(1, jim)
        self.assertFalse(self.acc.may_reset(ann, jim))                  # also in Bas's team
        self.assertTrue(self.acc.may_reset(bas, jim))                   # the admin may
        self.acc.add_member(t2, bas)
        self.assertFalse(self.acc.may_reset(ann, bas))                  # never the admin

    def test_roles(self):
        bas = self.acc.claim("hub-key", "Bas", "bas-secret")
        jim = self.acc.redeem(self.acc.new_link("invite", 1), "Jim", "jim-secret")
        with self.assertRaises(PermissionError):
            self.acc.set_role(1, bas, "member")
        with self.assertRaises(PermissionError):
            self.acc.remove_member(1, bas)
        self.acc.redeem(self.acc.new_link("invite", 1, role="owner"), "Jim", "jim-secret")    # promoted
        self.assertEqual(self.acc.role(1, jim), "owner")
        self.acc.redeem(self.acc.new_link("invite", 1), "Jim", "jim-secret")    # an invite never demotes
        self.assertEqual(self.acc.role(1, jim), "owner")
        self.acc.set_role(1, bas, "member")
        key = self.acc.new_key(1, bas)
        self.acc.remove_member(1, bas)
        self.assertIsNone(self.acc.key(key))                            # gone with him
        with self.assertRaises(ValueError):
            self.acc.set_role(1, jim, "king")

    def test_notification_settings(self):
        a = self.acc
        bas = a.claim("hub-key", "Bas", "bas-secret")
        out = a.create_user("Out", "out-secret")                       # in no team
        self.assertEqual(a.profile(bas), {"email": None, "iracing": None, "url": None})
        for bad in ({"email": "bas@"}, {"email": "a b@example.com"}, {"iracing": "x" * 61},
                    {"url": "javascript:alert(1)"}, {"url": "https://hub/x/y"}, {"colour": "red"}):
            with self.assertRaises(ValueError, msg=bad):
                a.set_profile(bas, **bad)
        a.set_profile(bas, email=" bas@example.com ", url="https://teamdash-hub.tail.ts.net/")
        a.set_profile(bas, iracing="Bas  Jansen")                       # the others stay
        self.assertEqual(a.profile(bas), {"email": "bas@example.com", "iracing": "Bas Jansen",
                                          "url": "https://teamdash-hub.tail.ts.net"})
        a.set_profile(bas, email="")
        self.assertIsNone(a.profile(bas)["email"])
        events, chans = {"stop", "driving"}, ("email", "push")
        with self.assertRaises(PermissionError):
            a.set_subs(out, 1, {"stop": ["email"]}, events, chans)
        with self.assertRaises(ValueError):
            a.set_subs(bas, 1, {"stop": "email"}, events, chans)
        a.set_subs(bas, 1, {"stop": ["push", "email", "push"], "driving": []}, events, chans)
        self.assertEqual(a.subs(bas, 1), {"stop": ["email", "push"]})
        self.assertEqual([(s["name"], s["channels"]) for s in a.subscribers(1, "stop")], [("Bas", {"email", "push"})])
        self.assertEqual(a.subscribers(1, "driving"), [])
        # push: the same browser again is one device, at most MAX_PUSH, a device is the user's own
        first = a.push_add(bas, "https://fcm.googleapis.com/x0", "p", "a", "Chrome")
        a.push_add(bas, "https://fcm.googleapis.com/x0", "p2", "a2", "Chrome")
        self.assertEqual([(d["p256dh"], d["label"]) for d in a.push_subs(bas)], [("p2", "Chrome")])
        for i in range(1, 12):
            self.clock.t += 1
            a.push_add(bas, f"https://fcm.googleapis.com/x{i}", "p", "a")
        subs = a.push_subs(bas)
        self.assertEqual((len(subs), subs[0]["endpoint"]), (10, "https://fcm.googleapis.com/x2"))
        with self.assertRaises(LookupError):
            a.push_delete(out, subs[0]["id"])
        with self.assertRaises(LookupError):
            a.push_delete(bas, first)                                   # replaced, then gone over the cap

    def test_what_the_overlay_compares_with(self):
        jim, bas = (self.acc.create_user(n, "long enough") for n in ("Jim", "Bas"))
        for uid in (jim, bas):
            self.acc.add_member(1, uid, "owner")
        self.assertIsNone(self.acc.in_car(jim, 1, "spa 2024 up", "ferrari296gt3"))
        self.acc.set_in_car(jim, 1, "spa 2024 up", "ferrari296gt3", "driver:Bas")
        self.acc.set_in_car(jim, 1, "Spa 2024 Up ", "Ferrari296GT3", "ghost:12")                     # the same track and car
        self.acc.set_in_car(jim, 1, "monza full", "ferrari296gt3", "ghost:12")
        self.acc.set_in_car(bas, 1, "monza full", "ferrari296gt3", "ghost:12")
        mine = lambda uid, track="monza full", tid=1: self.acc.in_car(uid, tid, track, "ferrari296gt3")
        self.assertEqual((mine(jim, "spa 2024 up"), mine(jim), mine(jim, tid=2), mine(jim, "spa")), ("ghost:12", "ghost:12", None, None))
        self.acc.forget_in_car(jim, "ghost:12")                         # the file is gone: on every track, and only for its owner
        self.assertEqual((mine(jim, "spa 2024 up"), mine(jim), mine(bas)), (None, None, "ghost:12"))
        self.acc.set_in_car(bas, 1, "monza full", "ferrari296gt3")
        self.assertIsNone(mine(bas))
        self.acc.set_in_car(bas, 1, "monza full", "ferrari296gt3", "self")
        self.acc.remove_member(1, bas)
        self.acc.add_member(1, bas, "member")
        self.assertIsNone(mine(bas))                                    # who left and came back starts afresh

    def test_who_drives_under_a_name(self):
        jim, bas = (self.acc.create_user(n, "long enough") for n in ("Jim", "Bas"))
        self.acc.add_member(1, jim, "owner")
        who = lambda name: self.acc.member_named(1, name)
        self.assertEqual((who("Jim"), who(" JIM "), who("Bas"), who(""), who(None)), (jim, jim, None, None, None))      # Bas isn't in the team
        self.acc.add_member(1, bas, "member")
        self.acc.set_profile(bas, iracing="Bas  Tester")
        self.assertEqual((who("bas tester"), who("Bas")), (bas, None))  # the name in iRacing goes before the account's
        self.acc.set_profile(bas, iracing="Jim")
        self.assertIsNone(who("Jim"))                                   # two say so: nobody


class TeamsTest(unittest.TestCase):
    def test_team_one_keeps_the_data_from_before_teams(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Hub("k", tmp)                                         # a hub from before teams
            drive(S.TeamRace(), old, 3)
            old.close()
            teams = Teams(tmp, "k")
            try:
                self.assertEqual(teams.accounts.team(1)["name"], "BP-Racing")   # the iRacing team in the data
                self.assertEqual(len(teams.hub(1).cars), 1)
                t2 = teams.accounts.create_team("Other Racing")
                self.assertEqual(teams.hub(t2).cars, {})
                self.assertTrue(os.path.isdir(os.path.join(tmp, "teams", str(t2))))
                self.assertIsNone(teams.hub(99))
            finally:
                teams.close()
            again = Hub(None, tmp)                                      # an older hub still finds it
            self.assertEqual(len(again.cars), 1)
            again.close()


if __name__ == "__main__":
    unittest.main()
