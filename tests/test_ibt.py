"""ibt.py: laps from .ibt files, the same as the dashboard's Compare laps reads them (the page's own
code runs on the same files under node, when there is one)."""
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import ibt                                    # noqa: E402
import ibtfile                                # noqa: E402
from laps import STEP, lap_id, validate      # noqa: E402

NODE = shutil.which("node")
RUNNER = """
const fs = require("fs"), path = require("path");
const p = process.argv[2], buf = fs.readFileSync(p);
const file = {name: path.basename(p), size: buf.length, slice: (a, b) => ({arrayBuffer: async () => {
  const s = buf.subarray(a, Math.min(b, buf.length)); return s.buffer.slice(s.byteOffset, s.byteOffset + s.length); }})};
const out = process.argv[3] === "numbers"
  ? JSON.parse(fs.readFileSync(p, "utf8")).map(([x, n]) => n === "round" ? Math.round(x) : +x.toFixed(n))
  : null;
if (out) process.stdout.write(JSON.stringify(out));
else ibtRead(file).then(o => process.stdout.write(JSON.stringify(o)), e => { process.stderr.write(String(e.message)); process.exit(2); });
"""


def page_js():
    """The page's .ibt reader: dashboard.html from IBT_CH to the end of cmpGrid."""
    with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
        html = f.read()
    return html[html.index("const IBT_CH = {"):html.index("\nlet cmpLaps = null")]


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name="a.ibt", **kw):
        rows, truth = ibtfile.drive(**{k: v for k, v in kw.items() if k not in ("closed", "yaml_text")})
        path = ibtfile.write(os.path.join(self.dir, name), rows, closed=kw.get("closed", True),
                             yaml_text=kw.get("yaml_text"))
        return path, truth


class ReadLaps(Files):
    def test_every_lap_line_to_line_with_its_time(self):
        path, truth = self.write(laps=5, pace={3: 1.05, 4: 0.96})
        info, laps = ibt.read(path)
        self.assertEqual([lap["lap"] for lap in laps], [2, 3, 4, 5, 6])         # not the out-lap from the pits
        self.assertEqual((info["driver"], info["driver_id"], info["car_path"], info["track_path"], info["track_len_m"]),
                         ("Bas Tester", 123456, "ferrari296gt3", "virginia 2022 full", ibtfile.L))
        for lap in laps:
            start, time = truth[lap["lap"]]
            self.assertAlmostEqual(lap["lap_time"], time, delta=0.01)
            self.assertAlmostEqual(lap["t_start"], start, delta=0.01)
            self.assertEqual(len(lap["ch"]["t"]), int(ibtfile.L // STEP) + 1)
            self.assertLess(lap["ch"]["t"][0], 0.05)
            self.assertAlmostEqual(lap["ch"]["t"][-1], time, delta=0.05)
            self.assertEqual(set(lap["ch"]), {"t", "v", "thr", "brk", "gear", "steer", "ax", "ay", "lat", "lon"})
            self.assertEqual((lap["session_type"], lap["file"], lap["step"]), ("Offline Testing", "a.ibt", STEP))
            validate(lap)                                                      # as the hub takes it
        self.assertGreater(laps[1]["lap_time"], laps[0]["lap_time"] + 2)       # pace: slower, then faster
        self.assertLess(laps[2]["lap_time"], laps[0]["lap_time"] - 1)
        self.assertEqual(len({lap_id(validate(lap)) for lap in laps}), 5)

    def test_pit_road_a_reset_and_a_gap_spoil_only_their_laps(self):
        path, truth = self.write(laps=7, reset={3: 0.1}, gap={5: 1.0}, through={6})
        _, laps = ibt.read(path)
        # 3 jumped, 5 has a second missing, 6 ends on pit road and 7 starts there
        self.assertEqual([lap["lap"] for lap in laps], [2, 4, 8])
        for lap in laps:
            self.assertAlmostEqual(lap["lap_time"], truth[lap["lap"]][1], delta=0.01)

    def test_off_the_track_and_incidents_are_counted(self):
        path, _ = self.write(laps=4, off={3: 2.0}, incident={4: 4})
        _, laps = ibt.read(path)
        by = {lap["lap"]: lap for lap in laps}
        self.assertAlmostEqual(by[3]["off_s"], 2.0, delta=0.1)
        self.assertEqual((by[4]["incidents"], by[2]["incidents"], by[2]["off_s"]), (4, 0, 0))
        self.assertEqual([n for n, lap in sorted(by.items()) if ibt.clean(lap)], [2, 5])

    def test_a_file_iracing_did_not_close(self):
        path, _ = self.write(laps=2, closed=False)
        self.assertFalse(ibt.closed(path))
        self.assertEqual([lap["lap"] for lap in ibt.read(path)[1]], [2, 3])  # read as far as it goes
        self.assertTrue(ibt.closed(self.write("b.ibt", laps=2)[0]))

    def test_read_in_slices_the_same_as_whole(self):
        path, _ = self.write(laps=3)
        whole = ibt.read(path)
        old = ibt.CHUNK
        ibt.CHUNK = 5000                       # a few records at a time
        try:
            self.assertEqual(ibt.read(path), whole)
        finally:
            ibt.CHUNK = old

    def test_no_gps_no_line(self):
        _, laps = ibt.read(self.write(laps=2, gps=False)[0])
        self.assertNotIn("lat", laps[0]["ch"])
        self.assertNotIn("lon", laps[0]["ch"])

    def test_what_is_not_an_ibt(self):
        bad = os.path.join(self.dir, "x.ibt")
        with open(bad, "wb") as f:
            f.write(b"hello" * 100)
        with self.assertRaisesRegex(ibt.IbtError, "not an iRacing telemetry file"):
            ibt.read(bad)
        self.assertFalse(ibt.closed(bad))
        rows, _ = ibtfile.drive(laps=1)
        no_speed = [v for v in ibtfile.VARS if v[0] != "Speed"]
        path = ibtfile.write(os.path.join(self.dir, "y.ibt"), rows, var_list=no_speed)
        with self.assertRaisesRegex(ibt.IbtError, "has no v"):
            ibt.read(path)
        path = ibtfile.write(os.path.join(self.dir, "z.ibt"), rows, yaml_text="---\nWeekendInfo:\n TrackName: x\n...\n")
        with self.assertRaisesRegex(ibt.IbtError, "which track"):
            ibt.read(path)

    def test_a_driver_s_name_in_windows_1252(self):
        path, _ = self.write(laps=1, yaml_text=ibtfile.yaml(driver="José Müller"))
        self.assertEqual(ibt.read(path)[0]["driver"], "José Müller")


@unittest.skipUnless(NODE, "no node: the page's code can't run here")
class SameAsThePage(Files):
    """The dashboard's own ibtRead and cmpGrid (dashboard.html) on the same files: the same laps,
    number for number, so a lap sent by an agent and the same lap added by hand are one lap."""

    def run_page(self, path, mode="file"):
        runner = os.path.join(self.dir, "runner.js")
        with open(runner, "w", encoding="utf-8") as f:
            f.write(page_js() + RUNNER)
        r = subprocess.run([NODE, runner, path, mode], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            return {"error": r.stderr.strip()}
        return json.loads(r.stdout)

    def ours(self, path):
        try:
            info, laps = ibt.read(path)
        except ibt.IbtError as e:
            return {"error": str(e)}
        return json.loads(json.dumps({"info": info, "laps": laps}))

    def test_the_same_laps_as_the_page(self):
        files = [self.write("a.ibt", laps=6, pace={3: 1.04, 5: 0.97}, off={3: 2.0}, incident={4: 2},
                            through={6}, reset={5: 0.1})[0],
                 self.write("b.ibt", laps=2, closed=False, gps=False,
                            yaml_text=ibtfile.yaml(driver="José Müller", sub=90857538, session_type="Race"))[0]]
        for path in files:
            page, ours = self.run_page(path), self.ours(path)
            self.assertIn("laps", ours)
            self.assertEqual(ours, page, os.path.basename(path))

    def test_the_same_errors_as_the_page(self):
        rows, _ = ibtfile.drive(laps=1)
        path = ibtfile.write(os.path.join(self.dir, "y.ibt"), rows, var_list=[v for v in ibtfile.VARS if v[0] != "Brake"])
        self.assertEqual(self.ours(path), self.run_page(path))

    def test_the_same_rounding_as_the_page(self):
        """toFixed takes a tie away from zero, Python's round() the even one; Math.round goes up."""
        nums = [[x, n] for x in (0.5, 1.5, 2.5, -0.5, -1.5, -2.5, 0.0625, -0.0625, 0.125, 2.675, 1.005, 1234.5675,
                                 36.56820005, -79.20670005, 0.15, 0.25, 0.35, 1e-9, -1e-9, 299.95)
                for n in (0, 1, 2, 3, 7)] + [[x, "round"] for x in (0.5, 1.5, 2.5, -0.5, -1.5, -2.5, 0.49999999999999994)]
        src = os.path.join(self.dir, "nums.json")
        with open(src, "w", encoding="utf-8") as f:
            json.dump(nums, f)
        page = self.run_page(src, "numbers")
        ours = [ibt._round(x) if n == "round" else ibt._fixed(x, n) for x, n in nums]
        self.assertEqual(ours, page)


class Header(Files):
    def test_the_record_count_says_whether_iracing_closed_it(self):
        path, _ = self.write(laps=1)
        with open(path, "r+b") as f:
            f.seek(140)
            n = struct.unpack("<i", f.read(4))[0]
            self.assertGreater(n, 0)
            f.seek(140)
            f.write(struct.pack("<i", n * 10))          # more than there are: as if it isn't closed
        self.assertFalse(ibt.closed(path))
        self.assertEqual([lap["lap"] for lap in ibt.read(path)[1]], [2])


if __name__ == "__main__":
    unittest.main()
