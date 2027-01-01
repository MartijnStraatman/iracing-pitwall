"""The agents' telemetry files (ibtsync.py) and the hub's side of them: the laps of every .ibt to the
hub, the file to the bucket with a link the hub signs (s3.py), never in the way of the telemetry."""
import datetime
import gzip
import hashlib
import http.client
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import ibt                                    # noqa: E402
import ibtcar                                 # noqa: E402
import ibtfile                                # noqa: E402
import ibtsync                                # noqa: E402
import s3                                     # noqa: E402
import simulate_team as S                     # noqa: E402
from agent import HubClient, TeamAgent        # noqa: E402
from hub import Hub, serve                    # noqa: E402
from laps import LapStore, validate          # noqa: E402
from test_laps import make_lap               # noqa: E402

KEY = "ibt-test-key"
NAME = "ferrari296gt3_virginia 2022 full 2026-12-23 10-00-00.ibt"


class FakeS3:
    """One bucket's S3 endpoint: a PUT on a link the bucket's key signed stores the body; hold()
    keeps the answers waiting until release()."""

    def __init__(self, bucket="team-bucket", secret="SK"):
        self.objects, self.puts, self.refused = {}, [], []
        self.started = threading.Event()             # a PUT has come in
        self._go = threading.Event()
        self._go.set()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_PUT(self):
                outer.started.set()
                u = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                if len(body) < n:                     # the client stopped half way: nothing stored
                    return
                outer._go.wait(60)
                key = urllib.parse.unquote(u.path)[len(f"/{bucket}/"):]
                try:
                    t = datetime.datetime.strptime(q["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)
                    ok = (u.path.startswith(f"/{bucket}/") and
                          outer.check.presign("PUT", key, int(q["X-Amz-Expires"]), now=t).endswith(
                              "X-Amz-Signature=" + q["X-Amz-Signature"]))
                except (KeyError, ValueError):
                    ok = False
                if not ok:
                    outer.refused.append(key)
                    body = b"<Error><Code>SignatureDoesNotMatch</Code></Error>"
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                outer.objects[key] = body
                outer.puts.append(key)
                self.send_response(200)
                self.send_header("ETag", f'"{hashlib.md5(body).hexdigest()}"')
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.bucket = s3.Bucket(self.url, "de", bucket, "AK", secret, "teamdash/")    # what the hub signs with
        self.check = s3.Bucket(self.url, "de", bucket, "AK", "SK", "teamdash/")       # what the bucket knows

    def hold(self):
        self._go.clear()

    def release(self):
        self._go.set()

    def close(self):
        self.release()
        self.srv.shutdown()
        self.srv.server_close()


def http_get(url, key=KEY):
    """(status, headers, body) without following a redirect."""
    u = urllib.parse.urlsplit(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
    try:
        c.request("GET", u.path + ("?" + u.query if u.query else ""), headers={"X-Team-Key": key})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        c.close()


def http_post(url, body, key=KEY):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"X-Team-Key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.telem = os.path.join(self.tmp, "telemetry")
        os.makedirs(self.telem)
        self.hub = Hub(KEY, os.path.join(self.tmp, "hub"))
        self.srv = serve(self.hub, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.s3 = FakeS3()
        self.srv.teams.bucket = self.s3.bucket
        self.now = [time.time()]
        self._pause, ibtsync.LAP_PAUSE_S = ibtsync.LAP_PAUSE_S, 0

    def tearDown(self):
        ibtsync.LAP_PAUSE_S = self._pause
        self.s3.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def uploader(self, key=KEY, **kw):
        kw = {"folder": self.telem, "rate": 0, "state_path": os.path.join(self.tmp, "state", "ibt.json"),
              "work": os.path.join(self.tmp, "work"), "cut": ibtsync.cut, "settle_s": 0, "stale_s": 0,
              "since": 0, "clock": lambda: self.now[0], **kw}
        up = ibtsync.IbtUploader(self.url, key, **kw)
        up.gate(False, False)
        return up

    def recording(self, name=NAME, closed=True, **kw):
        rows, truth = ibtfile.drive(**kw)
        return ibtfile.write(os.path.join(self.telem, name), rows, closed=closed), truth

    def state(self, name=NAME):
        with open(os.path.join(self.tmp, "state", "ibt.json"), encoding="utf-8") as f:
            return json.load(f)["files"].get(name)


class EndToEnd(Base):
    def test_a_recording_s_laps_reach_the_hub_and_the_file_the_bucket(self):
        path, _ = self.recording(laps=4, off={3: 2.0})
        with open(path, "rb") as f:
            raw = f.read()
        fid = hashlib.sha256(raw).hexdigest()[:16]
        up = self.uploader()
        self.assertEqual(up.scan(), 1)
        laps = self.hub.laps.list()
        self.assertEqual(sorted(lap["lap"] for lap in laps), [2, 4, 5])      # lap 3 was off the track: not sent
        self.assertEqual({lap["ibt"] for lap in laps}, {fid})
        self.assertEqual({lap["file"] for lap in laps}, {NAME})
        [e] = self.hub.ibt.list()
        self.assertEqual((e["id"], e["name"], e["driver"], e["track_path"]), (fid, NAME, "Bas Tester", "virginia 2022 full"))
        self.assertTrue(e["uploaded"])
        self.assertEqual(sorted(e["laps"]), sorted(lap["id"] for lap in laps))
        self.assertTrue(e["key"].startswith("teamdash/team-1/virginia-2022-full/2026-12-23/123456-1798018180-"))
        self.assertEqual(gzip.decompress(self.s3.objects[e["key"]]), raw)      # the file as it is, gzipped
        said = " | ".join(up.notices())
        self.assertIn("3 laps of", said)
        self.assertIn("in the bucket", said)
        self.assertEqual(up.scan(), 0)                                         # once
        self.assertEqual(self.uploader().scan(), 0)                            # after a restart too
        self.assertEqual(len(self.s3.puts), 1)
        self.assertTrue(os.path.exists(path))                                  # the file stays where it is
        self.assertEqual(os.listdir(os.path.join(self.tmp, "work")), [])
        # the page: the list, and a download through a link the hub signs
        status, _, body = http_get(self.url + "/api/ibt")
        listed = json.loads(body)
        self.assertEqual((status, listed["bucket"], [f["id"] for f in listed["files"]]), (200, True, [fid]))
        status, headers, _ = http_get(f"{self.url}/api/ibt/{fid}/download")
        self.assertEqual(status, 302)
        loc = headers["Location"]
        self.assertTrue(loc.startswith(f"{self.s3.url}/team-bucket/teamdash/team-1/virginia-2022-full/"))
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).query))
        self.assertEqual(q["response-content-disposition"], f'attachment; filename="{NAME}.gz"')
        self.assertEqual(q["X-Amz-Expires"], "300")

    def test_a_lap_already_added_by_hand_is_still_one_lap(self):
        path, _ = self.recording(laps=2)
        _, page_laps = ibt.read(path)                    # as the page reads them: no file id
        for lap in page_laps:
            self.assertEqual(http_post(self.url + "/api/laps", {"lap": lap})[0], 200)
        self.uploader().scan()
        self.assertEqual(sorted(lap["lap"] for lap in self.hub.laps.list()), [2, 3])
        self.assertEqual(len(self.s3.puts), 1)

    def test_the_cut_in_a_process_of_its_own(self):
        path, _ = self.recording(laps=2)
        out = os.path.join(self.tmp, "cut")
        meta = ibtsync.cut_in_child(path, out)
        with open(path, "rb") as f:
            raw = f.read()
        self.assertEqual((meta["id"], meta["laps"], meta["raw_size"]), (hashlib.sha256(raw).hexdigest()[:16], 2, len(raw)))
        with gzip.open(os.path.join(out, "file.ibt.gz")) as f:
            self.assertEqual(f.read(), raw)
        with open(os.path.join(out, "laps.json"), encoding="utf-8") as f:
            laps = json.load(f)
        self.assertEqual([lap["ibt"] for lap in laps], [meta["id"]] * 2)
        validate(laps[0])
        with self.assertRaisesRegex(RuntimeError, "cutting it failed"):
            ibtsync.cut_in_child(os.path.join(self.tmp, "no such.ibt"), os.path.join(self.tmp, "cut2"))
        self.uploader(cut=ibtsync.cut_in_child).scan()
        self.assertEqual(len(self.hub.laps.list()), 2)


class Setups(Base):
    """Each lap comes with the setup it was driven on (ibtcar.py); what was sent before that is completed."""

    def rigs(self):
        return {s["lap"]: (s.get("setup_name"), (s.get("dc") or {}).get("bias")) for s in self.hub.laps.list()}

    def as_before(self):
        """The same file, sent by an agent and to a hub from before setups: done, its laps without one."""
        path, _ = self.recording(laps=3)
        with mock.patch.object(ibtcar, "add", lambda path, laps: laps):
            self.assertEqual(self.uploader().scan(), 1)
        self.assertEqual(self.rigs(), {2: (None, None), 3: (None, None), 4: (None, None)})
        p = os.path.join(self.tmp, "state", "ibt.json")
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
        del st["files"][NAME]["rig_v"]
        with open(p, "w", encoding="utf-8") as f:
            json.dump(st, f)
        return path

    def test_a_lap_has_its_setup(self):
        self.recording(laps=3, bias={3: 48.5})
        up = self.uploader()
        up.scan()
        self.assertEqual(self.rigs(), {2: ("practice_base", 50.0), 3: ("practice_base", 48.5), 4: ("practice_base", 50.0)})
        self.assertEqual(len({s["setup_id"] for s in self.hub.laps.list()}), 1)
        self.assertEqual(up.scan(), 0)

    def test_what_was_sent_before_is_completed_once_and_not_uploaded_again(self):
        self.as_before()
        gone = next(s["id"] for s in self.hub.laps.list() if s["lap"] == 3)
        self.hub.laps.delete(gone)
        up = self.uploader()
        self.assertEqual(up.scan(), 1)
        self.assertEqual(self.rigs(), {2: ("practice_base", 50.0), 4: ("practice_base", 50.0)})       # a deleted lap stays deleted
        self.assertIn(f"the setup of 2 laps of {NAME}", " ".join(up.notices()))
        self.assertEqual(len(self.s3.puts), 1)
        self.assertEqual((up.scan(), self.uploader().scan()), (0, 0))

    def test_completing_waits_while_you_drive(self):
        self.as_before()
        up = self.uploader()
        up.gate(True, False)
        self.assertEqual(up.scan(), 0)
        up.gate(False, False)
        self.assertEqual(up.scan(), 1)
        self.assertEqual(self.rigs()[2], ("practice_base", 50.0))

    def test_a_hub_from_before_gets_the_laps_and_later_their_setup(self):
        self.recording(laps=2)
        up, real = self.uploader(), ibtsync.IbtUploader._hub

        def old_hub(self, path, body):                    # drops what it doesn't know, and has no /api/laps/rig
            if path == "/api/laps/rig":
                return 404, {"error": "not found"}, 0
            if "lap" in body:
                body = {"lap": {k: v for k, v in body["lap"].items() if k != "rig"}}
            return real(self, path, body)
        with mock.patch.object(ibtsync.IbtUploader, "_hub", old_hub):
            self.assertEqual(up.scan(), 1)
            self.assertTrue(self.state()["done"])           # laps and file are there
            self.assertEqual(up.scan(), 1)                  # asks once more, then waits
            self.assertEqual(up.scan(), 0)
        self.assertEqual(self.rigs(), {2: (None, None), 3: (None, None)})
        self.now[0] += ibtsync.OLD_HUB_S + 1                # the hub was updated meanwhile
        self.assertEqual(up.scan(), 1)
        self.assertEqual(self.rigs(), {2: ("practice_base", 50.0), 3: ("practice_base", 50.0)})
        self.assertEqual((up.scan(), len(self.s3.puts)), (0, 1))

    def driven(self):
        """{lap: (the version the hub has, is its driving data there?)}"""
        return {s["lap"]: (s["rig_v"], bool(s.get("drive"))) for s in self.hub.laps.list()}

    def test_a_hub_that_knew_only_the_setup_gets_the_driving_later(self):
        """The first hub with setups kept a newer agent's as the newer version, without what it didn't know."""
        rows, _ = ibtfile.drive(laps=3, car={"K": 50.0, "B": 1.1, "push": 9.0, "slip": 1.2})
        ibtfile.write(os.path.join(self.telem, NAME), rows)
        up, real, sent = self.uploader(), ibtsync.IbtUploader._hub, []

        def first_hub(self, path, body):
            sent.append(path)
            lap = body.get("lap") if path == "/api/laps" else None
            strip = lambda rig: {k: v for k, v in rig.items() if k not in ("ch", "geo", "heights", "abs_share", "tyres")}
            if lap:
                body = {"lap": {**lap, "rig": strip(lap["rig"])}}
            elif "rig" in body:
                body = {**body, "rig": strip(body["rig"])}
            code, answer, n = real(self, path, body)
            return code, {k: v for k, v in answer.items() if k != "rig_v"}, n
        with mock.patch.object(ibtsync.IbtUploader, "_hub", first_hub):
            self.assertEqual(up.scan(), 1)
            self.assertEqual((self.state()["done"], self.state()["rig_v"], self.driven()), (True, 1, {n: (2, False) for n in (2, 3, 4)}))
            sent.clear()
            self.assertEqual((up.scan(), up.scan()), (1, 0))                 # asks with one lap, then waits
            self.assertEqual(sent, ["/api/laps/rig"])
        self.now[0] += ibtsync.OLD_HUB_S + 1                                 # the hub was updated meanwhile
        self.assertEqual(up.scan(), 1)
        self.assertEqual(self.driven(), {n: (2, True) for n in (2, 3, 4)})
        self.assertEqual((self.state()["rig_v"], up.scan(), len(self.s3.puts)), (2, 0, 1))

    def test_a_file_without_a_setup_and_one_that_can_t_be_read(self):
        rows, _ = ibtfile.drive(laps=2)
        ibtfile.write(os.path.join(self.telem, NAME), rows, yaml_text=ibtfile.yaml(garage=""))
        up = self.uploader()
        up.scan()
        self.assertEqual(self.rigs(), {2: (None, None), 3: (None, None)})
        self.assertEqual(up.scan(), 0)
        self.recording("b.ibt", laps=3)
        with mock.patch.object(ibtcar, "add", side_effect=RuntimeError("no")):
            self.assertEqual(up.scan(), 1)
        self.assertEqual(sorted(self.rigs()), [2, 3, 4])      # the laps came all the same


class Gate(Base):
    def test_nothing_while_in_the_car_or_while_a_race_runs(self):
        self.recording(laps=2)
        up = self.uploader()
        up.gate(True, False)                     # in the car
        self.assertEqual(up.scan(), 0)
        up.gate(False, True)                     # a race session: wait for the flag
        self.assertEqual(up.scan(), 0)
        self.assertEqual((self.hub.laps.list(), self.s3.puts), ([], []))
        up.gate(False, False)
        self.assertEqual(up.scan(), 1)
        self.assertEqual(len(self.s3.puts), 1)

    def test_the_gate_starts_closed(self):
        self.recording(laps=1)
        up = ibtsync.IbtUploader(self.url, KEY, folder=self.telem, state_path=os.path.join(self.tmp, "s.json"),
                                 work=os.path.join(self.tmp, "w"), cut=ibtsync.cut, settle_s=0, stale_s=0, since=0)
        self.assertEqual(up.scan(), 0)           # until the agent's loop says where you are

    def test_an_upload_the_gate_stops_starts_over_later(self):
        path, _ = self.recording(laps=3)
        with open(path, "ab") as f:               # 3 MB that don't compress, after the records
            f.write(os.urandom(3_000_000))
        up = self.uploader(rate=1_000_000)       # the laps in a moment, the file in ~3 s
        t = threading.Thread(target=up.scan)
        t.start()
        self.assertTrue(self.s3.started.wait(10))
        time.sleep(0.3)
        up.gate(True, False)                     # back in the car
        t.join(5)
        self.assertFalse(t.is_alive())
        st = self.state()
        self.assertTrue(st["laps_done"])
        self.assertFalse(st.get("uploaded"))
        self.assertEqual(self.s3.puts, [])       # nothing half-stored
        sent = st["laps_sent"]
        up.gate(False, False)
        up.rate = 0
        self.assertEqual(up.scan(), 1)
        self.assertTrue(self.state()["uploaded"])
        self.assertEqual((self.state()["laps_sent"], len(self.hub.laps.list())), (sent, 3))


class Files(Base):
    def test_only_recordings_from_the_first_start_on(self):
        path, _ = self.recording(laps=1)
        old = self.now[0] - 86400
        os.utime(path, (old, old))
        up = self.uploader(since=self.now[0] - 3600)
        self.assertEqual(up.scan(), 0)
        self.assertEqual(self.uploader(since=old - 60).scan(), 1)       # --ibt-since: older ones too

    def test_since_is_kept_from_the_first_start(self):
        up = ibtsync.IbtUploader(self.url, KEY, folder=self.telem, state_path=os.path.join(self.tmp, "s.json"),
                                 work=os.path.join(self.tmp, "w"), clock=lambda: 1000.0).start()
        up.stop()
        again = ibtsync.IbtUploader(self.url, KEY, folder=self.telem, state_path=os.path.join(self.tmp, "s.json"),
                                    work=os.path.join(self.tmp, "w"), clock=lambda: 5000.0)
        self.assertEqual(again.state["since"], 1000.0)

    def test_a_file_iracing_hasn_t_closed_waits(self):
        self.recording(laps=2, closed=False)
        up = self.uploader(stale_s=900)
        self.assertEqual(up.scan(), 0)
        self.now[0] += 901                       # iRacing crashed: it never will
        self.assertEqual(up.scan(), 1)
        self.assertEqual(len(self.hub.laps.list()), 2)

    def test_a_file_that_still_changes_waits(self):
        path, _ = self.recording(laps=1)
        up = self.uploader(settle_s=30)
        self.assertEqual(up.scan(), 0)
        self.now[0] += 20
        with open(path, "ab") as f:
            f.write(b"\0" * 1024)
        self.assertEqual(up.scan(), 0)
        self.now[0] += 31
        self.assertEqual(up.scan(), 1)

    def test_what_isn_t_an_ibt_is_left_alone(self):
        with open(os.path.join(self.telem, "junk.ibt"), "wb") as f:
            f.write(b"not telemetry" * 100)
        with open(os.path.join(self.telem, "notes.txt"), "w") as f:
            f.write("hello")
        up = self.uploader()
        self.assertEqual(up.scan(), 1)
        self.assertIn("junk.ibt isn't sent: not an iRacing telemetry file", " ".join(up.notices()))
        self.assertTrue(self.state("junk.ibt")["skip"])
        self.assertEqual(up.scan(), 0)
        self.assertEqual((self.hub.laps.list(), self.s3.puts, self.hub.ibt.list()), ([], [], []))

    def test_no_folder_is_said_once(self):
        up = self.uploader(folder=os.path.join(self.tmp, "nowhere"))
        up.scan()
        up.scan()
        self.assertEqual(len([n for n in up.notices() if "no telemetry folder" in n]), 1)


class WhenSomethingFails(Base):
    def test_a_hub_without_a_bucket_gets_the_laps_then_the_file(self):
        self.srv.teams.bucket = None
        self.recording(laps=2)
        up = self.uploader()
        up.scan()
        self.assertEqual(len(self.hub.laps.list()), 2)
        self.assertIn("no bucket", " ".join(up.notices()))
        self.assertFalse(self.state().get("uploaded"))
        self.assertEqual(up.scan(), 0)                      # asks again in an hour
        self.srv.teams.bucket = self.s3.bucket
        self.now[0] += 3601
        self.assertEqual(up.scan(), 1)
        self.assertTrue(self.state()["done"])
        self.assertEqual((len(self.s3.puts), len(self.hub.laps.list())), (1, 2))

    def test_a_bucket_that_refuses_is_tried_again_later(self):
        self.srv.teams.bucket = s3.Bucket(self.s3.url, "de", "team-bucket", "AK", "wrong", "teamdash/")
        self.recording(laps=1)
        up = self.uploader()
        up.scan()
        said = " ".join(up.notices())
        self.assertIn("the bucket answered 403", said)
        self.assertIn("trying again later", said)
        self.assertEqual((self.state()["tries"], self.state()["next_try"]), (1, self.now[0] + 60))
        self.srv.teams.bucket = self.s3.bucket
        self.assertEqual(up.scan(), 0)                      # not yet
        self.now[0] += 61
        self.assertEqual(up.scan(), 1)
        self.assertTrue(self.state()["done"])

    def test_a_key_the_hub_refuses(self):
        self.recording(laps=1)
        up = self.uploader(key="not-a-key")
        up.scan()
        self.assertIn("refuses this agent's key", " ".join(up.notices()))
        self.assertEqual(self.hub.laps.list(), [])

    def test_a_hub_full_of_laps_still_gets_the_file(self):
        self.hub.laps.MAX_LAPS = 1
        hand = make_lap(driver="Jim")                        # added by hand: never pruned
        self.hub.laps.add(hand)
        self.recording(laps=2)
        up = self.uploader()
        up.scan()
        self.assertIn("full of laps", " ".join(up.notices()))
        self.assertEqual(len(self.hub.laps.list()), 1)
        self.assertTrue(self.state()["done"])
        self.assertEqual(len(self.s3.puts), 1)

    def test_a_hub_that_doesn_t_answer(self):
        self.recording(laps=1)
        up = ibtsync.IbtUploader("http://127.0.0.1:9", KEY, folder=self.telem, rate=0, since=0, settle_s=0, stale_s=0,
                                 state_path=os.path.join(self.tmp, "state", "ibt.json"), work=os.path.join(self.tmp, "w"),
                                 cut=ibtsync.cut, clock=lambda: self.now[0])
        up.gate(False, False)
        up.scan()
        self.assertIn("trying again later", " ".join(up.notices()))
        self.assertEqual(self.state()["tries"], 1)


class Throttle(unittest.TestCase):
    def test_the_rate_holds(self):
        body = ibtsync._Throttled(io.BytesIO(b"x" * 1_000_000), 2_000_000, lambda: True, time.sleep)
        t0 = time.monotonic()
        n = 0
        while True:
            b = body.read(8192)
            if not b:
                break
            n += len(b)
        dt = time.monotonic() - t0
        self.assertEqual(n, 1_000_000)
        self.assertGreater(dt, 0.45)             # 1 MB at 2 MB/s
        self.assertLess(dt, 0.75)

    def test_the_gate_stops_it_at_once(self):
        go = iter([True, True, False])
        body = ibtsync._Throttled(io.BytesIO(b"x" * 1_000_000), 0, lambda: next(go), time.sleep)
        body.read()
        body.read()
        with self.assertRaises(ibtsync.Paused):
            body.read()


class HubSide(Base):
    def describe(self, raw=b"telemetry", **kw):
        sha = hashlib.sha256(raw).hexdigest()
        return {"id": sha[:16], "sha256": sha, "name": "a.ibt", "size": 1000, "raw_size": 3000, "driver": "Bas",
                "driver_id": 77, "track": "Spa", "track_path": "Spa 2024 (Up)", "start": 1798018180,
                "session_types": ["Practice"], **kw}

    def test_announce_upload_done(self):
        d = self.describe()
        status, a = http_post(self.url + "/api/ibt", d)
        self.assertEqual(status, 200)
        self.assertEqual(a["key"], f"teamdash/team-1/spa-2024-up/2026-12-23/77-1798018180-{d['sha256'][:8]}.ibt.gz")
        self.assertIn("X-Amz-Signature=", a["url"])
        self.assertEqual(http_post(self.url + "/api/ibt", d)[1]["key"], a["key"])       # not there yet: a new link
        self.assertEqual(http_get(f"{self.url}/api/ibt/{a['id']}/download")[0], 404)     # not in the bucket yet
        self.assertEqual(http_post(f"{self.url}/api/ibt/{a['id']}/done", {"etag": '"x"'}), (200, {"ok": True}))
        self.assertEqual(http_post(self.url + "/api/ibt", d)[1], {"id": a["id"], "have": True})
        self.assertEqual(http_post(f"{self.url}/api/ibt/0123456789abcdef/done", {})[0], 404)

    def test_what_the_hub_refuses(self):
        for bad in ({"sha256": "nope"}, {"id": "0000000000000000"}, {"name": "../a.ibt"}, {"name": "a.txt"},
                    {"size": None}, {"size": 0}, {"driver_id": "77"}, {"laps": ["xyz"]}, {"session_types": "Race"}):
            status, a = http_post(self.url + "/api/ibt", self.describe(**bad))
            self.assertEqual(status, 400, bad)
        self.assertEqual(self.hub.ibt.list(), [])

    def test_another_team_sees_none_of_it(self):
        _, a = http_post(self.url + "/api/ibt", self.describe())
        http_post(f"{self.url}/api/ibt/{a['id']}/done", {})
        acc = self.srv.teams.accounts
        other = acc.new_key(acc.create_team("Other Racing"))
        self.assertEqual(json.loads(http_get(self.url + "/api/ibt", key=other)[2])["files"], [])
        self.assertEqual(http_get(f"{self.url}/api/ibt/{a['id']}/download", key=other)[0], 404)
        self.assertEqual(http_post(f"{self.url}/api/ibt/{a['id']}/done", {}, key=other)[0], 404)
        self.assertEqual(http_get(self.url + "/api/ibt", key="wrong")[0], 401)

    def test_without_a_bucket(self):
        _, a = http_post(self.url + "/api/ibt", self.describe())
        http_post(f"{self.url}/api/ibt/{a['id']}/done", {})
        self.srv.teams.bucket = None
        self.assertEqual(http_post(self.url + "/api/ibt", self.describe(b"other"))[0], 503)
        self.assertEqual(http_get(f"{self.url}/api/ibt/{a['id']}/download")[0], 503)
        self.assertFalse(json.loads(http_get(self.url + "/api/ibt")[2])["bucket"])

    def test_the_list_survives_a_restart(self):
        _, a = http_post(self.url + "/api/ibt", self.describe())
        http_post(f"{self.url}/api/ibt/{a['id']}/done", {})
        again = Hub(KEY, os.path.join(self.tmp, "hub"))
        self.assertEqual([e["id"] for e in again.ibt.list()], [a["id"]])
        self.assertTrue(again.ibt.get(a["id"])["uploaded"])
        again.close()


class Pruning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = LapStore(self.tmp)
        self.store.MAX_LAPS, self.store.KEEP_BEST = 10, 2

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lap(self, n, driver="Bas", extra=0.0, ibt_id="0123456789abcdef"):
        lap = make_lap(lap=n, driver=driver, t_start=100.0 + n * 100)
        lap["lap_time"] = round(lap["ch"]["t"][-1] + extra, 3)
        if ibt_id:
            lap["ibt"] = ibt_id
        return lap

    def test_an_agent_s_lap_makes_room_and_the_best_and_the_hand_laps_stay(self):
        hand = [self.store.add(self.lap(n, driver="Jim", ibt_id=None), now=n)[0] for n in (1, 2)]
        ids = [self.store.add(self.lap(n, extra=0.9 - n * 0.1), now=10 + n)[0] for n in range(1, 9)]  # 8 is the fastest
        self.assertEqual(len(self.store.list()), 10)
        new, added = self.store.add(self.lap(9, extra=0.5), now=100)
        self.assertTrue(added)
        left = {s["id"] for s in self.store.list()}
        self.assertTrue(set(hand) <= left)                    # added by hand: they stay
        self.assertTrue({ids[6], ids[7]} <= left)             # Bas's two fastest stay
        self.assertNotIn(ids[0], left)                        # the oldest of the rest went
        self.assertIn(new, left)
        self.assertLessEqual(len(left), 10)

    def test_full_of_laps_added_by_hand(self):
        for n in range(1, 11):
            self.store.add(self.lap(n, driver="Jim", ibt_id=None))
        with self.assertRaises(OverflowError):
            self.store.add(self.lap(11))
        with self.assertRaises(OverflowError):
            self.store.add(self.lap(12, ibt_id=None))

    def test_a_file_id_is_16_hex_digits(self):
        with self.assertRaisesRegex(ValueError, "ibt"):
            validate(self.lap(1, ibt_id="../../etc"))


class TelemetryUnaffected(Base):
    """While the uploader cuts a file and its upload hangs, the agents' telemetry gets through as
    always: every lap and stop on the hub, no tick slower than the agent's 10 Hz allows."""

    def test_the_race_carries_on(self):
        self.recording(laps=12)
        self.s3.hold()                                   # the bucket takes the file, then doesn't answer
        up = self.uploader(cut=ibtsync.cut_in_child, scan_s=0.05).start()
        race = S.TeamRace(blink=False)
        agents = [(TeamAgent(name), S.View(race, uid), HubClient(self.url, KEY)) for uid, name in S.DRIVERS]
        # the race as fast as it goes, while the file is cut (another process), its laps posted and
        # its upload begun (and stuck), and a moment after that
        slowest, began, give_up = 0.0, None, time.monotonic() + 30
        while (began is None or time.monotonic() < began + 0.5) and time.monotonic() < give_up:
            race.step(0.1)
            t0 = time.perf_counter()
            for agent, view, client in agents:
                client.send(agent.tick(view, race.t))
            slowest = max(slowest, time.perf_counter() - t0)
            if began is None and self.s3.started.is_set():
                began = time.monotonic()
        self.assertIsNotNone(began, "the upload never began")
        self.assertEqual(len(self.hub.laps.list()), 12)  # the file's laps came in during the race
        for _, _, client in agents:
            self.assertTrue(client.drain(10))
        self.assertFalse(up.state["files"][NAME].get("uploaded"))       # still stuck in the bucket
        self.assertLess(slowest, 0.1)
        car = self.hub.state()["cars"][0]
        laps = {lap["lap"] for lap in car["laps"]}
        truth = {lap for lap in race.truth_laps if lap >= 1}
        if race.t - race.team.cross_t < 2.0:             # the agent sends a lap ~1 s after its line:
            truth.discard(race.team.lc)                  # one the race stopped right after isn't due
        self.assertTrue(truth and truth <= laps, (sorted(truth), sorted(laps)))
        self.s3.release()
        for _ in range(100):
            if (self.state() or {}).get("done"):
                break
            time.sleep(0.1)
        up.stop()
        self.assertTrue(self.state()["done"])
        for _, _, client in agents:
            client.close()


if __name__ == "__main__":
    unittest.main()
