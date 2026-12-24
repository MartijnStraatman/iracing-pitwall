"""Notifications (notify.py): the events of the simulated race, each once and only when new; who
gets them, by which channel; web push's encryption (RFC 8291's example) and VAPID token; the
account page's endpoints."""
import json
import os
import ssl
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))         # test_hub's helpers

import simulate_team as S                     # noqa: E402
from hub import Hub, Teams                    # noqa: E402
from notify import (Detector, Event, Mailer, Notifier, Pusher, b64u, check_subscription, encrypt,  # noqa: E402
                    push_endpoint_ok, unb64u)
from test_hub import Browser, drive, start_server   # noqa: E402

try:
    import cryptography  # noqa: F401
    HAVE_CRYPTO = True
except ImportError:                           # the hub's group: uv run --group hub
    HAVE_CRYPTO = False

# RFC 8291, section 5: the example message, keys and salt, and what goes over the wire
RFC = {"as_private": "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw",
       "ua_public": "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
       "salt": "DGv6ra1nlYgDCS1FRnbzlw", "auth": "BTBZMqHH6r4Tts7J_aSIgg",
       "body": "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tl"
               "zAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"}
FCM = "https://fcm.googleapis.com/fcm/send/abc:def"


class RaceEvents(unittest.TestCase):
    """The whole simulated race (two drivers swapping at every stop), looked at every 5 s."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.data = os.path.join(cls.tmp.name, "hub")
        cls.events, state = [], {"t": -1e9, "det": None}

        def tick(race):
            if race.t - state["t"] < 5:
                return
            state["t"] = race.t
            hub = cls.hub_box[0]
            if hub is not None:
                cls.events += state["det"].scan(hub)
        cls.hub_box = [None]
        real = S.Hub

        class Watched(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                cls.hub_box[0] = self
                state["det"] = Detector(self.data_dir)
        S.Hub = Watched
        try:
            cls.race, cls.hub, _ = S.run(fast=True, data_dir=cls.data, tick=tick)
        finally:
            S.Hub = real
        cls.det = state["det"]
        cls.events += cls.det.scan(cls.hub, time.time() + 120)     # the agents stopped after the flag

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        cls.tmp.cleanup()

    def kind(self, k):
        return [e for e in self.events if e.kind == k]

    def test_each_event_once(self):
        keys = [e.key for e in self.events]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(self.kind("session")), 1)
        self.assertEqual(self.kind("silent"), [])                      # every PC sent all race

    def test_who_drives(self):
        truth = [S.DRIVERS[0][1]] + [s["driver_out"] for s in self.race.truth_stops]
        self.assertEqual([e.about for e in self.kind("driving")], truth)
        self.assertEqual([e.title for e in self.kind("driving")], [f"{d} is driving" for d in truth])
        self.assertIn("stint 2", self.kind("driving")[1].body)

    def test_stops(self):
        stops = self.kind("stop")
        self.assertEqual([e.title for e in stops], [f"Pit stop, lap {s['lap']}" for s in self.race.truth_stops])
        self.assertIn("Jim → Bas", stops[0].short)
        self.assertRegex(stops[0].short, r"\+\d+\.\d L")
        self.assertGreaterEqual(len(self.kind("box")), len(stops))       # box this lap before each stop

    def test_drive_reports(self):
        reports = self.kind("drive_report")
        self.assertEqual(len(reports), len(self.race.truth_stops) + 1)    # a swap at every stop
        self.assertEqual([e.about for e in reports], [e.about for e in self.kind("driving")])
        laps = [int(e.short.split()[0]) for e in reports]
        self.assertEqual(sum(laps), len(self.hub.cars[self.kind("stop")[0].car].laps))
        self.assertIn("best", reports[0].body)
        self.assertIn("L per lap", reports[0].body)
        # each one right after its swap, the last when the session ended, before the session report
        order = [e.kind for e in self.events if e.kind in ("drive_report", "session_report", "stop")]
        self.assertEqual(order[-2:], ["drive_report", "session_report"])
        for i, k in enumerate(order[:-2]):
            if k == "stop":
                self.assertEqual(order[i + 1], "drive_report")

    def test_incidents(self):
        # the sim: +4x on lap 15 (Jim), +2x on lap 40 and +4x on lap 66 (Bas); a penalty at 10x, 15x, out at 17x
        inc = self.kind("incident")
        self.assertEqual([e.key for e in inc], ["incident:4", "incident:6", "incident:10"])
        self.assertEqual([e.title for e in inc], ["Incident +4x", "Incident +2x", "Incident +4x"])
        self.assertEqual([e.about for e in inc], ["Jim", "Bas", "Bas"])
        self.assertIn("6x to a penalty at 10x", inc[0].short)
        self.assertIn("on lap 16", inc[0].short)          # the sim adds it as the car crosses the line
        lim = self.kind("incident_limit")
        self.assertEqual([e.key for e in lim], ["inc_near:10", "inc_step:10"])
        self.assertEqual(lim[0].title, "4x to a penalty at 10x")
        self.assertIn("iRacing gives a penalty", lim[1].short)

    def test_session_report(self):
        (rep,) = self.kind("session_report")
        self.assertEqual(rep.tab, "sessions")
        for part in ("Drivers", "Stints", "Pit stops", "Jim", "Bas", "laps"):
            self.assertIn(part, rep.body)
        advice = rep.body.split("How the advice held up\n")[1]
        self.assertIn("Came in on the box lap at 3 of 3 stops.", advice)
        self.assertIn("Came out at the predicted position at 3 of 3, behind the predicted car at 3 of 3", advice)
        self.assertIn("At the flag, lap", advice)

    def test_a_restarted_hub_sends_nothing_again(self):
        again = Detector(self.data)                                    # notified.json from the run
        self.assertEqual(again.scan(self.hub, time.time() + 180), [])
        os.remove(os.path.join(self.data, "notified.json"))           # and without it: the session was over
        self.assertEqual(Detector(self.data).scan(self.hub, time.time() + 180), [])
        self.det._save()


class Quiet(unittest.TestCase):
    def test_the_driving_pc_goes_quiet(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            drive(S.TeamRace(), hub, until_lap=3)
            det, now = Detector(tmp), time.time()
            first = det.scan(hub, now)
            self.assertEqual([e.kind for e in first], ["session", "driving"])
            car = next(iter(hub.cars.values()))
            self.assertEqual(det.scan(hub, now + 1), [])
            car.priv_wall -= 30                                       # its PC sent nothing for 30 s; others did
            (ev,) = det.scan(hub, now + 2)
            self.assertEqual((ev.kind, ev.about), ("silent", car.priv_from))
            self.assertIn("estimate", ev.short)
            self.assertEqual(det.scan(hub, now + 3), [])              # once per silence
            hub.close()

    def test_sessions_from_before_send_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            drive(S.TeamRace(), hub, until_lap=3)
            later = time.time() + 7 * 3600                            # the hub starts again hours later
            self.assertEqual(Detector(tmp).scan(hub, later), [])
            self.assertEqual(Detector(tmp).scan(hub, time.time() + 3600), [])    # no agent sends: nothing is live
            hub.close()


class FakeMail:
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def send(self, messages):
        if self.fail:
            raise self.fail
        self.sent += messages


class FakePush:
    public_key = "BKEY"

    def __init__(self, codes=None):
        self.sent, self.codes = [], codes or {}

    def send(self, sub, message, ttl=3600, urgency="normal"):
        self.sent.append((sub["endpoint"], message, ttl, urgency))
        return self.codes.get(sub["endpoint"], 201)


class Delivery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.teams = Teams(self.tmp.name, "k")
        a = self.acc = self.teams.accounts
        self.anna, self.bas = a.claim("k", "Anna", "anna-secret"), a.create_user("Bas", "bas-secret")
        a.add_member(1, self.bas)
        a.set_profile(self.anna, email="anna@example.com", iracing="Anna  de Vries", url="https://hub.example.ts.net")
        a.set_profile(self.bas, email="bas@example.com")
        self.events = ("driving", "stop", "drive_report")
        for uid in (self.anna, self.bas):
            a.set_subs(uid, 1, {k: ["email", "push"] for k in self.events}, self.events, ("email", "push"))
        self.pa = a.push_add(self.anna, FCM + "-anna", "p", "a", "Chrome on Mac")
        self.pb = a.push_add(self.bas, FCM + "-bas", "p", "a", "Safari on iPhone")
        self.mail, self.push, self.logs = FakeMail(), FakePush(), []
        self.n = Notifier(self.teams, self.mail, self.push, log=self.logs.append)

    def tearDown(self):
        self.teams.close()
        self.tmp.cleanup()

    def send(self, ev):
        hub = self.teams.hub(1)
        self.n.dispatch(1, hub, ev)
        while not self.n.jobs.empty():
            self.n.deliver(*self.n.jobs.get())

    def test_who_gets_what(self):
        self.send(Event("driving", "driving:0:Anna", "1_0_1", "Anna de Vries is driving", "body", "short",
                        about="anna DE vries"))
        self.assertEqual([to for to, *_ in self.mail.sent], ["bas@example.com"])      # not Anna: she's driving
        self.assertEqual([p[0] for p in self.push.sent], [FCM + "-bas"])
        self.assertEqual(self.push.sent[0][3], "high")
        self.send(Event("drive_report", "drive_report:1:Anna", "1_0_1", "Anna's drive", "body", "short",
                        about="Anna de Vries", tab="drivers"))
        to = [m[0] for m in self.mail.sent[1:]]
        self.assertEqual(sorted(to), ["anna@example.com", "bas@example.com"])         # her own report too
        anna = next(m for m in self.mail.sent[1:] if m[0] == "anna@example.com")
        self.assertIn("https://hub.example.ts.net/#drivers", anna[2])                  # her dashboard's address
        self.assertIn("Change that on the dashboard: https://hub.example.ts.net/#account", anna[2])
        self.send(Event("session", "session", "1_0_1", "Race at Spa", "body", "short"))   # nobody asked
        self.assertEqual(len(self.mail.sent), 3)

    def test_members_only_and_gone_subscriptions(self):
        self.acc.remove_member(1, self.bas)
        self.push.codes[FCM + "-anna"] = 410                          # Anna's browser unsubscribed
        self.send(Event("stop", "stop:0", "1_0_1", "Pit stop, lap 36", "body", "short"))
        self.assertEqual([to for to, *_ in self.mail.sent], ["anna@example.com"])
        self.assertEqual(self.acc.push_subs(self.anna), [])
        self.assertEqual(self.acc.subs(self.bas, 1), {})              # leaving the team ends them

    def test_a_mail_failure_is_logged_not_raised(self):
        self.n.mailer = FakeMail(fail=OSError("connection refused"))
        self.send(Event("stop", "stop:0", "1_0_1", "Pit stop, lap 36", "body", "short"))
        self.assertTrue(any("email for stop not sent" in m for m in self.logs))
        self.assertEqual(len(self.push.sent), 2)                      # push still went out

    def test_the_feed(self):
        self.send(Event("stop", "stop:0", "1_0_1", "Pit stop, lap 36", "the body", "short", t=123.0))
        recent = Notifier(self.teams, None, None).recent(1)           # read back from events.jsonl
        self.assertEqual([(e["title"], e["sent"]) for e in recent], [("Pit stop, lap 36", {"email": 2, "push": 2})])
        self.assertNotIn("body", recent[0])

    def test_test_messages(self):
        anna = self.acc.user(self.anna)
        self.assertIsNone(self.n.test(1, anna, "email"))
        self.assertEqual(self.mail.sent[-1][0], "anna@example.com")
        self.assertNotIn("You get this because", self.mail.sent[-1][2])
        self.assertIsNone(self.n.test(1, anna, "push"))
        self.push.codes[FCM + "-anna"] = 404
        self.assertIn("unsubscribed", self.n.test(1, anna, "push"))
        self.assertEqual(self.n.test(1, anna, "push"), "Turn on notifications on a device first.")
        self.assertIn("no mail account", Notifier(self.teams, None, None).test(1, anna, "email"))


class Email(unittest.TestCase):
    def test_settings_from_the_environment(self):
        self.assertIsNone(Mailer.from_env({"TEAMDASH_SMTP_HOST": "smtp.gmail.com"}))     # no account: no email
        m = Mailer.from_env({"TEAMDASH_SMTP_HOST": "smtp.gmail.com", "TEAMDASH_SMTP_USER": "pitwall@gmail.com",
                             "TEAMDASH_SMTP_PASSWORD": "abcdefghijklmnop"})
        self.assertEqual((m.host, m.port, m.sender), ("smtp.gmail.com", 587, "teamdash <pitwall@gmail.com>"))

    def test_starttls_then_login(self):
        calls = []

        class SMTP:
            def __init__(self, host, port, timeout):
                calls.append(("connect", host, port))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                calls.append(("quit",))

            def ehlo(self):
                calls.append(("ehlo",))

            def starttls(self, context):
                calls.append(("starttls", context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname))

            def login(self, user, password):
                calls.append(("login", user, password))

            def send_message(self, msg):
                calls.append(("send", msg["From"], msg["To"], msg["Subject"], msg.get_content().strip()))

        m = Mailer("smtp.gmail.com", 587, "pitwall@gmail.com", "app-password")
        with mock.patch("smtplib.SMTP", SMTP):
            m.send([("anna@example.com", "Pit stop, lap 36 · BP-Racing", "61 s in the pit lane."),
                    ("bas@example.com", "Pit stop, lap 36 · BP-Racing", "61 s in the pit lane.")])
        self.assertEqual(calls[:5], [("connect", "smtp.gmail.com", 587), ("ehlo",), ("starttls", True), ("ehlo",),
                                     ("login", "pitwall@gmail.com", "app-password")])   # TLS before the password
        self.assertEqual(calls[5:], [("send", "teamdash <pitwall@gmail.com>", "anna@example.com", "Pit stop, lap 36 · BP-Racing",
                                      "61 s in the pit lane."),
                                     ("send", "teamdash <pitwall@gmail.com>", "bas@example.com", "Pit stop, lap 36 · BP-Racing",
                                      "61 s in the pit lane."), ("quit",)])


@unittest.skipUnless(HAVE_CRYPTO, "web push needs cryptography (uv run --group hub)")
class WebPush(unittest.TestCase):
    def test_rfc8291_example(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.derive_private_key(int.from_bytes(unb64u(RFC["as_private"]), "big"), ec.SECP256R1())
        body = encrypt(b"When I grow up, I want to be a watermelon", RFC["ua_public"], RFC["auth"],
                       salt=unb64u(RFC["salt"]), private_key=key)
        self.assertEqual(b64u(body), RFC["body"])

    def test_vapid_token(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "vapid.pem")
            p = Pusher(path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(Pusher(path).public_key, p.public_key)          # the same key after a restart
            tok = p.token(FCM, now=1000.0)
            head, claims, sig = tok.split(".")
            self.assertEqual(json.loads(unb64u(claims)), {"aud": "https://fcm.googleapis.com", "exp": 1000 + 12 * 3600,
                                                          "sub": "https://github.com/MartijnStraatman/iracing-pitwall"})
            raw = unb64u(sig)
            pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(p.public_key))
            pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                       f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
            self.assertEqual(p.token(FCM, now=1100.0), tok)                  # kept for an hour

    def test_subscriptions(self):
        sub = {"endpoint": FCM, "keys": {"p256dh": RFC["ua_public"], "auth": RFC["auth"]}}
        self.assertEqual(check_subscription(sub), (FCM, RFC["ua_public"], RFC["auth"]))
        for bad in ({**sub, "endpoint": "https://evil.example.com/push"}, {**sub, "keys": {"p256dh": "AAAA", "auth": RFC["auth"]}},
                    {"endpoint": FCM}, "nope"):
            with self.assertRaises(ValueError):
                check_subscription(bad)


class Endpoints(unittest.TestCase):
    def test_push_hosts(self):
        for url in (FCM, "https://updates.push.services.mozilla.com/wpush/v2/x", "https://web.push.apple.com/QQ",
                    "https://wns2-am3p.notify.windows.com/w/?token=x"):
            self.assertTrue(push_endpoint_ok(url), url)
        for url in ("http://fcm.googleapis.com/x", "https://fcm.googleapis.com:8443/x", "https://notify.windows.com/x",
                    "https://fcm.googleapis.com.evil.com/x", "https://169.254.169.254/latest", "file:///etc/passwd", None):
            self.assertFalse(push_endpoint_ok(url), url)

    def test_over_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub("k", tmp)
            srv, base = start_server(hub)
            try:
                b = Browser(base)
                self.assertEqual(b("/api/notify")[0], 401)
                self.assertEqual(b("/api/setup", {"key": "k", "name": "Bas", "password": "bas-secret"})[0], 200)
                code, d = b("/api/notify")
                self.assertEqual(code, 200)
                self.assertEqual([e["kind"] for e in d["events"]][:2], ["session", "driving"])
                self.assertEqual((d["mail"], d["push_key"], d["subs"], d["devices"]), (False, None, {}, []))
                self.assertEqual(b("/api/notify", {"email": "not an address"})[0], 400)
                self.assertEqual(b("/api/notify", {"subs": {"lunch": ["email"]}})[0], 400)
                self.assertEqual(b("/api/notify", {"subs": {"stop": ["pigeon"]}})[0], 400)
                self.assertEqual(b("/api/notify", {"email": "bas@example.com"}, page=False)[0], 403)
                self.assertEqual(b("/api/notify", {"email": "bas@example.com", "iracing": "Bas Jansen",
                                                   "url": "https://teamdash-hub.x.ts.net/", "subs": {"stop": ["email", "push"]}})[0], 200)
                d = b("/api/notify")[1]
                self.assertEqual((d["profile"]["email"], d["profile"]["url"], d["subs"]),
                                 ("bas@example.com", "https://teamdash-hub.x.ts.net", {"stop": ["email", "push"]}))
                sub = {"endpoint": FCM, "keys": {"p256dh": RFC["ua_public"], "auth": RFC["auth"]}}
                self.assertEqual(b("/api/notify/push", {"subscription": {**sub, "endpoint": "https://example.com/x"}})[0], 400)
                code, r = b("/api/notify/push", {"subscription": sub, "label": "Chrome on Mac"})
                self.assertEqual(code, 200)
                self.assertEqual([x["label"] for x in b("/api/notify")[1]["devices"]], ["Chrome on Mac"])
                self.assertEqual(b("/api/notify/push", {"subscription": sub}, key="k")[0], 403)   # not with an agent key
                self.assertEqual(b("/api/notify/test", {"channel": "email"})[0], 503)        # no notifier here
                srv.teams.notifier = Notifier(srv.teams, FakeMail(), FakePush())
                self.assertEqual(b("/api/notify/test", {"channel": "email"}), (200, {"ok": True}))
                self.assertEqual(b("/api/notify")[1]["push_key"], "BKEY")
                self.assertEqual(b(f"/api/notify/push/{r['id']}", method="DELETE")[0], 200)
                self.assertEqual(b(f"/api/notify/push/{r['id']}", method="DELETE")[0], 404)
                for path, ctype in (("/sw.js", "text/javascript"), ("/manifest.webmanifest", "application/manifest+json"),
                                    ("/icon-192.png", "image/png")):
                    with urllib.request.urlopen(base + path, timeout=3) as resp:
                        self.assertEqual((resp.status, resp.headers["Content-Type"].split(";")[0]), (200, ctype))
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()


if __name__ == "__main__":
    unittest.main()
