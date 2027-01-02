"""The practice overlay: what it says in the car and when (livecoach.py), and where that comes from and goes to
(overlay.py). Made-up laps driven again at 60 frames a second; no iRacing, Windows or screen needed."""
import contextlib
import copy
import errno
import io
import json
import math
import os
import random
import re
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
import urllib.request
import wave
import zlib
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import irsdk                                 # noqa: E402

import coach                                 # noqa: E402
import ibt                                   # noqa: E402
import livecoach                             # noqa: E402
import olap                                  # noqa: E402
import overlay                               # noqa: E402
from hub import OVERLAY_S, Hub, Teams, serve # noqa: E402
from laps import STEP                        # noqa: E402
from livecoach import BRAKE, FILE, THROTTLE, Frame, LiveCoach, Plan, tip      # noqa: E402
from overlay import play                     # noqa: E402
from tests import fakesim, ibtfile           # noqa: E402
from tests.olapfile import lap_file          # noqa: E402
from tests.test_coach import CAR, TRACK, drive              # noqa: E402
from tests.test_hub import Browser           # noqa: E402
from tests.test_laps import make_lap                        # noqa: E402

FRAME = 1 / 60
T0 = 50.0                                    # the session time at which the driving starts
JIM, BAS = drive("Jim", True), drive("Bas Tester", False, seed=2)       # corner 1: Jim brakes 12 m sooner, full throttle 20 m later
ADVICE = coach.analyze(JIM, BAS)


def against_bas(*todo, **mine):
    """Jim's plan against Bas; todo: what the Coach says first in corner 1 and 2; mine: Jim's own numbers in corner 2."""
    a = copy.deepcopy(ADVICE)
    a["corners"][1]["mine"].update(mine)
    for c, text in zip(a["corners"], todo):
        c["todo"] = [text] if text else []
    return Plan("advice", a, BAS[0], "Bas Tester")


BRAKE_LATER = "brake 12 m later"


def shaped(points, full, length=2000.0, **lap):
    """A lap from its speeds: [(metres, km/h)], straight lines between them; on the brake wherever it slows down, back at full
    throttle at the metres in full, one for each corner."""
    ch, t, prev = {k: [] for k in ("t", "v", "thr", "brk")}, 0.0, None
    slow = [(a[0], b[0], x) for (a, b), x in zip([(a, b) for a, b in zip(points, points[1:]) if b[1] < a[1]], full)]
    for i in range(int(length // STEP) + 1):
        d = i * STEP
        k = next(k for k in range(1, len(points)) if d <= points[k][0])
        (d0, v0), (d1, v1) = points[k - 1:k + 1]
        v = v0 + (v1 - v0) * (d - d0) / (d1 - d0)
        t += STEP / ((v + prev) / 7.2) if prev else 0.0
        prev = v
        for c, x in (("t", t), ("v", v), ("thr", 0 if any(a <= d < x for a, _, x in slow) else 100),
                     ("brk", 80 if any(a <= d < b for a, b, _ in slow) else 0)):
            ch[c].append(x)
    return {**make_lap(), "id": "shaped", "driver": "Bas Tester", "lap_time": round(t, 3), "track_len_m": length, "ch": ch, **lap}


def rolled(lap, metres):
    """The same lap on a track whose line is so many metres further on."""
    ch, s = lap["ch"], round(metres / STEP)
    n = len(ch["t"]) - 1
    dt = [b - a for a, b in zip(ch["t"], ch["t"][1:])]
    out = {k: [ch[k][(i + s) % n] for i in range(n + 1)] for k in ("v", "thr", "brk")}
    out["t"] = [0.0]
    for i in range(n):
        out["t"].append(out["t"][-1] + dt[(i + s) % n])
    return {**lap, "ch": out}


def follow(live, frames):
    """What happened, [(time, metres, what, details)], and what was shown, [(time, metres, view)]."""
    events, views = [], []
    for f in frames:
        events += [(f.t, f.d, what, x) for what, x in live.update(f)]
        views.append((f.t, f.d, live.view))
    return events, views


def changed(frames, change):
    """Frames with something else going on: change(frame) is the frame instead, or None to leave it out."""
    return [g for g in map(change, frames) if g is not None]


def put(frames, at, to):
    """At `at` metres iRacing puts the car at `to` metres, with the speed it had there (Active Reset)."""
    frames = list(frames)
    i = next(i for i, f in enumerate(frames) if f.d >= at)
    j = next(j for j, f in enumerate(frames) if f.d >= to)
    dt = frames[i].t - frames[j].t
    return frames[:i] + [f._replace(t=f.t + dt) for f in frames[j:]]


def at(lap, metres):
    """Seconds after the line."""
    return lap["ch"]["t"][round(metres / STEP)]


def beeps(events):
    return [(t, x) for t, _, what, x in events if what == "beep"]


def results(events):
    return [x for _, _, what, x in events if what == "result"]


def about(text, want):
    """The same words, every number within 2: a pedal that's down at once is seen a point of the 2 m grid sooner or later."""
    num = re.compile(r"\d+")
    a, b = (list(map(int, num.findall(x))) for x in (text, want))
    return num.sub("#", text) == num.sub("#", want) and all(abs(x - y) <= 2 for x, y in zip(a, b))


def texts(views):
    """What was read in the window, one after the other."""
    out = []
    for _, _, v in views:
        now = (v["over"], v["text"]) if v.get("text") else None
        if now and (not out or out[-1] != now):
            out.append(now)
    return out


class Words(unittest.TestCase):
    """The Coach page's instructions, short enough to read at speed."""
    SAME = {"brake": 200, "peak": 80.0, "apex": 240, "apex_v": 100.0, "full": 250}      # points of the 2 m grid, as coach.analyze has them

    def corner(self, mine, ref=None, entry=0.2, exit_=0.1):
        m, r = {**self.SAME, **mine}, {**self.SAME, **(ref or {})}
        d = lambda i: None if i is None else round(i * STEP)
        side = lambda f: {"brake_d": d(f["brake"]), "peak": round(f["peak"]), "apex_d": d(f["apex"]), "apex_v": round(f["apex_v"], 1),
                          "full_d": d(f["full"])}
        return {"n": 3, "apex_d": 480, "mine": side(m), "ref": side(r), "todo": coach._todo(m, r, entry, exit_)}

    def test_every_instruction(self):
        for mine, ref, exit_, text, pedal, cue, point in (
                ({"brake": 194}, {}, 0.1, "Brake 12 m later", "brk", BRAKE, 400),
                ({"brake": 206}, {}, 0.1, "Brake 12 m earlier", "brk", BRAKE, 400),
                ({"brake": 170}, {}, 0.1, "Brake much later", "brk", BRAKE, 400),
                ({"brake": 230}, {}, 0.1, "Brake much earlier", "brk", BRAKE, 400),
                ({"peak": 60.0}, {}, 0.1, "Brake harder: 80 %, not 60", "brk", BRAKE, 400),
                ({}, {"brake": None, "peak": 0.0}, 0.1, "Only lift, don't brake", "brk", None, None),
                ({"brake": None, "peak": 0.0}, {}, 0.1, "Brake here, about 80 %", "brk", BRAKE, 400),
                ({"apex_v": 96.0}, {}, 0.1, "Carry more speed: 100 km/h, not 96", "brk", BRAKE, 400),
                ({"apex_v": 104.0}, {}, 0.3, "Slow down more: 100 km/h, not 104", "brk", BRAKE, 400),
                ({"full": 260}, {}, 0.3, "Full throttle 20 m sooner", "thr", THROTTLE, 500),
                ({"full": 240}, {}, 0.3, "Full throttle 20 m later", "thr", THROTTLE, 500),
                ({"full": None}, {}, 0.3, "Full throttle before the next corner", "thr", THROTTLE, 500)):
            with self.subTest(text):
                t = tip(self.corner(mine, ref, exit_=exit_))
                self.assertEqual((t.text, t.pedal, t.cue, t.at), (text, pedal, cue, point))

    def test_no_instruction_falls_through_to_the_pages_long_words(self):
        rnd = random.Random(7)
        some = lambda lo, hi: None if rnd.random() < 0.15 else rnd.randint(lo, hi)
        seen = set()
        for _ in range(3000):
            sides = []
            for _ in "mr":
                b = some(150, 235)
                sides.append({"brake": b, "peak": 0.0 if b is None else rnd.uniform(20, 100), "apex_v": rnd.uniform(60, 180), "full": some(241, 320)})
            c = self.corner(*sides, entry=rnd.uniform(-0.2, 0.5), exit_=rnd.uniform(-0.2, 0.5))
            t = tip(c)
            self.assertEqual(t is None, not c["todo"])
            if t:
                seen.add(t.text.split(" ")[0])
                self.assertLessEqual(len(t.text), 36, t.text)
                self.assertNotRegex(t.text, "slowest|instead|after the line|the other|then|try")      # the page's words
                self.assertEqual(t.at is None, t.cue is None)
                self.assertTrue(t.did({"brake": 200, "peak": 77.0, "apex_v": 99.0, "full": None}))
        self.assertEqual(seen, {"Brake", "Only", "Carry", "Slow", "Full"})

    def test_an_instruction_of_a_newer_hub_is_shown_as_it_is(self):
        c = {**self.corner({}), "todo": ["use second gear"]}
        self.assertEqual(tip(c).text, "Use second gear")
        self.assertIsNone(tip({**c, "todo": []}))

    def test_what_was_done(self):
        did = tip(self.corner({"brake": 194})).did
        f = {"brake": 194, "peak": 77.4, "apex_v": 99.0, "full": 250}
        self.assertEqual([did({**f, "brake": b}) for b in (194, 196, 200, 190, None)],
                         ["Braked as usual", "Braked as usual", "Braked 12 m later", "Braked 8 m earlier", "Didn't brake"])
        self.assertEqual(tip(self.corner({"peak": 60.0})).did(f), "Braked 77 %, usually 60")
        self.assertEqual(tip(self.corner({"apex_v": 96.0})).did(f), "99 km/h, usually 96")
        did = tip(self.corner({"full": 260}, exit_=0.3)).did
        self.assertEqual([did({**f, "full": x}) for x in (250, 259, 270, None)],
                         ["Full throttle 20 m sooner", "Full throttle as usual", "Full throttle 20 m later", "No full throttle"])
        did = tip(self.corner({}, {"brake": None, "peak": 0.0})).did
        self.assertEqual([did({**f, "brake": b}) for b in (None, 200)], ["Only lifted", "Braked as usual"])

    def test_a_lap_time_never_has_sixty_seconds(self):
        self.assertEqual([livecoach._clock(s) for s in (59.996, 119.994, 83.456)], ["1:00.00", "1:59.99", "1:23.46"])


class Moments(unittest.TestCase):
    """Jim drives Bas's best lap to the metre: everything has to come exactly when it should."""

    def test_before_the_corner_at_its_braking_point_and_after_it(self):
        live = LiveCoach(against_bas(BRAKE_LATER))
        events, views = follow(live, play([BAS[0]], T0))
        point = T0 + at(BAS[0], 400)
        heard = beeps(events)
        self.assertEqual([x for _, x in heard], ["tick", "tick", "brake"])
        for (t, _), before in zip(heard, (1.0, 0.5, 0.08)):
            self.assertAlmostEqual(point - t, before, delta=1.5 * FRAME)
        shown = [(t, d, v) for t, d, v in views if v["over"] == "Corner 1"]
        self.assertAlmostEqual(point - shown[0][0], 5.0, delta=1.5 * FRAME)           # time to read it
        self.assertEqual(shown[0][2]["text"], "Brake 12 m later")
        for t, d, v in shown:
            left = point - t
            if left > 0.08 + FRAME:
                self.assertAlmostEqual(v["bar"], max(0.0, 1 - left / 2.5), delta=0.01)
                self.assertAlmostEqual(v["dist"], 400 - d, delta=1)
                self.assertEqual(v["look"], "near" if left < 1.0 - 0.001 else "", left)
            elif left < 0.08 - FRAME:
                self.assertEqual((v["text"], v["look"], v["bar"]), ("Brake", "now", 1.0))
        self.assertAlmostEqual(shown[-1][0] - point, 0.45 - 0.08, delta=2 * FRAME)    # and off again
        (t, d, _, r), = [e for e in events if e[2] == "result"]
        self.assertAlmostEqual(d, ADVICE["corners"][0]["to_d"], delta=3)              # halfway along the straight
        self.assertAlmostEqual(r["lost"], at(BAS[0], ADVICE["corners"][0]["to_d"]) - ADVICE["corners"][0]["ref"]["time"], delta=0.002)
        self.assertEqual((r["corner"], r["good"], r["counts"]), (1, True, True))
        self.assertTrue(about(r["text"], "Braked 12 m later"), r["text"])
        self.assertAlmostEqual(r["brake_d"], 400, delta=2)
        self.assertEqual(r["over"], f"Corner 1: 0.00 s lost, usually {ADVICE['corners'][0]['loss']:.2f}")
        after = [x for x in views if x[2]["over"].startswith("Corner 1:")]
        self.assertAlmostEqual(after[-1][0] - after[0][0], 4.5, delta=2 * FRAME)
        self.assertTrue(after[0][2]["graph"])

    def test_back_on_the_throttle(self):
        live = LiveCoach(against_bas())                                               # what the Coach really says: the exit costs most
        self.assertIn("get to full throttle 20 m sooner", ADVICE["corners"][0]["todo"][0])
        events, views = follow(live, play([BAS[0]], T0))
        full = T0 + at(BAS[0], 490)
        self.assertEqual([x for _, x in beeps(events)], ["tick", "tick", "throttle"])
        for (t, _), before in zip(beeps(events), (1.0, 0.5, 0.08)):
            self.assertAlmostEqual(full - t, before, delta=1.5 * FRAME)
        t, _, v = next(x for x in views if x[2]["text"])
        self.assertEqual(v["text"], "Full throttle 20 m sooner")
        self.assertAlmostEqual(T0 + at(BAS[0], 400) - t, 5.0, delta=1.5 * FRAME)      # to read before the braking, not in the corner
        self.assertTrue(about(results(events)[0]["text"], "Full throttle 20 m sooner"))
        self.assertAlmostEqual(results(events)[0]["full_d"], 490, delta=2)

    def test_a_corner_right_after_the_line(self):
        jim, bas = ([rolled(x, 300) for x in ls] for ls in (JIM, BAS))               # corner 1 brakes at 100 m now
        a = coach.analyze(jim, bas)
        a["corners"][0]["todo"] = [BRAKE_LATER]
        self.assertEqual(a["corners"][0]["ref"]["brake_d"], 100)
        live = LiveCoach(Plan("advice", a, {**bas[0], "track_len_m": 2006.0}, "Bas Tester"))      # the length as the session info rounds it
        events, views = follow(live, play([bas[0]] * 2, T0))
        point = T0 + bas[0]["lap_time"] + at(bas[0], 100)
        t, d, v = next(x for x in views if x[0] > T0 + 20 and x[2]["text"] == "Brake 12 m later")
        self.assertAlmostEqual(point - t, 5.0, delta=1.5 * FRAME)                     # on the lap before
        self.assertGreater(d, 1500)
        self.assertAlmostEqual(v["dist"], 2000 - d + 100, delta=1)
        heard = [(t, x) for t, x in beeps(events) if t > point - 2]
        self.assertEqual([x for _, x in heard], ["tick", "tick", "brake"])
        for (t, _), before in zip(heard, (1.0, 0.5, 0.08)):
            self.assertAlmostEqual(point - t, before, delta=1.5 * FRAME)

    def test_good_twice_in_a_row_is_the_next_corners_turn(self):
        with mock.patch.object(livecoach, "FOCUS", 1):
            live = LiveCoach(against_bas(BRAKE_LATER, "brake 10 m later", brake_d=1390))
        self.assertEqual([s.n for s in live.focus], [1])
        events, _ = follow(live, play([JIM[0], BAS[0], JIM[0], BAS[0], BAS[0], BAS[0], BAS[0]], T0))
        got = results(events)
        self.assertEqual([(r["corner"], r["good"]) for r in got], [(1, False), (1, True), (1, False), (1, True), (1, True), (2, True), (2, True)])
        for r, want in zip(got, ("Braked as usual", "Braked 12 m later", "Braked as usual", "Braked 12 m later", "Done. Next one: corner 2",
                                 "Braked 10 m later", "Done, and that was the last one")):
            self.assertTrue(about(r["text"], want), (r["text"], want))
        self.assertEqual(got[4]["over"], "Corner 1: good twice in a row")
        self.assertEqual(live.todo()[1], [("Corner 1", "Done", ""), ("Corner 2", "Done", "")])
        self.assertEqual(beeps(events)[-1][1], "brake")                               # the last lap has nothing left to say
        self.assertLess(beeps(events)[-1][0], T0 + sum(x["lap_time"] for x in (JIM[0], BAS[0])) * 2 + 2 * BAS[0]["lap_time"])

    def test_the_gap_and_the_lap_times(self):
        live = LiveCoach(against_bas())
        events, views = follow(live, play([BAS[1], JIM[0], JIM[1]], T0))
        start = T0 + BAS[1]["lap_time"]
        seen = 0
        for t, d, v in views:
            if start + 0.1 < t < start + JIM[0]["lap_time"] - 0.1:
                i = int(d / STEP)
                a, b = BAS[0]["ch"]["t"][i:i + 2]
                self.assertAlmostEqual(v["gap"], t - start - (a + (b - a) * (d / STEP - i)), delta=0.003)
                seen += 1
        self.assertGreater(seen, 2000)
        self.assertTrue(all(v["gap"] is None for t, _, v in views if t < start))      # the first lap began without the line
        laps = [x for _, _, what, x in events if what == "lap"]
        self.assertEqual(len(laps), 1)                                                # the last one ends with the frames
        self.assertAlmostEqual(laps[0]["time"], JIM[0]["lap_time"], delta=0.002)
        self.assertAlmostEqual(laps[0]["gap"], JIM[0]["lap_time"] - BAS[0]["lap_time"], delta=0.002)
        self.assertTrue(laps[0]["clean"])

    def test_two_corners_close_together_the_nearest_first(self):
        speeds = lambda b, e: [(0, 250), (b, 250), (480, 100), (620, 160), (680, 90), (e, 200), (2000, 250)]
        bas = shaped(speeds(400, 1200), (500, 700))
        jim = shaped(speeds(380, 1300), (540, 720), id="jim", driver="Jim")
        a = coach.analyze([jim], [bas])
        self.assertEqual([c["ref"]["brake_d"] for c in a["corners"]], [400, 620])
        self.assertLess(at(bas, 620) - at(bas, 480), 5.0)                             # both would say something at the same time
        a["corners"][0]["todo"], a["corners"][1]["todo"] = ["get to full throttle 40 m sooner"], ["press the brake harder: 80 % instead of 60 %"]
        for c in a["corners"]:
            c.update(sure=True, loss=0.3)
        live = LiveCoach(Plan("advice", a, bas, "Bas Tester"))
        events, views = follow(live, play([bas], T0))
        self.assertEqual([x for _, x in beeps(events)], ["tick", "tick", "throttle", "tick", "tick", "brake"])
        self.assertEqual([x for x in texts(views) if ":" not in x[0]],
                         [("Corner 1", "Full throttle 40 m sooner"), ("Corner 1", "Full throttle"),
                          ("Corner 2", "Brake harder: 80 %, not 80"), ("Corner 2", "Brake")])

    def test_how_it_went_stays_long_enough_to_read(self):
        speeds = lambda b: [(0, 250), (b, 250), (480, 100), (1000, 240), (1060, 90), (1600, 240), (2000, 250)]
        bas = shaped(speeds(400), (500, 1080))
        a = coach.analyze([shaped(speeds(380), (540, 1100), driver="Jim")], [bas])
        for c, text in zip(a["corners"], (BRAKE_LATER, "press the brake harder: 80 % instead of 60 %")):
            c.update(sure=True, loss=0.3, todo=[text])
        live = LiveCoach(Plan("advice", a, bas, "Bas Tester"))
        events, views = follow(live, play([bas], T0))
        t, d = next(e[:2] for e in events if e[2] == "result")
        until = at(bas, 1000) - at(bas, d)                                            # the next braking
        self.assertTrue(4.0 < until < 5.0, until)                                     # near enough to want the window already
        after = [(x[0] - t, x[2]) for x in views if x[0] >= t]
        self.assertTrue(all(v["over"].startswith("Corner 1:") for s, v in after if s < min(2.0, until - 3.0) - FRAME))
        self.assertTrue(all(v["over"] == "Corner 2" for s, v in after if min(2.0, until - 3.0) + FRAME < s < until - 0.1))


class Mishaps(unittest.TestCase):
    """What a practice is full of."""

    def lap(self, change=lambda f: f, plan=None, laps=(BAS[0],)):
        return follow(LiveCoach(plan or against_bas(BRAKE_LATER)), changed(play(laps, T0), change))

    def test_on_the_brake_before_the_point_the_countdown_stops(self):
        events, views = self.lap(lambda f: f._replace(brk=0.5) if 360 <= f.d < 400 else f)
        self.assertEqual([x for _, x in beeps(events)], ["tick"])                     # the one a second before; the rest would only confuse
        early = [v for _, d, v in views if 361 < d < 398]
        self.assertEqual({v["look"] for v in early}, {"off"})
        self.assertEqual(len({v["bar"] for v in early}), 1)
        self.assertAlmostEqual(early[0]["bar"], 1 - (at(BAS[0], 400) - at(BAS[0], 360)) / 2.5, delta=0.01)
        self.assertTrue(about(results(events)[0]["text"], "Braked 28 m earlier"))

    def test_who_doesnt_brake_hears_it_all_the_same(self):
        events, _ = self.lap(lambda f: f._replace(brk=0.0))
        self.assertEqual([x for _, x in beeps(events)], ["tick", "tick", "brake"])
        self.assertEqual(results(events)[0]["text"], "Didn't brake")

    def test_still_braking_for_the_corner_before_gives_no_ticks(self):
        events, _ = self.lap(lambda f: f._replace(brk=0.5) if f.d < 390 else f)
        self.assertEqual([x for _, x in beeps(events)], ["brake"])

    def test_faster_or_slower_into_the_braking_moves_the_point(self):
        points = {}
        for name, k in (("same", 1.0), ("slower", 0.95), ("faster", 1.05)):
            ch = copy.deepcopy(BAS[0]["ch"])
            dt = [b - a for a, b in zip(ch["t"], ch["t"][1:])]
            for i in range(215):                                                      # up to the braking and a bit of it
                ch["v"][i] *= k
                dt[i] /= k
            ch["t"] = [0.0]
            for x in dt:
                ch["t"].append(ch["t"][-1] + x)
            lap = {**BAS[0], "ch": ch, "lap_time": ch["t"][-1]}
            events, _ = self.lap(lambda f: f._replace(brk=0.0), laps=(lap,))          # not on the brake before the beep
            d = next(e[1] for e in events if e[3] == "brake")
            points[name] = d + 0.08 * 250 / 3.6 * k                                   # where the car is when it's heard
        self.assertAlmostEqual(points["same"], 400, delta=2)
        # v^2 / (2 a): Bas takes 250 to 160 km/h off in 48 m, 29.7 m/s2
        self.assertAlmostEqual(points["slower"], 400 + 7.9, delta=2)
        self.assertAlmostEqual(points["faster"], 400 - 8.3, delta=2)

    def test_the_way_out_of_the_pits_is_quiet(self):
        out = lambda f: f._replace(pit=True) if f.t < T0 + 2 else f
        events, views = self.lap(out, laps=(BAS[0], BAS[0]))
        line = T0 + BAS[0]["lap_time"]
        self.assertEqual({v["mode"] for t, _, v in views if t < T0 + 2}, {"pits"})
        self.assertEqual({v["mode"] for t, _, v in views if T0 + 2 <= t < line}, {"out"})
        self.assertEqual({v["mode"] for t, _, v in views if t > line + FRAME}, {"drive"})
        self.assertGreater(min(e[0] for e in events), line)
        self.assertEqual(len(beeps(events)), 3)

    def test_out_of_the_pits_again(self):
        box = lambda f: f._replace(pit=True) if T0 + BAS[0]["lap_time"] + 15 < f.t < T0 + BAS[0]["lap_time"] + 18 else f
        events, views = self.lap(box, laps=[BAS[0]] * 3)
        out, line = T0 + BAS[0]["lap_time"] + 18, T0 + 2 * BAS[0]["lap_time"]
        self.assertEqual({v["mode"] for t, _, v in views if out < t < line}, {"out"})
        self.assertEqual([e for e in events if line - 20 < e[0] < line], [])
        self.assertEqual([e for e in events if e[2] == "lap"], [])                    # not one lap from line to line

    def test_an_active_reset_on_the_way_out_starts_it(self):
        out = changed(play([BAS[0]], T0), lambda f: f._replace(pit=True) if f.t < T0 + 2 else f)
        events, views = follow(LiveCoach(against_bas(BRAKE_LATER)), put(out, 900, 160))
        self.assertEqual([x for _, x in beeps(events)], ["tick", "tick", "brake"])
        self.assertTrue(about(results(events)[0]["text"], "Braked 12 m later"))
        self.assertEqual({v["mode"] for _, _, v in views}, {"pits", "out", "drive"})
        self.assertTrue(all(v["gap"] is None for _, _, v in views if v["mode"] == "drive"))      # without the line no lap time

    def test_one_corner_over_and_over(self):
        frames = put(put(play([BAS[0]], T0), 960, 160), 960, 160)                     # four times through it, each from 160 m on
        events, _ = follow(LiveCoach(against_bas(BRAKE_LATER)), frames)
        self.assertEqual([r["good"] for r in results(events)], [True, True])
        self.assertEqual(results(events)[1]["text"], "Done, and that was the last one")
        self.assertEqual([x for _, x in beeps(events)], ["tick", "tick", "brake"] * 2)

    def test_a_reset_just_before_or_in_the_corner_isnt_measured(self):
        for to, counts in ((160, True), (396, False), (450, False)):
            with self.subTest(to):
                events, _ = follow(LiveCoach(against_bas(BRAKE_LATER)), put(play([BAS[0]], T0), 900, to))
                self.assertEqual(len(results(events)), int(counts))
                if counts:                                                            # only from there on, against the same piece of Bas's lap
                    self.assertAlmostEqual(results(events)[0]["lost"], 0.0, delta=0.03)

    def test_missing_frames(self):
        """A busy PC: for a moment nothing comes. The lap goes on with its gap and its time; only the corner it was in isn't measured."""
        plan = against_bas(BRAKE_LATER, "brake 5 m later")
        plan.analysis["corners"][1].update(sure=True, loss=0.3)                       # both corners
        jim = lambda change, n=3: follow(LiveCoach(plan), changed(play([JIM[0]] * n, T0), change))
        second = T0 + JIM[0]["lap_time"]
        whole, seen = jim(lambda f: f)
        gaps, (lap,) = {t: v["gap"] for t, _, v in seen}, [x for _, _, what, x in whole if what == "lap"]
        self.assertEqual(([r["corner"] for r in results(whole)], lap["clean"]), ([1, 2, 1, 2, 1], True))
        for metres, secs, gone in ((400, 1.5, [2]), (1100, 1.0, [3]), (1996, 1.0, [3, 4])):       # braking for corner 1, before corner 2, over the line
            with self.subTest(metres):
                a = second + at(JIM[0], metres)
                events, views = jim(lambda f: None if a < f.t < a + secs else f)
                self.assertEqual(results(events), [r for k, r in enumerate(results(whole)) if k not in gone])
                self.assertLess(max(abs(v["gap"] - gaps[t]) for t, _, v in views if t > a + secs), 0.01)
                (it,), (hole,) = ([x for _, _, what, x in events if what == k] for k in ("lap", "hole"))
                self.assertAlmostEqual(it["time"], lap["time"], delta=0.01)
                self.assertFalse(it["clean"])
                self.assertAlmostEqual(hole["secs"], secs, delta=2 * FRAME)
                self.assertAlmostEqual(hole["d"], metres, delta=2)

        a = second + at(JIM[0], 380)
        _, views = jim(lambda f: None if a < f.t < a + 5.0 else f, 2)
        self.assertEqual({v["gap"] for t, _, v in views if t > a + 5.0}, {None})      # too long to know that it's still this lap
        point = T0 + at(BAS[0], 390)
        events, _ = self.lap(lambda f: None if point < f.t < point + 1.0 else f)
        self.assertEqual([x for _, x in beeps(events)], ["tick", "tick"])             # no "brake" a second too late
        brakes = T0 + at(BAS[0], 500)
        events, _ = self.lap(lambda f: None if brakes < f.t < brakes + 0.3 else f)
        self.assertTrue(about(results(events)[0]["text"], "Braked 12 m later"))       # shorter than half a second: bridged
        again = changed(put(play([BAS[0]], T0), 960, 160), lambda f: None if brakes < f.t < brakes + 1.0 else f)
        events, _ = follow(LiveCoach(against_bas(BRAKE_LATER)), again)
        self.assertEqual(len(results(events)), 1)                                     # reset and driven again, whole this time

    def test_the_sessions_clock_starts_again(self):
        """While we stand still, so nothing else gives it away."""
        frames = [f for f in play([BAS[0]] * 2, T0) if f.t < T0 + BAS[0]["lap_time"] + 20]
        stands = [frames[-1]._replace(t=frames[-1].t + k * FRAME, v=0.0) for k in range(1, 30)]
        _, views = follow(LiveCoach(against_bas(BRAKE_LATER)), frames + stands + [f._replace(t=f.t - 80) for f in stands])
        self.assertIsNotNone(views[-30][2]["gap"])
        self.assertEqual({v["gap"] for _, _, v in views[-29:]}, {None})

    def test_the_same_frame_again_changes_nothing(self):
        """iRacing has no new one yet when it's busy for a moment: then we get the last one once more."""
        frames = list(play([BAS[0], JIM[0], BAS[0]], T0))
        once, seen = follow(LiveCoach(against_bas(BRAKE_LATER)), frames)
        again, same = follow(LiveCoach(against_bas(BRAKE_LATER)), [f for f in frames for _ in range(3)])
        self.assertEqual(again, once)
        self.assertEqual(same[::3], seen)
        self.assertEqual(same[2::3], seen)
        self.assertEqual((len(beeps(once)), len(results(once))), (8, 3))

    def test_no_frame_right_at_the_point(self):
        point = T0 + at(BAS[0], 400)
        events, _ = self.lap(lambda f: None if point - 0.1 < f.t < point + 0.1 else f)
        self.assertEqual([x for _, x in beeps(events)], ["tick", "tick", "brake"])    # late is better than not at all
        self.assertAlmostEqual(beeps(events)[-1][0], point + 0.1, delta=1.5 * FRAME)

    def test_a_track_a_little_shorter_than_the_laps_grid(self):
        bas = rolled(BAS[0], 1520)                                                    # the last corner's slowest point is 60 m before the line
        a = coach.analyze([bas], [bas])
        self.assertEqual(a["corners"][1]["apex_d"], 1940)
        frames = [f._replace(d=f.d * 0.9992) for f in play([bas] * 2, T0)]            # 1998.4 m, and the grid goes on to 2000
        events, _ = follow(LiveCoach(Plan("learn", a, bas, "Bas Tester")), frames)
        self.assertEqual([r["corner"] for r in results(events)], [1, 2, 1])
        self.assertAlmostEqual(results(events)[1]["lost"], 0.0, delta=0.03)

    def test_off_the_track_or_an_incident_doesnt_count(self):
        t = T0 + at(BAS[0], 500)
        for name, change, counts in (("long", lambda f: f._replace(off=t < f.t < t + 0.7), False),
                                     ("short", lambda f: f._replace(off=t < f.t < t + 0.3), True),
                                     ("incident", lambda f: f._replace(inc=int(f.t > t)), False),
                                     ("elsewhere", lambda f: f._replace(off=f.d > 1500), True)):
            with self.subTest(name):
                r, = results(self.lap(change)[0])
                self.assertEqual((r["counts"], r["good"]), (counts, counts))
                if not counts:
                    self.assertEqual((r["over"], r["text"], r["graph"]), ("Corner 1", "Off the track: doesn't count", None))

    def test_behind_traffic_there_is_nothing_to_say_afterwards(self):
        ch = {**BAS[0]["ch"], "t": [x * 1.3 for x in BAS[0]["ch"]["t"]], "v": [x / 1.3 for x in BAS[0]["ch"]["v"]]}
        events, _ = self.lap(laps=({**BAS[0], "ch": ch, "lap_time": BAS[0]["lap_time"] * 1.3},))
        self.assertEqual(results(events), [])

    def test_backwards_after_a_spin(self):
        frames = list(play([BAS[0]], T0))
        i = next(i for i, f in enumerate(frames) if f.d >= 520)
        t, d = frames[i].t, frames[i].d
        back = [Frame(t + k * FRAME, d - 3 * k * FRAME, (d - 3 * k * FRAME) / 2000, 3.0, 0.0, 0.0) for k in range(120)]
        rest = [f._replace(t=f.t + 120 * FRAME) for f in frames[i:] if f.d > d - 6]
        live = LiveCoach(against_bas(BRAKE_LATER))
        events, _ = follow(live, frames[:i] + back + rest)
        self.assertLessEqual(len(results(events)), 1)
        self.assertEqual(len(live.tape), len(live.tape.ch["v"]))

    def test_out_of_the_car_and_in_a_new_session(self):
        for later in (300.0, -40.0):                                                  # SessionTime starts again with a session
            live = LiveCoach(against_bas(BRAKE_LATER))
            frames = list(play([BAS[0]], T0))
            follow(live, frames[:200])
            events, views = follow(live, [f._replace(t=f.t + later, pit=True) for f in frames[:50]])
            self.assertEqual((events, {v["mode"] for _, _, v in views}), ([], {"pits"}))
            events, _ = follow(live, [f._replace(t=f.t + later) for f in play([BAS[0]] * 2, T0)])
            self.assertEqual([x for _, x in beeps(events)], ["tick", "tick", "brake"])      # an out lap, and then it's there again


class Kinds(unittest.TestCase):
    """What there is to drive against."""

    def test_without_laps_here_it_counts_down_to_the_teammate_at_every_corner(self):
        live = LiveCoach(Plan("learn", coach.analyze([BAS[0]], [BAS[0]]), BAS[0], "Bas Tester"))
        self.assertIn("You have no laps here yet.", live.todo()[1][0])
        events, views = follow(live, play([JIM[0], BAS[0], BAS[0], BAS[0]], T0))
        self.assertEqual([x for _, x in beeps(events)][:8], ["tick", "tick", "tick", "tick", "brake", "tick", "tick", "brake"])      # Jim is early
        self.assertIn(("Corner 1", "Brake 80 %, down to 100 km/h"), texts(views))
        self.assertIn(("Corner 2", "Brake 70 %, down to 120 km/h"), texts(views))
        for r, n, want in zip(results(events), (1, 2, 1), ("Braked 12 m before Bas", "Braked where Bas does", "Braked where Bas does")):
            self.assertTrue(r["corner"] == n and about(r["text"], want), r)
        self.assertEqual(len(live.focus), 2)                                          # nothing is ever done: there's no usual yet
        self.assertNotIn("usually", results(events)[0]["over"])
        ch = {**BAS[0]["ch"], "t": [x * 1.4 for x in BAS[0]["ch"]["t"]], "v": [x / 1.4 for x in BAS[0]["ch"]["v"]]}
        slow = {**BAS[0], "ch": ch, "lap_time": BAS[0]["lap_time"] * 1.4}             # who's new here may be a lot slower
        live = LiveCoach(live.plan)
        self.assertEqual([r["corner"] for r in results(follow(live, play([slow, slow], T0))[0])], [1, 2, 1])

    def test_against_your_own_best_corners(self):
        laps = sorted(drive("Jim", False, 2) + drive("Jim", True, 4, seed=3), key=lambda x: x["lap_time"])
        a = coach.analyze(laps, None, "self")
        live = LiveCoach(Plan("advice", a, laps[0], None))
        self.assertTrue(live.todo()[0].startswith("Against your own best corners: 0:37."), live.todo())
        self.assertEqual(live.todo()[1][0][0], "Corner 1")
        events, _ = follow(live, play([laps[0]], T0))
        self.assertTrue(results(events)[0]["good"])

    def test_only_the_gap(self):
        live = LiveCoach(Plan("gap", None, BAS[0], "Bas Tester"))
        self.assertEqual(live.todo(), ("Bas's best here: 0:37.45", [("", "Nothing to work on yet: only the gap.", "")]))
        events, views = follow(live, play([BAS[0], JIM[0]], T0))
        self.assertEqual([e[2] for e in events], ["lap"] if len(events) else [])
        self.assertEqual(texts(views), [])
        self.assertGreater(views[-1][2]["gap"], 0.5)

    def test_nothing_sure_to_gain_is_only_the_gap_too(self):
        a = coach.analyze(BAS, JIM)                                                   # Bas is faster everywhere
        live = LiveCoach(Plan("advice", a, JIM[0], "Jim"))
        self.assertEqual(live.focus, [])
        self.assertIn("only the gap", live.todo()[1][0][1])


class FromAFile(unittest.TestCase):
    """A recording as iRacing writes it, 60 frames a second: what's measured in the car is what the lap says later."""

    def test_the_corners_are_the_coach_pages(self):
        rows, truth = ibtfile.drive(laps=3, pace={3: 1.02, 4: 0.99})
        with tempfile.TemporaryDirectory() as tmp:
            _, laps = ibt.read(ibtfile.write(os.path.join(tmp, "a.ibt"), rows))
        for k, x in enumerate(laps):
            x["id"] = str(k)
        ref = laps[0]
        live = LiveCoach(Plan("learn", coach.analyze([ref], [ref]), ref, "Bas Tester"))
        frames = [Frame(r["SessionTime"], r["LapDist"], r["LapDistPct"], r["Speed"], r["Throttle"], r["Brake"], r["OnPitRoad"],
                        r["PlayerTrackSurface"] == 0, r["PlayerCarMyIncidentCount"]) for r in rows]
        events, _ = follow(live, frames)
        by_lap = {}
        for t, _, what, x in events:
            n = next(n for n, (start, took) in truth.items() if start < t <= start + took + 2 * FRAME and not (
                what == "result" and x["corner"] == 1 and t - start < 5))
            by_lap.setdefault(n, {})[x["corner"] if what == "result" else "lap"] = x
        self.assertEqual(sorted(by_lap), [2, 3, 4])                                   # not the out lap
        for lap in laps:
            seen = by_lap[lap["lap"]]
            self.assertAlmostEqual(seen["lap"]["time"], truth[lap["lap"]][1], delta=0.002)
            for c in coach.analyze([lap], [ref])["corners"]:
                x, m = seen[c["n"]], c["mine"]
                self.assertEqual((x["brake_d"], x["peak"], x["apex_v"], x["full_d"]), (m["brake_d"], m["peak"], m["apex_v"], m["full_d"]))
                self.assertAlmostEqual(x["lost"], c["loss"], delta=0.003)


    def test_every_point_of_the_lap_is_the_files(self):
        """Rounded the same way too: a brake at 4.96 % is 5.0 in a lap from the hub, and 5 is where braking starts."""
        rnd = random.Random(4)
        rows, _ = ibtfile.drive(laps=2)
        single = lambda x: struct.unpack("f", struct.pack("f", x))[0]                 # iRacing's numbers have 32 bits
        for r in rows:
            for k, by, most in (("Speed", 0.3, 99.0), ("Throttle", 0.06, 1.0), ("Brake", 0.06, 1.0)):
                r[k] = single(min(most, max(0.0, r[k] + rnd.uniform(-by, by))))
            r["LapDist"], r["LapDistPct"] = single(r["LapDist"]), single(r["LapDistPct"])
        with tempfile.TemporaryDirectory() as tmp:
            _, laps = ibt.read(ibtfile.write(os.path.join(tmp, "a.ibt"), rows))
        tapes, real = [], LiveCoach._corners

        def watch(live, t, end=None):
            if end is not None:
                tapes.append(live.tape)
            return real(live, t, end)
        with mock.patch.object(LiveCoach, "_corners", watch):
            follow(LiveCoach(Plan("gap", None, {**laps[0], "id": "x"}, None)),
                   [Frame(r["SessionTime"], r["LapDist"], r["LapDistPct"], r["Speed"], r["Throttle"], r["Brake"], r["OnPitRoad"]) for r in rows])
        self.assertEqual(len(tapes), len(laps))
        for tape, lap in zip(tapes, laps):
            for k in ("v", "thr", "brk"):
                off = [i for i, (x, y) in enumerate(zip(tape.ch[k], lap["ch"][k])) if x != y]
                self.assertLessEqual(len(off), 3, (k, off[:10]))                      # a tie, once in a while


class AgainstALapFile(unittest.TestCase):
    """One of the driver's own lap files (a VRS datapack's) has no speedometer: its speeds are metres of track over time, and ours are
    turned into that, as the Coach page does."""

    @staticmethod
    def file(lap, onto=None):
        """The lap as a file, read again and laid on our own laps' metres (overlay.Hub.plan)."""
        g, onto = olap.read(lap_file(lap, driver="Pro")), onto or lap
        return {**g, "id": "file", "ch": coach._fit(g, len(onto["ch"]["t"]), onto["track_len_m"]), "track_len_m": onto["track_len_m"]}

    def test_the_corners_are_the_coach_pages(self):
        rows, _ = ibtfile.drive(laps=3, pace={3: 1.02, 4: 0.99})
        for r in rows:                                                                # on the inside of each corner: fewer metres, so a lower speed
            r["Speed"] *= 1 - 0.05 * math.sin(r["LapDist"] / 40) ** 2
        with tempfile.TemporaryDirectory() as tmp:
            _, laps = ibt.read(ibtfile.write(os.path.join(tmp, "a.ibt"), rows))
        laps = sorted(({**x, "id": str(x["lap"])} for x in laps), key=lambda x: x["lap_time"])
        file = self.file({**laps[0], "lap_time": laps[0]["lap_time"] - 1, "ch": {**laps[0]["ch"], "t": [
            t * (1 - 1 / laps[0]["lap_time"]) for t in laps[0]["ch"]["t"]]}})
        a = coach.analyze(laps, [file], "ghost")
        live = LiveCoach(Plan("advice", a, file, FILE))
        live.focus = list(live.spots)                                                 # say something about every corner, and go on doing so
        live._judge = lambda s, r: None
        got = results(follow(live, [Frame(r["SessionTime"], r["LapDist"], r["LapDistPct"], r["Speed"], r["Throttle"], r["Brake"], r["OnPitRoad"])
                                    for r in rows])[0])
        self.assertEqual(len(got), 3 * len(a["corners"]))
        for c in a["corners"]:
            here, m = [x for x in got if x["corner"] == c["n"]], c["mine"]
            self.assertAlmostEqual(sum(x["lost"] for x in here) / 3, c["loss"], delta=0.003)
            self.assertAlmostEqual(sorted(x["apex_v"] for x in here)[1], m["apex_v"], delta=0.11)       # the page's is the three laps' middle one
            self.assertEqual([sorted(x[k] for x in here)[1] for k in ("brake_d", "peak", "full_d")], [m["brake_d"], m["peak"], m["full_d"]])
            for x in here:
                self.assertTrue(x["graph"] is None or abs(min(x["graph"]["v"][0]) - x["apex_v"]) < 0.11)      # and drawn as it's said
        meter = sorted(min(x["ch"]["v"][live.spots[0].w0:live.spots[0].w1]) for x in laps)[1]
        self.assertGreater(abs(meter - a["corners"][0]["mine"]["apex_v"]), 1)         # the car's own meter says something else there

    def test_the_cue_is_where_the_file_brakes_whatever_the_meter_says(self):
        file, lap = self.file(BAS[0]), copy.deepcopy(BAS[0])
        for meter in (0.95, 1.05):
            fast = {**lap, "ch": {**lap["ch"], "v": [v * meter for v in lap["ch"]["v"]]}}                 # the same lap in time, another line
            live = LiveCoach(Plan("learn", coach.analyze([file], [file]), file, FILE))
            events, _ = follow(live, play([fast, fast], T0))
            at = [d for _, d, what, x in events if what == "beep" and x == "brake"]
            for d, c in zip(at, [400, 1400, 400, 1400]):
                self.assertTrue(c - 12 <= d <= c + 1, (meter, d))                     # SOON_S before it: 5 m at this speed
            self.assertEqual(len(at), 4)

    def test_what_it_says(self):
        file = self.file(BAS[0])
        live = LiveCoach(Plan("advice", coach.analyze(JIM, [file], "ghost"), file, FILE))
        title, lines = live.todo()
        self.assertEqual(title, "Against the lap file: 0:37.45, you 0:38.13")
        self.assertEqual(lines[0], ("Corner 1", "Full throttle 20 m sooner", "0.48 s"))
        events, _ = follow(live, play(JIM[:2], T0))
        self.assertIn("usually", results(events)[0]["over"])
        live = LiveCoach(Plan("learn", coach.analyze([file], [file]), file, FILE, "A word to the driver."))
        self.assertEqual(live.todo(), ("The lap file: 0:37.45", [("", "You have no laps here yet.", ""), (
            "", "It counts down to where the lap file brakes, at every corner.", ""), ("", "A word to the driver.", "")]))
        events, _ = follow(live, play([JIM[0], BAS[0]], T0))
        said = [x["text"] for x in results(events)]
        self.assertTrue(about(said[0], "Braked 12 m before the lap file"), said)
        self.assertEqual(said[-1], "Braked where the lap file does")
        self.assertEqual(LiveCoach(Plan("gap", None, file, FILE)).todo()[0], "The lap file: 0:37.45")


def quietly(run, *args, **q):
    """(what it returns, what it printed)"""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        r = run(*args, **q)
    return r, out.getvalue()


class FromTheHub(unittest.TestCase):
    """What to work on, from a real hub with the agent's key."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)            # Windows keeps what's still open
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub("agentkey", self.tmp.name)
        srv = serve(self.hub, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = f"http://127.0.0.1:{srv.server_address[1]}"
        self.client = overlay.Hub(self.url + "/", "agentkey")

    def add(self, *laps):
        for x in laps:
            _, new = self.hub.laps.add({**x, "driver_id": sum(map(ord, x["driver"]))})
            self.assertTrue(new)

    def test_against_the_fastest_teammate(self):
        self.add(*JIM, *BAS)
        real, asked = urllib.request.urlopen, []

        def watch(req, **q):
            asked.append((req.get_method(), req.data))
            return real(req, **q)
        with mock.patch.object(urllib.request, "urlopen", watch):
            plan, why = self.client.plan(TRACK, CAR, "Jim")
            self.assertEqual((plan.kind, plan.other, why), ("advice", "Bas Tester", None))
            self.assertEqual((plan.lap["driver"], plan.lap["lap_time"]), ("Bas Tester", BAS[0]["lap_time"]))
            self.assertEqual([c["loss"] for c in plan.analysis["corners"]], [c["loss"] for c in ADVICE["corners"]])
            self.assertEqual(LiveCoach(plan).todo()[1][0][:2], ("Corner 1", "Full throttle 20 m sooner"))
            again, _ = self.client.plan(TRACK.upper(), CAR, "Jim")                    # iRacing and the files may differ in capitals
            self.assertEqual(again.analysis, plan.analysis)
            plan, _ = self.client.plan(TRACK, CAR, "Jim")
            self.assertIs(plan.lap, self.client.plan(TRACK, CAR, "Jim")[0].lap)       # asked with its ETag: not sent again
        self.assertEqual(set(asked), {("GET", None)})                                 # it never changes anything there

    def test_against_who_you_say(self):
        self.add(*JIM, *BAS, *drive("Kees", False, 3, seed=9))
        self.assertEqual(self.client.plan(TRACK, CAR, "Jim", "kees")[0].other, "Kees")
        own = self.client.plan(TRACK, CAR, "Jim", "self")[0]
        self.assertEqual((own.other, own.analysis["kind"], own.lap["driver"], own.lap["lap_time"]), (None, "self", "Jim", JIM[0]["lap_time"]))

    def test_the_fastest_one_works_on_their_own_best_corners(self):
        slow = [x for x in drive("Bas Tester", True, 4, seed=5)]
        for i, x in enumerate(slow):
            x["t_start"] += 5000.0
            x["lap"] += 50
        self.add(*JIM[2:], *BAS[:2], *slow)
        plan, _ = self.client.plan(TRACK, CAR, "Bas Tester")
        self.assertEqual((plan.other, plan.analysis["kind"]), (None, "self"))
        self.assertTrue(LiveCoach(plan).focus)

    def test_a_new_track_or_driver(self):
        self.assertEqual(self.client.plan(TRACK, CAR, "Jim"), (None, "Nobody on the team has a clean lap here in this car yet."))
        self.add(*BAS)
        self.assertIsNone(self.client.plan("elsewhere", CAR, "Jim")[0])
        self.assertIsNone(self.client.plan(TRACK, "anothercar", "Jim")[0])
        plan, why = self.client.plan(TRACK, CAR, "Jim")
        self.assertEqual((plan.kind, plan.other, plan.lap["lap_time"], why), ("learn", "Bas Tester", BAS[0]["lap_time"], None))
        self.assertEqual(len(LiveCoach(plan).focus), 2)

    def test_one_lap_so_far(self):
        self.add(JIM[0])
        plan, _ = self.client.plan(TRACK, CAR, "Jim")
        self.assertEqual((plan.kind, plan.other, plan.lap["driver"]), ("gap", None, "Jim"))

    def test_a_track_where_nobody_brakes(self):
        flat = [shaped([(0, v), (2000, v)], (), driver=who, t_start=100.0 * k, lap=k) for k, (who, v) in enumerate((("Bas Tester", 250), ("Kees", 249)))]
        self.add(*flat)
        plan, why = self.client.plan(TRACK, CAR, "Jim")
        self.assertEqual((plan.kind, plan.other, why), ("gap", "Bas Tester", None))
        plan, _ = self.client.plan(TRACK, CAR, "Kees")
        self.assertEqual((plan.kind, plan.other, plan.lap["driver"]), ("gap", "Bas Tester", "Bas Tester"))

    def test_a_wrong_key_and_no_hub(self):
        f = overlay.Fetcher(overlay.Hub(self.url, "nope"))
        f.go((TRACK, CAR, "Jim"), False)
        pause, said = quietly(f.once)
        self.assertEqual((pause, f.trouble, f.got), (overlay.RETRY_S, "The hub doesn't know this agent key.", None))
        self.assertEqual(said, "overlay: The hub doesn't know this agent key.\n")
        self.assertEqual(quietly(f.once)[1], "")                                      # said once
        f.hub = overlay.Hub("http://127.0.0.1:9", "agentkey")
        self.assertIn("No answer from the hub", quietly(f.once)[1])
        self.add(*BAS, *JIM)
        f.hub = self.client
        self.assertEqual((quietly(f.once)[0], f.trouble, f.got[1].other), (overlay.FETCH_S, None, "Bas Tester"))

    def test_the_hub_is_left_alone_while_you_drive(self):
        f = overlay.Fetcher(mock.Mock(**{"plan.return_value": (None, "nobody")}))
        self.assertEqual((f.once(), f.hub.plan.call_count), (overlay.FETCH_S, 0))     # no track yet
        here = (TRACK, CAR, "Jim")
        f.go(here, True)
        self.assertTrue(f.wake.is_set())
        quietly(f.once)                                                               # the first time also then: there's nothing yet
        f.go(here, True)
        f.once()
        self.assertEqual(f.hub.plan.call_count, 1)
        f.go(here, False)
        f.once()
        self.assertEqual(f.hub.plan.call_count, 2)

    def test_try_finds_who_you_are(self):
        with self.assertRaisesRegex(ValueError, "no laps on the hub yet"):
            overlay.who_am_i(self.client, None, "Jim")
        self.add(*JIM, *BAS)
        self.assertEqual(overlay.who_am_i(self.client, None, "jim"), (TRACK, CAR, "Jim"))
        self.assertEqual(overlay.who_am_i(self.client, "tester", "Jim"), (TRACK, CAR, "Bas Tester"))
        for name in (None, "Piet"):
            with self.assertRaisesRegex(ValueError, "--driver with one of these names: Bas Tester, Jim"):
                overlay.who_am_i(self.client, None, name)


class ChosenOnTheCoachPage(unittest.TestCase):
    """What the page's *Show this in the car* does: the page in a browser on one side, the overlay with an agent's key on the other."""
    KEES = drive("Kees", True, 3, seed=9)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.start()
        self.addCleanup(lambda: self.stop())
        self.jim = Browser(self.url)
        self.assertEqual(self.jim("/api/setup", {"key": "team", "name": "Jim", "password": "jim-secret"})[0], 200)
        self.bas = Browser(self.url)
        self.assertEqual(self.bas("/api/link", {"token": self.jim("/api/team/invites", {})[1]["token"], "name": "Bas", "password": "bas-secret"})[0], 200)
        self.assertEqual(self.bas("/api/notify", {"iracing": "Bas Tester"})[0], 200)
        self.key = {who: b("/api/team/keys", {"label": "pc"})[1]["token"] for who, b in (("jim", self.jim), ("bas", self.bas))}
        self.add(*JIM, *BAS, *self.KEES)

    def start(self):
        self.teams = Teams(self.tmp.name, "team", first=Hub("team", self.tmp.name))
        self.srv = serve(self.teams, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.teams.close()

    def add(self, *laps, **other):
        for x in laps:
            self.teams.hub(1).laps.add({**x, "driver_id": sum(map(ord, x["driver"])), **other})

    def page(self, who=None, **q):
        """What the Coach page knows of the overlay."""
        code, v = (who or self.jim)("/api/coach?" + urllib.parse.urlencode({"track": TRACK, "car": CAR, **q}))
        self.assertEqual(code, 200)
        return v["overlay"]

    def choose(self, ref, who=None, track=TRACK, car=CAR):
        return (who or self.jim)("/api/coach/overlay", {"track": track, "car": car, "ref": ref})

    def car(self, key="team", driver="Jim", track=TRACK, car=CAR, against=None):
        """The overlay's plan."""
        return overlay.Hub(self.url, self.key.get(key, key)).plan(track, car, driver, against)

    def file(self, who=None, lap=BAS[0], name="pro.blap", **q):
        """A lap file of this user's on the hub; its ref."""
        who = who or self.jim
        req = urllib.request.Request(self.url + "/api/coach/ghosts?name=" + name, data=lap_file(lap, track="testring\\full", driver="Pro", **q),
                                     headers={"Cookie": who.cookie, "X-Teamdash": "1"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return "ghost:" + json.loads(r.read())["ghost"]["id"]

    def test_a_teammate_or_your_own_best_corners(self):
        self.assertEqual(self.page(), {"ref": "driver:Bas Tester", "chosen": False, "can": True, "named": True, "key": True, "seen": None})
        self.assertEqual(self.car()[0].other, "Bas Tester")                           # the fastest one by itself
        seen = self.page()["seen"]
        self.assertEqual((seen["soon"], seen["own"]), (False, False))
        self.assertAlmostEqual(seen["has"], time.time(), delta=5)

        self.assertEqual(self.choose("driver:kees"), (200, {"ok": True}))             # capitals don't matter
        o = self.page(ref="driver:Kees")
        self.assertEqual((o["ref"], o["chosen"], o["seen"]), ("driver:Kees", True, {"has": None, "soon": True, "own": False}))
        plan, _ = self.car()
        self.assertEqual((plan.other, plan.lap["driver"], plan.analysis["ref"]["driver"]), ("Kees", "Kees", "Kees"))
        self.assertIsNotNone(self.page()["seen"]["has"])

        self.choose("self")
        plan, _ = self.car("jim")
        self.assertEqual((plan.other, plan.analysis["kind"], plan.lap["driver"]), (None, "self", "Jim"))
        self.assertTrue(self.page()["seen"]["own"])                                   # with a key of Jim's own now
        self.assertEqual(self.car(against="kees")[0].other, "Kees")                   # --against goes first
        self.assertEqual(self.page()["ref"], "self")                                  # and changes nothing here

        self.assertEqual(self.choose(None)[0], 200)                                   # Back to automatic
        self.assertEqual((self.page()["ref"], self.page()["chosen"], self.car()[0].other), ("driver:Bas Tester", False, "Bas Tester"))

    def test_only_yours_and_only_there(self):
        other = {"track_path": "elsewhere", "track": "Elsewhere", "sub": 901}
        self.add(*JIM, *BAS, *self.KEES, **other)
        self.choose("driver:Kees")
        self.assertEqual(self.page(track="elsewhere")["ref"], "driver:Bas Tester")
        self.assertEqual(self.car(track="elsewhere")[0].other, "Bas Tester")
        self.assertFalse(self.page(self.bas)["chosen"])
        self.assertEqual(self.car("bas", "Bas Tester")[0].other, None)                # nothing to gain from a slower one: Bas's own best corners
        self.assertEqual(self.car("bas", "Jim")[0].other, "Bas Tester")               # Bas's key isn't Jim's, whatever name drives
        self.assertEqual(self.car("jim", "Jim Tester2")[0].other, "Kees")             # as iRacing may number a name: the key says who it is
        self.assertEqual(self.car("team", "Jim Tester2")[0].other, "Bas Tester")      # the team's key doesn't
        self.assertEqual(self.car("team", "JIM")[0].other, "Kees")
        self.choose("self", track="elsewhere")
        self.assertEqual((self.page()["ref"], self.page(track="elsewhere")["ref"]), ("driver:Kees", "self"))

    def test_it_survives_a_restart(self):
        self.choose("driver:Kees")
        self.car()
        self.stop()
        self.start()
        self.jim.base = self.url
        o = self.page()
        self.assertEqual((o["ref"], o["chosen"], o["seen"]), ("driver:Kees", True, None))
        self.assertEqual(self.car()[0].other, "Kees")

    def test_your_lap_file_needs_your_own_key(self):
        ref = self.file()
        self.assertEqual(self.choose(ref)[0], 200)
        note = "Your lap file needs your own agent key, not the team's: see the Coach page."
        plan, _ = self.car("team")
        self.assertEqual((plan.other, plan.note), ("Bas Tester", note))
        self.assertIn(("", note, ""), LiveCoach(plan).todo()[1])
        self.assertEqual(self.page()["seen"], {"has": None, "soon": True, "own": False})
        plan, _ = self.car("jim")
        self.assertEqual((plan.kind, plan.other, plan.note, plan.analysis["kind"]), ("advice", FILE, None, "ghost"))
        self.assertEqual(LiveCoach(plan).todo()[1][0][:2], ("Corner 1", "Full throttle 20 m sooner"))
        o = self.page(ref=ref)
        self.assertEqual((o["ref"], o["chosen"], o["can"], o["seen"]["own"], o["seen"]["soon"]), (ref, True, True, True, False))

        gid = ref.partition(":")[2]                                                   # the file itself: only for its owner
        for key, code in (("jim", 200), ("team", 403), ("bas", 404)):
            self.assertEqual(Browser(self.url)("/api/coach/ghosts/" + gid, key=self.key.get(key, key))[0], code, key)
        self.assertEqual([b("/api/coach/ghosts/" + gid)[0] for b in (self.jim, self.bas, Browser(self.url))], [200, 404, 401])
        self.assertEqual(self.choose(ref, self.bas)[0], 400)
        self.assertEqual(self.car("bas", "Jim")[0].other, "Bas Tester")

        self.assertEqual(self.jim("/api/coach/ghosts/" + gid, method="DELETE")[0], 200)
        self.assertEqual((self.page()["ref"], self.page()["chosen"], self.car("jim")[0].other), ("driver:Bas Tester", False, "Bas Tester"))
        self.file()                                                                   # the same file again has the same id: not chosen any more
        self.assertFalse(self.page()["chosen"])

    def test_a_lap_file_on_a_slightly_other_length_or_another_layout(self):
        """iRacing's file has the track's own length, our laps the session info's."""
        lap = copy.deepcopy(BAS[0])
        lap["track_len_m"] = 2005.0
        self.choose(self.file(lap=lap))
        plan, why = self.car("jim")
        self.assertEqual((plan.other, why, plan.lap["track_len_m"], len(plan.lap["ch"]["t"])), (FILE, None, 2000.0, len(JIM[0]["ch"]["t"])))
        lap["track_len_m"] = 2400.0
        self.choose(self.file(lap=lap, name="long.blap"))
        self.assertEqual(self.car("jim"), (None, "This lap is on another layout of the track."))

    def test_before_you_have_laps_there(self):
        new = {"track_path": "new track", "track": "New Track", "sub": 902}
        self.add(*BAS, *self.KEES, **new)
        o = self.page(track="new track")                                              # Jim has none: the page shows someone else's
        self.assertEqual((o["ref"], o["chosen"], o["can"]), ("driver:Bas Tester", False, True))
        self.assertEqual(self.choose("self", track="new track")[0], 400)              # Jim's own best corners: there are none
        self.choose("driver:Kees", track="new track")
        plan, _ = self.car(track="new track")
        self.assertEqual((plan.kind, plan.other, plan.lap["driver"]), ("learn", "Kees", "Kees"))
        self.assertEqual(self.car(track="nowhere"), (None, "Nobody on the team has a clean lap here in this car yet."))

    def test_a_lap_file_of_a_track_where_nobody_drove_yet(self):
        self.teams.ghosts.add(self.teams.accounts.login("Jim", "jim-secret"), lap_file(BAS[0], track="far\\away"), "pro.blap")
        plan, _ = self.car("jim", track="far away")
        self.assertEqual((plan.kind, plan.other), ("learn", FILE))
        self.assertIsNone(self.car("jim", track="far away", car="anothercar")[0])
        self.assertIsNone(self.car("team", track="far away")[0])
        self.assertIsNone(self.car("bas", track="far away")[0])

    def test_what_cant_be_chosen(self):
        for ref in ("driver:Jim", "driver:Nobody", "driver:", "ghost:0123456789abcdef", "ghost:", "nonsense", "self:x"):
            self.assertEqual(self.choose(ref), (400, {"error": "That isn't on the hub any more: choose another one."}), ref)
        self.assertEqual(self.choose("self", car="anothercar")[0], 400)
        for body in ({}, {"track": TRACK}, {"track": TRACK, "car": CAR, "ref": 3}, {"track": [], "car": CAR, "ref": None}, []):
            self.assertEqual(self.jim("/api/coach/overlay", body)[0], 400, body)
        body = {"track": TRACK, "car": CAR, "ref": "self"}
        self.assertEqual(self.jim("/api/coach/overlay", body, page=False)[0], 403)
        self.assertEqual(Browser(self.url)("/api/coach/overlay", body)[0], 401)
        self.assertEqual(Browser(self.url)("/api/coach/overlay", body, key="team")[0], 403)
        self.assertFalse(self.page()["chosen"])

    def test_the_page_about_someone_else(self):
        self.assertIsNone(self.page(driver="Kees"))                                   # Kees's laps, while Jim has laps here too
        self.jim("/api/notify", {"iracing": ""})
        self.assertTrue(self.page()["named"])                                         # the account's name is a driver's
        self.assertFalse(self.page(self.bas)["named"] is False)
        self.bas("/api/notify", {"iracing": ""})
        self.assertFalse(self.page(self.bas)["named"])                                # "Bas" isn't: whose laps are Bas's?
        self.bas("/api/notify", {"iracing": "Bas T."})
        self.assertTrue(self.page(self.bas)["named"])                                 # filled in by Bas: no laps yet

    def test_nothing_to_gain_from_the_fastest_teammate(self):
        """By itself it goes on with your own best corners; a teammate you chose stays."""
        quick = [{**x, "driver": "Jim", "t_start": x["t_start"] + 9000, "lap": x["lap"] + 60} for x in drive("Jim", False, 4, seed=5)]
        self.add(*quick)
        for x in self.teams.hub(1).laps.list():
            if x["driver"] == "Bas Tester":
                self.teams.hub(1).laps.delete(x["id"])
        self.assertEqual((self.page()["ref"], self.page()["chosen"]), ("self", False))
        plan, _ = self.car()
        self.assertEqual((plan.other, plan.analysis["kind"], plan.lap["driver"]), (None, "self", "Jim"))
        self.assertIsNotNone(self.page()["seen"]["has"])
        self.choose("driver:Kees")
        self.assertEqual((self.page()["ref"], self.page()["chosen"], self.car()[0].other), ("driver:Kees", True, "Kees"))

    def test_when_it_was_heard_of(self):
        hub = self.teams.hub(1)
        self.car("jim")
        state = lambda ref, track=TRACK, s=0: hub.overlay_state(1, track, CAR, ref, time.time() + s)
        first = state("driver:Bas Tester")["has"]
        self.assertEqual(state("driver:Bas Tester", TRACK.upper())["has"], first)
        hub.overlays[1]["since"] -= 100
        self.car("jim")                                                               # the same again: since then
        self.assertEqual(state("driver:Bas Tester")["has"], first - 100)
        self.assertEqual(state("self"), {"has": None, "soon": True, "own": True})
        self.assertFalse(state("self", s=OVERLAY_S + 1)["soon"])                      # on the track by now
        self.assertFalse(state("self", "elsewhere")["soon"])                          # practising on another track
        self.assertIsNone(hub.overlay_state(2, TRACK, CAR, "self"))

    def test_who_leaves_the_team(self):
        self.choose("driver:Kees", self.bas)
        uid = self.bas("/api/me")[1]["user"]["id"]
        self.assertEqual(self.jim(f"/api/team/members/{uid}", method="DELETE")[0], 200)
        self.assertIsNone(self.teams.accounts.in_car(uid, 1, TRACK, CAR))
        self.assertIsNone(self.teams.accounts.member_named(1, "Bas Tester"))

    def test_a_hub_from_before(self):
        """Until the hub has this too, the overlay chooses by itself, as it did."""
        self.add(*[{**x, "driver": "Bas Tester", "lap": x["lap"] + 50, "t_start": x["t_start"] + 5000} for x in drive("Bas Tester", True, 3, seed=5)])
        real = overlay.Hub.get

        def old(hub, path, **q):
            out = real(hub, path, **q)
            return {k: x for k, x in out.items() if k != "overlay"} if path == "/api/coach" else out
        with mock.patch.object(overlay.Hub, "get", old):
            self.assertEqual(self.car()[0].other, "Bas Tester")
            plan, _ = self.car(driver="Bas Tester")
            self.assertEqual((plan.other, plan.analysis["kind"]), (None, "self"))
            self.assertEqual(self.car(driver="Piet")[0].kind, "learn")


class Clock:
    """time for overlay.py: sleeping takes no time here."""

    def __init__(self):
        self.now, self.slept = 1000.0, []

    def monotonic(self):
        return self.now

    time = monotonic

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


class IR(dict):
    """pyirsdk, as far as the overlay uses it."""
    is_initialized = is_connected = True
    frozen = started = 0

    def __getitem__(self, k):
        return self.get(k)

    def startup(self):
        self.started += 1

    def shutdown(self):
        self.is_initialized = False

    def freeze_var_buffer_latest(self):
        self.frozen += 1

    def unfreeze_var_buffer_latest(self):
        self.frozen -= 1


class IRacing(unittest.TestCase):
    """The simulator's telemetry."""

    def setUp(self):
        self.clock = Clock()
        p = mock.patch.object(overlay, "time", self.clock)
        p.start()
        self.addCleanup(p.stop)
        drivers = [{"CarIdx": 0, "UserID": 7, "UserName": "Somebody", "CarPath": "other"},
                   {"CarIdx": 3, "UserID": 11, "UserName": "Bas Tester", "CarPath": CAR},        # a teammate in the same car
                   {"CarIdx": 3, "UserID": 22, "UserName": "Jim", "CarPath": CAR}]
        self.ir = IR(SessionTime=10.0, SessionNum=0, IsOnTrack=True, LapDist=100.0, LapDistPct=0.05, Speed=50.0, Throttle=1.0,
                     Brake=0.0, OnPitRoad=False, PlayerTrackSurface=3, PlayerCarMyIncidentCount=2, WeatherDeclaredWet=False,
                     WeekendInfo={"TrackName": TRACK}, DriverInfo={"DriverCarIdx": 3, "DriverUserID": 22, "Drivers": drivers},
                     SessionInfo={"Sessions": [{"SessionNum": 0, "SessionType": "Practice"}, {"SessionNum": 1, "SessionType": "Lone Qualify"},
                                               {"SessionNum": 2, "SessionType": "Race"}]})
        self.sim = overlay.Sim(self.ir)

    def read(self, **now):
        self.ir.update(SessionTime=self.ir["SessionTime"] + FRAME, **now)
        out = self.sim.read()
        self.assertEqual(self.ir.frozen, 0)                                           # let go of again, whatever happened
        return out

    def test_in_the_car_in_a_practice(self):
        what, f = self.read()
        self.assertEqual((what, f[1:], self.sim.where), ("car", (100.0, 0.05, 50.0, 1.0, 0.0, False, False, 2), (TRACK, CAR, "Jim")))
        self.assertTrue(self.read(PlayerTrackSurface=0)[1].off)
        self.assertTrue(self.read(OnPitRoad=True)[1].pit)
        self.ir["SessionInfo"]["Sessions"][0]["SessionType"] = "Offline Testing"
        self.read(IsOnTrack=False)
        self.assertEqual(self.read(IsOnTrack=True)[0], "car")
        self.ir["SessionInfo"]["Sessions"][1]["SessionType"] = "Practice"             # the next session, without leaving the car
        self.assertEqual((self.read(SessionNum=1)[0], self.sim.where), ("car", (TRACK, CAR, "Jim")))

    def test_otherwise_it_keeps_quiet(self):
        for now, what in (({"SessionNum": 1}, "session"), ({"SessionNum": 2}, "session"), ({"SessionNum": 0, "IsOnTrack": False}, "away"),
                          ({"IsOnTrack": True, "LapDistPct": -1.0}, "away")):
            self.assertEqual(self.read(**now), (what, None))
        what, f = self.read(LapDistPct=0.06, WeatherDeclaredWet=True)
        self.assertEqual((what, f.p), ("wet", 0.06))

    def test_the_hub_hears_nothing_of_it_in_a_race(self):
        """-Overlay leaves it running next to the agent, also through qualifying and the race."""
        asked = []
        hub = types.SimpleNamespace(plan=lambda *where: asked.append(where) or (None, "Nothing here."))
        fetcher = overlay.Fetcher(hub)
        o = overlay.Overlay(self.sim, fetcher, types.SimpleNamespace(play=None))

        def asks(**now):
            """How often the hub is asked in a minute of this."""
            asked.clear()
            for _ in range(3):
                self.ir.update(SessionTime=self.ir["SessionTime"] + 20, **now)
                quietly(o.step)
                quietly(fetcher.once)
            return len(asked)
        self.assertEqual(asks(OnPitRoad=True), 3)                       # a practice, in the pits
        self.assertEqual(asks(OnPitRoad=False), 0)                      # on the track
        self.assertEqual(asks(IsOnTrack=False), 3)                      # in the garage: the laps just driven get to the hub now
        self.assertEqual(asks(SessionNum=1), 0)                         # qualifying, before we get in the car
        self.assertEqual(asks(IsOnTrack=True, OnPitRoad=True), 0)
        self.assertEqual(asks(SessionNum=2), 0)                         # the race: in the car
        self.assertEqual(asks(OnPitRoad=False), 0)
        self.assertEqual(asks(IsOnTrack=False), 0)                      # and watching a teammate
        self.assertEqual(asks(IsOnTrack=True, SessionNum=0), 0)         # on the track in a practice again: still known
        self.assertEqual(asks(IsOnTrack=False), 3)

    def test_right_after_a_driver_swap(self):
        """In a team's practice iRacing can still have the other one in our car as we get in: no coaching with their laps."""
        bas, jim = self.ir["DriverInfo"]["Drivers"][1:]
        self.ir["DriverInfo"]["Drivers"] = [bas]
        self.assertEqual((self.read(OnPitRoad=True), self.sim.where), (("away", None), None))
        self.ir["DriverInfo"]["Drivers"] = [jim]
        self.assertEqual((self.read()[0], self.sim.where), ("car", (TRACK, CAR, "Jim")))

        # if it never has our own number: who it says drives, once we leave the pits; and our own name after all the next time
        self.read(IsOnTrack=False)
        self.ir["DriverInfo"].update(DriverUserID=None)
        self.assertEqual(self.read(IsOnTrack=True)[0], "away")
        self.ir["DriverInfo"]["Drivers"] = [{**jim, "UserName": "Jim T"}]
        self.assertEqual((self.read(OnPitRoad=False)[0], self.sim.where), ("car", (TRACK, CAR, "Jim T")))
        self.ir["DriverInfo"] = {"DriverCarIdx": 3, "DriverUserID": 22, "Drivers": [jim]}
        self.assertEqual((self.read()[0], self.sim.where), ("car", (TRACK, CAR, "Jim T")))
        self.read(IsOnTrack=False)
        self.assertEqual((self.read(IsOnTrack=True)[0], self.sim.where), ("car", (TRACK, CAR, "Jim")))

    def test_the_session_isnt_known_right_away(self):
        for part in ("DriverInfo", "SessionInfo", "WeekendInfo"):
            there, self.ir[part] = self.ir[part], None
            self.assertEqual((self.read(SessionNum=0)[0], self.sim.where), ("away", None), part)
            self.ir[part] = there
            self.assertEqual((self.read()[0], self.sim.where), ("car", (TRACK, CAR, "Jim")), part)
            self.read(SessionNum=1)

    def test_the_same_frame_again_waits_for_the_next(self):
        self.read()
        self.clock.slept.clear()
        self.assertEqual(self.sim.read()[0], "car")
        self.assertEqual(self.clock.slept, [0.003])

    def test_iracing_closed(self):
        self.read()
        self.ir.is_connected = False
        self.assertEqual(self.sim.read(), ("closed", None))
        self.assertEqual((self.sim.where, self.ir.is_initialized, self.ir.started), (None, False, 1))
        self.ir.is_connected = self.ir.is_initialized = True                          # and open again, on another track
        self.ir["WeekendInfo"] = {"TrackName": "elsewhere"}
        self.assertEqual((self.read()[0], self.sim.where), ("car", ("elsewhere", CAR, "Jim")))

    def test_an_error_lets_go_of_the_telemetry_too(self):
        self.ir["DriverInfo"] = 5
        with self.assertRaises(AttributeError):
            self.sim.read()
        self.assertEqual(self.ir.frozen, 0)

    def test_try_drives_your_best_lap_in_real_time(self):
        sim = overlay.Replay(BAS[0], (TRACK, CAR, "Bas Tester"), pits_s=1.0)
        start, got = self.clock.now, []
        while len(got) < 3000:
            what, f = sim.read()
            self.assertEqual(what, "car")
            got.append((self.clock.now - start, f))
        pits, drive_ = [x for x in got if x[1].pit], [x for x in got if not x[1].pit]
        self.assertAlmostEqual(pits[-1][0], 1.0, delta=0.06)
        self.assertGreaterEqual(drive_[0][1].p, 0.98)
        self.assertAlmostEqual(drive_[-1][0], 1.0 + (len(drive_) - 1) * FRAME, delta=0.001)
        self.assertAlmostEqual(drive_[-1][1].t - drive_[0][1].t, (len(drive_) - 1) * FRAME, delta=0.001)


class WithPyirsdk(unittest.TestCase):
    """pyirsdk itself, on memory laid out as iRacing's (tests/fakesim.py)."""

    def test_not_a_line_every_second_while_iracing_is_closed(self):
        self.addCleanup(vars(irsdk).pop, "print", None)
        sim = overlay.iracing()
        with mock.patch.object(irsdk.request, "urlopen", side_effect=irsdk.error.URLError("refused")) as asked, \
                mock.patch.object(overlay, "time", Clock()):
            self.assertEqual([quietly(sim.read) for _ in range(3)], [(("closed", None), "")] * 3)
        self.assertEqual(asked.call_count, 3)

    def test_a_lap_from_the_pits(self):
        frames = changed(play([BAS[0], BAS[0]], T0), lambda f: f._replace(pit=True, v=0.0) if f.t < T0 + 1 else f)
        with tempfile.TemporaryDirectory() as tmp:
            ir, path = irsdk.IRSDK(), os.path.join(tmp, "memory")
            iracing = fakesim.FakeSim(fakesim.info(TRACK, CAR, "Jim", 22), fakesim.values(frames[0]), path)
            try:
                self.assertTrue(ir.startup(test_file=path))
                fetcher = types.SimpleNamespace(got=((TRACK, CAR, "Jim"), against_bas(BRAKE_LATER), None), trouble=None, go=lambda *a: None)
                heard, seen = [], []
                sim = overlay.Sim(ir)
                o = overlay.Overlay(sim, fetcher, types.SimpleNamespace(play=heard.append))
                for f in frames:
                    iracing.frame(fakesim.values(f))
                    with mock.patch.object(overlay, "say"), mock.patch.object(overlay, "time", Clock()):
                        o.step()
                        o.step()                         # faster than iRacing: the same frame again
                    seen.append(o.view[0]["mode"])
                    got = sim.last[1][1]
                    self.assertEqual((got.pit, got.off, got.inc), (f.pit, f.off, f.inc))
                    for a, b in zip(got[:6], f[:6]):
                        self.assertAlmostEqual(a, b, delta=1e-4 * max(1.0, abs(b)))
            finally:
                ir.shutdown()
                iracing.close()
        self.assertEqual(sim.where, (TRACK, CAR, "Jim"))
        self.assertEqual(heard, ["tick", "tick", "brake"])
        self.assertEqual(list(dict.fromkeys(seen)), ["pits", "out", "drive"])


class Together(unittest.TestCase):
    """Frames in; beeps, a view and a line in the log out."""
    HERE = (TRACK, CAR, "Jim")

    def setUp(self):
        self.steps = []
        sim = types.SimpleNamespace(where=self.HERE, read=lambda: self.steps.pop(0))
        self.fetcher = types.SimpleNamespace(got=None, trouble=None, go=lambda *a: self.asked.append(a))
        self.asked, self.heard, self.logged = [], [], []
        self.o = overlay.Overlay(sim, self.fetcher, types.SimpleNamespace(play=self.heard.append), self.logged.append)

    def go(self, *steps):
        self.steps += steps
        said = ""
        while self.steps:
            said += quietly(self.o.step)[1]
        return said

    def drive(self, laps, change=lambda f: f):
        return self.go(*(("car", f) for f in changed(play(laps, T0), change)))

    def test_a_stint(self):
        pits = ("car", Frame(1.0, 0.0, 0.0, 0.0, 0.0, 0.0, True))
        self.assertEqual(self.go(("closed", None), ("closed", None), ("away", None)), "overlay: waiting for iRacing\n"
                                                                                     "overlay: waiting until you're in the car\n")
        self.assertIsNone(self.o.view)
        self.go(pits)
        self.assertEqual(self.o.view, ({"mode": "note", "text": "Asking the hub for your laps here."}, None))
        self.assertEqual(self.asked[-1], (self.HERE, False))
        self.fetcher.got = (self.HERE, against_bas(BRAKE_LATER), None)
        said = self.go(pits)
        self.assertEqual(said, "overlay: Against Bas: 0:37.45, you 0:38.13\noverlay:   Corner 1 Brake 12 m later "
                               f"{ADVICE['corners'][0]['loss']:.2f} s\n")
        self.assertEqual(self.o.view[0]["mode"], "pits")
        said = self.drive([BAS[0], JIM[0]])
        self.assertEqual(self.heard, ["tick", "tick", "brake", "tick", "tick"])       # Jim's own lap: on the brake before the point
        self.assertEqual(self.asked[-1], (self.HERE, True))
        self.assertIn("overlay: Corner 1: 0.00 s lost, usually ", said)
        self.assertEqual([x["what"] for x in self.logged], ["result", "result"])
        self.assertEqual((self.logged[0]["track"], self.logged[0]["against"], self.logged[0]["good"]), (TRACK, "Bas Tester", True))
        json.dumps(self.logged)
        self.assertNotIn("graph", self.logged[0])

    def test_a_moment_without_telemetry(self):
        self.fetcher.got = (self.HERE, against_bas(BRAKE_LATER), None)
        a = T0 + at(BAS[0], 500)
        said = self.drive([BAS[0]], lambda f: None if a < f.t < a + 0.8 else f)
        self.assertRegex(said, r"(?m)^overlay: no telemetry for 0\.8 s at (499|500) m, so that corner doesn't count$")
        self.assertEqual([(x["what"], x["track"]) for x in self.logged], [("hole", TRACK)])

    def test_new_advice_waits_until_youre_in_the_pits(self):
        first, second = against_bas(BRAKE_LATER), against_bas("press the brake harder: 80 % instead of 60 %")
        self.fetcher.got = (self.HERE, first, None)
        self.drive([BAS[0]])
        live = self.o.live
        self.fetcher.got = (self.HERE, second, None)
        self.drive([BAS[0]])
        self.assertIs(self.o.live, live)
        self.drive([BAS[0]], lambda f: f._replace(pit=True) if f.t < T0 + 1 else f)
        self.assertIsNot(self.o.live, live)
        self.assertEqual(self.o.live.focus[0].tip.text, "Brake harder: 80 %, not 80")
        self.fetcher.got = (self.HERE, copy.deepcopy(second), None)                   # asked again, the same: what's done stays done
        live = self.o.live
        self.drive([BAS[0]], lambda f: f._replace(pit=True) if f.t < T0 + 1 else f)
        self.assertIs(self.o.live, live)
        self.fetcher.got = (self.HERE, second._replace(note="A word to the driver."), None)       # the same with something to say about it
        self.assertIn("overlay:   A word to the driver.\n", self.go(("car", Frame(1.0, 0.0, 0.0, 0.0, 0.0, 0.0, True))))
        self.assertIn(("", "A word to the driver.", ""), self.o.live.todo()[1])

    def test_another_track_or_car_is_another_plan(self):
        self.fetcher.got = (self.HERE, against_bas(BRAKE_LATER), None)
        self.drive([BAS[0]])
        self.o.sim.where = ("elsewhere", CAR, "Jim")
        self.go(("car", Frame(1.0, 0.0, 0.0, 0.0, 0.0, 0.0, True)))
        self.assertIsNone(self.o.live)
        self.assertEqual(self.o.view[0]["text"], "Asking the hub for your laps here.")

    def test_why_there_is_nothing(self):
        pits, road = (("car", Frame(t, 0.0, 0.0, 0.0, 0.0, 0.0, p)) for t, p in ((1.0, True), (2.0, False)))
        self.fetcher.trouble = "No answer from the hub (timed out)."
        self.go(pits)
        self.assertEqual(self.o.view[0]["text"], self.fetcher.trouble)
        self.fetcher.got = (self.HERE, None, "Nobody on the team has a clean lap here in this car yet.")
        self.go(pits)
        self.assertEqual(self.o.view[0]["text"], self.fetcher.got[2])
        self.go(road)
        self.assertIsNone(self.o.view)                                                # not in the way on the track
        self.go(("wet", pits[1]))
        self.assertIn("Declared wet", self.o.view[0]["text"])
        self.go(("wet", road[1]))
        self.assertIsNone(self.o.view)
        self.assertEqual(self.go(("session", None), ("session", None)), "overlay: no practice: nothing to show\n")

    def test_a_strange_frame_doesnt_stop_it(self):
        said, n = io.StringIO(), []

        def step():
            n.append(1)
            if len(n) == 4:
                raise SystemExit
            raise ZeroDivisionError("what?")
        self.o.step = step
        with mock.patch.object(overlay, "time", Clock()), contextlib.redirect_stdout(said), self.assertRaises(SystemExit):
            self.o.run()
        self.assertEqual(said.getvalue().count("!! ZeroDivisionError: what? (test_overlay.py, line "), 1)      # once, and where

    def test_the_log_stays_on_this_pc(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "overlay-log.jsonl")
            log = overlay.logger(path)
            log({"what": "lap", "time": 90.0})
            log({"what": "lap", "time": 89.5})
            with open(path, encoding="utf-8") as f:
                self.assertEqual([json.loads(x)["time"] for x in f], [90.0, 89.5])
            overlay.logger(os.path.join(tmp, "no", "such", "folder"))({"what": "lap"})     # no reason to stop either


def pixels(png):
    """(width, height, rows of (r, g, b)) of a PNG as overlay._png writes them."""
    w, h = struct.unpack(">II", png[16:24])
    data, i = b"", 8
    while i < len(png):
        n, kind = struct.unpack(">I4s", png[i:i + 8])
        body = png[i + 8:i + 8 + n]
        if zlib.crc32(kind + body) != struct.unpack(">I", png[i + 8 + n:i + 12 + n])[0]:
            raise ValueError("crc")
        data += body if kind == b"IDAT" else b""
        i += 12 + n
    raw = zlib.decompress(data)
    return w, h, [[tuple(raw[y * (w * 3 + 1) + 1 + x * 3:][:3]) for x in range(w)] for y in range(h)]


class Picture(unittest.TestCase):
    """The graph after a corner."""

    def test_our_line_over_the_others(self):
        n = 60
        g = {"pedal": "brk", "v": ([100.0] * n, [200.0] * n), "brk": ([100.0] * n, [0.0] * n)}
        w, h, rows = pixels(overlay.graph(g, 200, 100))
        self.assertEqual((w, h), (200, 100))
        you, other = (overlay._rgb(c) for c in (overlay.YOU, overlay.OTHER))
        where = lambda colour: {y for y, row in enumerate(rows) if sum(1 for p in row if p == colour) > 150}
        upper, lower = (lambda c: {y for y in where(c) if y < 57}), (lambda c: {y for y in where(c) if y > 57})
        self.assertLess(max(upper(other)), min(upper(you)))                           # 200 km/h above 100
        self.assertLess(max(lower(you)), min(lower(other)))                           # 100 % above 0
        same = {"pedal": "thr", "v": ([150.0] * n,) * 2, "thr": ([50.0] * n,) * 2}    # equal speeds, and ours hides the other's
        _, _, rows = pixels(overlay.graph(same, 200, 100))
        self.assertEqual((len(where(you)) > 0, where(other)), (True, set()))

    def test_steep_lines_stay_inside(self):
        g = {"pedal": "thr", "v": ([250.0, 60.0] * 8, [60.0, 250.0] * 8), "thr": ([0.0, 100.0] * 8, [100.0, 0.0] * 8)}
        for w, h in ((340, 74), (568, 124)):
            self.assertEqual(pixels(overlay.graph(g, w, h, max(2.0, h / 50)))[:2], (w, h))


class Sounds(unittest.TestCase):
    def winsound(self, fails=False):
        played = []

        def play_sound(path, flags):
            if fails:
                raise RuntimeError("Failed to play sound")
            played.append((os.path.basename(path), flags))
        return types.SimpleNamespace(SND_FILENAME=1, SND_ASYNC=2, SND_NODEFAULT=4, PlaySound=play_sound), played

    def test_the_tones(self):
        with tempfile.TemporaryDirectory() as tmp:
            for freq, secs in overlay.Sound.TONES.values():
                with wave.open(overlay.Sound.tone(os.path.join(tmp, "a.wav"), freq, secs, 0.5)) as w:
                    self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 44100))
                    x = struct.unpack(f"<{w.getnframes()}h", w.readframes(w.getnframes()))
                self.assertAlmostEqual(len(x) / 44100, secs, delta=0.001)
                self.assertAlmostEqual(sum(1 for a, b in zip(x, x[1:]) if a < 0 <= b) / secs, freq, delta=0.03 * freq)
                self.assertLessEqual(max(map(abs, x)), 32767 * 0.5)
                self.assertGreater(max(map(abs, x)), 32767 * 0.49)
                self.assertEqual((x[0], abs(x[-1]) < 400), (0, True))                 # no clicks

    def test_it_plays_while_the_telemetry_goes_on(self):
        ws, played = self.winsound()
        with mock.patch.dict(sys.modules, winsound=ws):
            s = overlay.Sound()
            s.play("tick")
            s.play("brake")
            overlay.Sound(on=False).play("tick")
        self.assertEqual(played, [("tick.wav", 7), ("brake.wav", 7)])

    def test_without_a_sound_device_it_goes_on(self):
        with mock.patch.dict(sys.modules, winsound=self.winsound(fails=True)[0]):
            s, _ = quietly(overlay.Sound)
            said = quietly(s.play, "tick")[1] + quietly(s.play, "tick")[1]
        self.assertEqual(said, "overlay: no beep: Failed to play sound\n")
        with mock.patch.dict(sys.modules, winsound=None):                             # not Windows
            s, said = quietly(overlay.Sound)
            s.play("tick")
        self.assertEqual(said, "overlay: no beeps: they need Windows\n")


class Canvas:
    """Tk's canvas, as far as the overlay uses it: what's on it, with about Arial's letter widths."""
    WIDE = {**dict.fromkeys("iIjlt.,:;'| ", 0.28), **dict.fromkeys("mwMW%\u2212+", 0.86), **dict.fromkeys("fr()-", 0.35)}

    def __init__(self, root, **q):
        self.items, self.n, self.cleared = {}, 0, 0

    def pack(self, **q):
        pass

    def _add(self, kind, xy, q):
        self.n += 1
        self.items[self.n] = [kind, list(xy), q]
        return self.n

    def create_text(self, *xy, **q):
        return self._add("text", xy, q)

    def create_rectangle(self, *xy, **q):
        return self._add("box", xy, q)

    def create_image(self, *xy, **q):
        return self._add("image", xy, q)

    def delete(self, what):
        self.items, self.cleared = {}, self.cleared + 1

    def itemconfigure(self, i, **q):
        self.items[i][2].update(q)

    def coords(self, i, *xy):
        self.items[i][1] = list(xy)

    def bbox(self, i):
        kind, xy, q = self.items[i]
        if kind == "box":
            return tuple(round(x) for x in xy)
        if kind == "image":
            w, h = struct.unpack(">II", q["image"].data[16:24])
            return (*xy, xy[0] + w, xy[1] + h)
        _, size, weight = q["font"]
        w = sum(self.WIDE.get(c, 0.66 if c.isupper() else 0.55) for c in q["text"]) * -size * (1.07 if weight == "bold" else 1)
        x = xy[0] - w if q["anchor"] == "ne" else xy[0]
        return round(x), xy[1], round(x + w), round(xy[1] - size * 1.2)


class Root:
    def __init__(self, size=(1920, 1080)):
        self.size, self.calls, self.at, self.place, self.bound = size, [], {}, "", {}

    def __getattr__(self, name):
        return lambda *a, **q: self.calls.append(name)

    def winfo_screenwidth(self):
        return self.size[0]

    def winfo_screenheight(self):
        return self.size[1]

    def winfo_x(self):
        return int(self.place.split("+")[1])

    def winfo_y(self):
        return int(self.place.split("+")[2])

    def attributes(self, k, v):
        self.at[k] = v

    def geometry(self, place):
        self.place = place

    def bind(self, what, do):
        self.bound[what] = do


def tk(size=(1920, 1080)):
    return types.SimpleNamespace(Tk=lambda: Root(size), Canvas=Canvas, PhotoImage=lambda master, data: types.SimpleNamespace(data=data))


@mock.patch.object(overlay.Window, "_unseen", lambda self: None)         # Windows' own, as in test_overlay_windows.py
@mock.patch.object(overlay.Window, "_quiet", lambda self: None)
class TheWindow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "teamdash", "overlay.json")

    def window(self, size=(1920, 1080), **q):
        return overlay.Window(self.path, tk=tk(size), **q)

    def size(self, w):
        return tuple(int(x) for x in w.root.place.split("+")[0].split("x"))

    def fits(self, w):
        """Nothing falls off the window, and no text runs into another one."""
        width, height = self.size(w)
        boxes = []
        for i, (kind, _, q) in w.c.items.items():
            x0, y0, x1, y1 = w.c.bbox(i)
            if kind == "text" and not q["text"]:
                continue
            self.assertTrue(x0 >= 0 and y0 >= 0 and x1 <= width and y1 <= height + 1, (q.get("text"), (x0, y0, x1, y1), (width, height)))
            if kind == "text":
                boxes.append((x0, y0, x1, y1, q["text"]))
        for k, a in enumerate(boxes):
            for b in boxes[:k]:
                self.assertFalse(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] - 3 and b[1] < a[3] - 3, (a, b))

    def test_everything_it_can_say_fits(self):
        long = [("brake 12 m later", {}), ("press the brake harder: 100 % instead of 88 %", {}),
                ("carry more speed: 184 km/h at the slowest point, not 176", {}),
                ("get to full throttle before the next corner: the other does", {"full_d": None}),
                ("get to full throttle 120 m sooner", {})]
        for size in ((1920, 1080), (2560, 1440), (5760, 1080), (1280, 720)):
            for text, mine in long:
                plan = against_bas(text)
                plan.analysis["corners"][0]["mine"].update(mine)
                plan.analysis["corners"][0]["n"] = 17
                live = LiveCoach(plan)
                w = self.window(size)
                w.draw({"mode": "pits"}, live)
                self.fits(w)
                w.draw({"mode": "out"}, live)
                self.fits(w)
                seen = set()
                for k, f in enumerate(play([JIM[0], JIM[0], BAS[0], BAS[0]], T0)):
                    live.update(f)
                    v = live.view
                    kind = (v["over"], v["text"], v["look"], bool(v["graph"]), v["dist"] and len(str(v["dist"])))
                    if kind not in seen or k % 600 == 0:
                        seen.add(kind)
                        w.held = (None, -1e9)
                        w.draw(v, live)
                        self.fits(w)
                self.assertGreater(len(seen), 8)
        for note in ("Nobody on the team has a clean lap here in this car yet.", "Declared wet: no coaching, the laps to compare with are dry ones.",
                     "The hub doesn't know this agent key.", "No answer from the hub (ConnectionRefusedError)."):
            w = self.window()
            w.draw({"mode": "note", "text": note}, None)
            self.fits(w)

    def test_out_of_the_way_with_only_the_gap(self):
        w, live = self.window(), LiveCoach(against_bas(BRAKE_LATER))
        self.assertEqual(w.root.at["-topmost"], True)
        frames = play([BAS[0], BAS[0]], T0)
        views = [(f.t, f.d, live.view) for f in frames if live.update(f) is not None]
        quiet = next(v for t, d, v in views if t > T0 + 40 and not v["text"])
        w.draw(quiet, live)
        self.assertEqual((self.size(w)[0] < 130, w.root.at["-alpha"]), (True, overlay.QUIET))
        x = w.root.winfo_x()
        w.draw(next(v for _, _, v in views if v["text"]), live)
        self.assertEqual((self.size(w)[0], w.root.at["-alpha"], w.root.winfo_x()), (600, overlay.LOUD, x))      # it grows to the right

    def test_only_what_changes_is_drawn_again(self):
        w, live = self.window(), LiveCoach(against_bas(BRAKE_LATER))
        counting = [dict(live.view) for f in play([BAS[0]], T0) if live.update(f) is not None and 310 < f.d < 325]
        self.assertGreater(len(counting), 10)
        for v in counting:
            w.draw(v, live)
        self.assertEqual(w.c.cleared, 1)
        bar, dist = w.c.items[w.bar][1], w.c.items[w.dist][2]["text"]
        self.assertAlmostEqual((bar[2] - bar[0]) / 568, counting[-1]["bar"], delta=0.001)
        self.assertEqual(dist, f"{counting[-1]['dist']} m")

    def test_the_gap_in_words_and_colour(self):
        w, live = self.window(), LiveCoach(Plan("gap", None, BAS[0], "Bas Tester"))
        quiet = {"mode": "drive", "over": "", "text": "", "good": False, "dist": None, "bar": None, "look": "", "graph": None}
        for gap, text, colour in ((None, "\u2013", overlay.INK), (0.314, "+0.31", overlay.BAD), (-0.314, "\u22120.31", overlay.GOOD),
                                  (-0.004, "0.00", overlay.INK)):
            w.held = (None, -1e9)
            w.draw({**quiet, "gap": gap}, live)
            self.assertEqual((w.c.items[w.gap][2]["text"], w.c.items[w.gap][2]["fill"]), (text, colour))

    def test_it_stays_where_you_put_it(self):
        w, live = self.window(), LiveCoach(against_bas())
        w.draw({"mode": "pits"}, live)
        self.assertEqual((w.root.winfo_x(), w.root.winfo_y()), (660, 54))             # in the middle, near the top
        self.assertFalse(os.path.exists(self.path))
        mouse = lambda x, y, **q: types.SimpleNamespace(x_root=x, y_root=y, **q)
        w.root.bound["<ButtonRelease-1>"](mouse(700, 60))                              # pressed elsewhere
        w.root.bound["<ButtonPress-1>"](mouse(700, 60))
        w.root.bound["<ButtonRelease-1>"](mouse(700, 60))                              # only a click
        self.assertEqual((w.xy, os.path.exists(self.path)), (None, False))
        w.root.bound["<ButtonPress-1>"](mouse(700, 60))
        w.root.bound["<B1-Motion>"](mouse(-290, 395))
        w.root.bound["<ButtonRelease-1>"](mouse(-300, 400))                            # its last move didn't come: Windows skips some when it's busy
        self.assertEqual(w.root.place.split("+", 1)[1], "-340+394")                   # a screen on the left
        again = self.window()
        again.draw({"mode": "pits"}, live)
        self.assertEqual((again.root.place, again.size), (w.root.place, 1.0))
        again.root.bound["<MouseWheel>"](mouse(0, 0, delta=120))
        again.draw({"mode": "pits"}, live)
        self.assertEqual((again.size, self.size(again)[0]), (1.05, 630))
        self.assertEqual((self.window().size, self.window().xy), (1.05, again.xy))

    def test_a_size_puts_it_back_in_its_first_place(self):
        os.makedirs(os.path.dirname(self.path))
        for text, size, xy in (('{"x": 5, "y": 6, "size": 1.5}', 1.5, (5, 6)), ("not json", 1.0, None), ('{"x": "5", "size": 99}', 1.0, None),
                               ("[]", 1.0, None)):
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(text)
            w = self.window()
            self.assertEqual((w.size, w.xy), (size, xy))
        w = overlay.Window(self.path, size=1.2, tk=tk())
        self.assertEqual((w.size, w.xy), (1.2, None))

    def test_gone_when_youre_out_of_the_car(self):
        w, live = self.window(), LiveCoach(against_bas())
        w.hide()
        before = w.root.calls.count("withdraw")
        w.draw({"mode": "pits"}, live)
        w.hide()
        w.hide()
        self.assertEqual((w.root.calls.count("deiconify"), w.root.calls.count("withdraw") - before), (1, 1))
        w.draw({"mode": "pits"}, live)
        self.assertEqual(w.root.calls.count("deiconify"), 2)

    def test_without_graphs(self):
        live = LiveCoach(against_bas(BRAKE_LATER))
        v = next(live.view for f in play([BAS[0]], T0) if live.update(f) is not None and live.view["graph"])
        heights = []
        for graphs in (True, False):
            w = self.window(graphs=graphs)
            w.draw(v, live)
            heights.append(self.size(w)[1])
        self.assertEqual((heights, sum(1 for k, _, _ in w.c.items.values() if k == "image")), ([232, 74], 0))


class Starting(unittest.TestCase):
    """What it says when it can't start."""

    def main(self, *args, **env):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"APPDATA": tmp, "TEAMDASH_KEY": "", **env}), \
                mock.patch.object(sys, "argv", ["overlay.py", *args]), mock.patch.object(overlay, "ONLY_ONE", 0):
            return quietly(overlay.main)[0]

    def test_without_a_hub(self):
        self.assertIn("start the agent once", self.main())
        self.assertIn("No answer from the hub at http://127.0.0.1:9", self.main("--try", "--hub", "http://127.0.0.1:9", "--key", "k"))

    def test_only_one(self):
        with overlay.socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            with mock.patch.object(overlay, "ONLY_ONE", s.getsockname()[1]), mock.patch.object(overlay, "start") as start, \
                    mock.patch.object(sys, "argv", ["overlay.py", "--hub", "http://h", "--key", "k"]):
                self.assertEqual(overlay.main(), "The overlay is already running.")
        start.assert_not_called()

    def test_a_port_windows_keeps_for_itself_is_no_second_overlay(self):
        taken = mock.MagicMock()
        taken.__enter__.return_value.bind.side_effect = PermissionError(errno.EACCES, "An attempt was made to access a socket ...")
        with mock.patch.object(overlay.socket, "socket", return_value=taken), mock.patch.object(overlay, "start", return_value=None) as start, \
                mock.patch.object(sys, "argv", ["overlay.py", "--hub", "http://h", "--key", "k"]):
            self.assertIsNone(overlay.main())
        start.assert_called_once()

    def test_against_someone_whatever_the_page_says(self):
        """Who gave --against and then chooses on the Coach page would wait for it in vain, so it says so as it starts."""
        said = {}
        for who in (None, "Bas", "self"):
            with mock.patch.multiple(overlay, **dict.fromkeys(("iracing", "Fetcher", "Overlay", "Window"), mock.DEFAULT)) as m, \
                    mock.patch.object(overlay.signal, "signal"), mock.patch.object(overlay, "ONLY_ONE", 0), \
                    mock.patch.object(sys, "argv", ["overlay.py", "--hub", "http://h", "--key", "k", *(["--against", who] if who else [])]):
                why_not, said[who] = quietly(overlay.main)
            self.assertIsNone(why_not)
            self.assertEqual(m["Fetcher"].call_args.args[1], who)
            self.assertTrue(said[who].endswith("overlay: stopped\n"))
        self.assertNotIn("Coach page", said[None])
        self.assertIn("overlay: it compares you with Bas (--against), whatever you choose on the Coach page\n", said["Bas"])
        self.assertIn("with your own best corners (--against)", said["self"])

    def test_the_agents_settings_as_windows_powershell_writes_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "agent.json")
            with open(path, "w", encoding="utf-8-sig") as f:
                json.dump({"hub": "http://hub", "key": "k", "name": "Jim"}, f)
            self.assertEqual(overlay.read_json(path)["hub"], "http://hub")

    def test_it_isnt_part_of_the_agent(self):
        """Its files aren't hashed: a change to them doesn't make every teammate's agent an old one."""
        import hub
        self.assertFalse({"overlay.py", "livecoach.py", "coach.py", "laps.py"} & set(hub.AGENT_FILES))
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in hub.AGENT_FILES:
            with open(os.path.join(root, name), encoding="utf-8") as f:
                self.assertNotRegex(f.read(), r"(?m)^\s*(from|import) (overlay|livecoach)\b")


if __name__ == "__main__":
    unittest.main()
