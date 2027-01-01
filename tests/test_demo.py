"""The demo (demo/): an answer's changes and back, its made-up laps, and the built site in a browser, from a plain file
server and in a folder, as GitHub Pages serves it.

    uv run demo/build_demo.py site
    DEMO_SITE=site uv run --group hub --group pages python -m unittest discover -s tests -p test_demo.py -v

Without DEMO_SITE the site itself is skipped; .github/workflows/demo.yml builds and tests it for every pull request."""
import datetime as dt
import functools
import http.server
import json
import os
import random
import re
import sys
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "demo"), os.path.join(ROOT, "tests")]

import build_demo                                             # noqa: E402
from lapmodel import STEP, Line                               # noqa: E402

SITE, FOLDER = os.environ.get("DEMO_SITE"), "/iracing-pitwall/"


def read(name, folder=SITE):
    with open(os.path.join(folder, name), encoding="utf-8") as f:
        return f.read()


class Changes(unittest.TestCase):
    def doc(self, rnd, depth=0):
        kind = rnd.random() if depth < 4 else 1
        if kind < 0.4:
            return {rnd.choice("abcdefgh"): self.doc(rnd, depth + 1) for _ in range(rnd.randrange(5))}
        if kind < 0.7:
            return [self.doc(rnd, depth + 1) for _ in range(rnd.randrange(4))]
        return rnd.choice([None, True, False, 0, 1, 1.0, 1.5, "", "x", "lap 3"])

    def mutated(self, rnd, v):
        if rnd.random() < 0.15:
            return self.doc(rnd, 2)
        if isinstance(v, dict):
            return {k: self.mutated(rnd, x) if rnd.random() < 0.5 else x for k, x in v.items() if rnd.random() < 0.9}
        return [self.mutated(rnd, x) for x in v] if isinstance(v, list) else v

    def test_there_and_back(self):
        for seed in range(2000):
            rnd = random.Random(seed)
            a = self.doc(rnd)
            b = self.mutated(rnd, a)
            d = json.loads(build_demo.dump(build_demo.diff(a, b)))     # as the page reads it
            self.assertEqual(build_demo.sort(build_demo.changed(a, d)), build_demo.sort(b), seed)      # as text: 1 isn't true

    def test_only_what_changed_is_kept(self):
        a = {"lap": 3, "cars": [{"pct": 0.1, "name": "a"}, {"pct": 0.2, "name": "b"}], "old": 1}
        b = {"lap": 3, "cars": [{"pct": 0.1, "name": "a"}, {"pct": 0.3, "name": "b"}]}
        self.assertEqual(build_demo.diff(a, b), {"d": {"cars": {"l": {"1": {"d": {"pct": {"s": 0.3}}}}}}, "x": ["old"]})

    def test_a_question_in_any_order(self):
        q = build_demo.question
        self.assertEqual(q("/api/coach?track=vir%202022&driver=Jim&team=1"), q("/api/coach?driver=Jim&track=vir+2022"))
        self.assertNotEqual(q("/api/setup?a=1"), q("/api/setup?a=1&b=none"))

    def test_nothing_from_elsewhere(self):
        v = {"art": {"folders": ["x"]}, "rows": [{"logo": "https://x/y.png", "car": "a"}]}
        self.assertEqual(build_demo.own_files_only(v), {"art": None, "rows": [{"logo": None, "car": "a"}]})

    def test_the_race_was_last_saturday(self):
        for h in range(24 * 15):
            now = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(hours=h)
            t = dt.datetime.fromtimestamp(build_demo.last_saturday(now), dt.timezone.utc)
            self.assertEqual((t.weekday(), t.hour, t.minute), (5, 14, 5))
            self.assertTrue(dt.timedelta(hours=4) <= now - t < dt.timedelta(days=7, hours=4), now)


class MadeUpLaps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "simulate_vir.json"), encoding="utf-8") as f:
            cls.line = Line([tuple(p) for p in json.load(f)["points"]])
        cls.grip = cls.line.grip_for(104.3)
        cls.lap = cls.line.drive(cls.grip)

    def test_a_lap_as_a_gt3_drives_it(self):
        x = self.lap
        self.assertAlmostEqual(x["t"][-1], 104.3, delta=0.01)
        self.assertEqual({len(v) for v in x.values()}, {self.line.n})
        self.assertTrue(70 < min(x["v"]) < 100 and 250 < max(x["v"]) < 290, (min(x["v"]), max(x["v"])))
        self.assertTrue(max(abs(a) for a in x["ay"]) < 2.8 and -2.8 < min(x["ax"]) < -1.4, "the tyres hold it")
        self.assertFalse(any(b > 20 and t > 60 for b, t in zip(x["brk"], x["thr"])), "on the brakes and the throttle at once")

    def test_who_is_worse_in_one_corner_loses_it_there(self):
        a, b = round(2500 / STEP), round(2980 / STEP)
        slow = self.line.drive(self.grip, [(a, b, {"grip": 0.985, "brake": 0.9, "wait": 70})])
        behind = [x - y for x, y in zip(slow["t"], self.lap["t"])]
        self.assertAlmostEqual(behind[a - 50], 0, delta=0.005)
        self.assertGreater(behind[b + 300] - behind[a - 50], 0.3)


@unittest.skipUnless(SITE, "no DEMO_SITE: see the top of tests/test_demo.py")
class Site(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pagerace import Browser
        from test_pages import TITLE

        class Files(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def translate_path(self, p):                      # the site is a folder of its host: nothing else is there
                return super().translate_path(p[len(FOLDER) - 1:] if p.startswith(FOLDER) else "/not-there")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Files, directory=os.path.abspath(SITE)))
        cls.addClassCleanup(srv.server_close)
        cls.addClassCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cls.url, cls.titles = f"http://127.0.0.1:{srv.server_address[1]}{FOLDER}", TITLE
        cls.browser = Browser()
        cls.addClassCleanup(cls.browser.close)
        cls.lines = json.loads(read("race.json"))

    def setUp(self):
        self.browser.errors.clear()
        self.wrong = []                                       # what the browser complains about, and every request elsewhere

    def tearDown(self):
        self.assertEqual(self.browser.errors + self.wrong, [])

    def open(self, **options):
        page = self.browser.page(self.url, login=False, **options)
        self.addCleanup(page.context.close)
        page.on("console", lambda m: self.wrong.append(m.text[:300]) if m.type in ("error", "warning") else None)
        page.on("request", lambda r: self.wrong.append(r.url[:200]) if not r.url.startswith((self.url, "data:", "blob:")) else None)
        page.goto(self.url)
        page.wait_for_selector("#app .keyp")
        return page

    def until(self, page, what):
        """Playwright's own wait needs eval, which the page's rules forbid."""
        for _ in range(80):
            if page.evaluate(what):
                return
            page.wait_for_timeout(100)
        self.fail(f"not in 8 s: {what}")

    def go(self, page, tab):
        page.evaluate(f"location.hash = '#{tab}'")
        page.wait_for_selector(f"#app .team:text-is('{self.titles[tab]}')")

    def test_its_files_hold_nothing_private(self):
        answers = {x["f"] for x in self.lines if x["k"] == "file"}
        self.assertEqual(set(os.listdir(SITE)), {"index.html", "race.json", "inter.woff2", "icon-192.png", "preview.png"} | answers)
        for name in answers | {"race.json"}:
            text = read(name)
            for what in ("/Users/", "/home/", r"\\Users\\", r"[\w.]+@[\w-]+\.\w", r"\.ts\.net"):
                self.assertNotRegex(text, what, name)
            self.assertLessEqual(set(re.findall(r'https?://([^/"]+)', text)), {"members-assets.iracing.com", "support.iracing.com"}, "where iRacing's lists come from")
        once = {x["u"]: x["v"] for x in self.lines if x["k"] == "once"}
        self.assertEqual({x["track"] for x in once["/api/sessions?"]["sessions"]}, {"Virginia International Raceway - Full Course"}, "a real track's shape")

    def test_the_page_is_the_apps(self):
        app, site = read("dashboard.html", ROOT).split("\n"), read("index.html")
        here = set(site.split("\n"))
        self.assertEqual([x[:28] for x in app if x not in here],
                         ['<link rel="manifest" href="/', '<link rel="apple-touch-icon"', "<title>Team dashboard</title>"[:28], '@font-face{font-family:"Inte'])
        self.assertNotRegex(site, "%[A-Z]+%")

    def test_every_page_and_every_choice(self):
        page = self.open()
        for tab in self.titles:
            self.go(page, tab)
            page.wait_for_timeout(500)                        # some pages fetch in steps
            text = page.inner_text("#app")
            self.assertGreater(len(text), 500, tab)
            self.assertNotRegex(text, "(?i)in the demo|no answer|log in to", tab)
            picks = page.locator("#app select[id]").all() if tab in ("compare", "coach", "setups") else []
            for box in [x.get_attribute("id") for x in picks]:
                for v in page.evaluate("id => [...document.getElementById(id).options].map(o => o.value)", box):
                    page.select_option(f"#{box}", v)
                    page.wait_for_timeout(60)
                    self.assertNotIn("in the demo", page.inner_text("#app"), f"{tab}: {box} {v}")

    def test_it_fits_every_screen(self):
        page = self.open()
        for width in (360, 412, 768, 1280):
            page.set_viewport_size({"width": width, "height": 800})
            for tab in self.titles:
                self.go(page, tab)
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, f"#{tab} at {width} px")

    def test_the_buttons_go_where_they_say(self):
        page = self.open()
        self.assertEqual(page.locator(".boxbar").count(), 0)
        page.click("#demo button:has-text('Box this lap')")
        page.wait_for_selector(".boxbar:has-text('BOX THIS LAP')", timeout=8000)
        page.click("#demo button:has-text('Pit stop')")
        page.wait_for_selector("#app .top:has-text('in pit lane')", timeout=8000)
        self.assertIn("Bas", page.inner_text("#app .dstrip .who"))
        self.go(page, "coach")
        page.click("#demo button:has-text('Back on track')")
        page.wait_for_selector("#app .dstrip .who:has-text('Jim')", timeout=8000)
        self.until(page, "!/in pit lane/.test(document.querySelector('#app .top').innerText)")
        page.wait_for_selector("#app .keyp:has-text('Box in')")

    def test_it_says_what_was_recorded(self):
        page, rnd = self.open(), random.Random(4)
        for first in [x for x in self.lines if x["k"] == "live"]:
            steps, at, v = [x for x in self.lines if x["k"] == "step" and x["u"] == first["u"]], {0: first["v"]}, first["v"]
            for x in steps:
                v = at[x["t"]] = build_demo.changed(v, x["d"])
            self.assertGreater(len(at), 50)
            for t in rnd.sample(sorted(at), 12):              # also back in time
                self.assertEqual(json.loads(page.evaluate("([u, t]) => JSON.stringify(demo.at(u, t))", [first["u"], t])), at[t], f"{first['u']} at {t} s")

    def test_at_the_end_it_starts_again(self):
        page = self.open()
        left = lambda: functools.reduce(lambda s, x: 60 * s + int(x), re.search(r"time left\s*([\d:]+)", page.inner_text("#app"))[1].split(":"), 0)
        end = max(x["t"] for x in self.lines if x["k"] == "step")
        page.evaluate("s => demo.go(s)", end - 1)
        page.wait_for_timeout(1000)
        last = left()
        self.until(page, "demo.second() < 20")
        page.wait_for_timeout(2500)
        self.assertAlmostEqual(left() - last, end - page.evaluate("demo.second()"), delta=5)
        self.assertEqual(page.locator(".banner.off, .frozen").count(), 0)

    def test_nothing_is_saved_or_downloaded(self):
        page = self.open()
        self.go(page, "plan")
        page.click("[data-follow], #app :is(input[type=checkbox],button)[id*=live]")
        page.wait_for_selector(".toast.show:has-text('This is a demo: nothing is saved.'), .banner:has-text('This is a demo: nothing is saved.')")
        self.go(page, "setupfiles")
        page.click("#app a:text-is('Download') >> nth=0")
        page.wait_for_selector(".toast.show:has-text('nothing to download')")
        self.assertTrue(page.url.startswith(self.url))

    def test_the_card_on_a_phone(self):
        page = self.open(width=390, height=844, has_touch=True)
        for name in ("Box this lap", "Trackmap"):
            self.assertTrue(page.locator("#demo").is_visible())
            page.click(f"#demo :is(a,button):has-text('{name}')")
            self.assertFalse(page.locator("#demo").is_visible(), "out of the way")
            page.click("#demo-open")
        page.click("#demo .x")
        self.go(page, "race")
        page.click("#bar >> text=More")                       # the menu lies over the demo's button
        page.wait_for_timeout(300)
        self.assertEqual(page.evaluate("(() => { const r = document.getElementById('demo-open').getBoundingClientRect(); return !!document.elementFromPoint(r.x + 9, r.y + 9).closest('#sheet'); })()"), True)


if __name__ == "__main__":
    unittest.main()
