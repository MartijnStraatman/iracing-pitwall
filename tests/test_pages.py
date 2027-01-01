"""The dashboard in a real browser: every page still has its parts, fits every screen, updates without a
wrong draw, and says so when the agents stop or the race is over.

    uv run --group hub --group pages playwright install --only-shell chromium      # once
    uv run --group hub --group pages python -m unittest discover -s tests -p test_pages.py -v

Skipped without Playwright and its browser, unless $PAGES_REQUIRED is set (as on GitHub).

What PARTS, WORDS, CHARTS and TABLES list must be on its page, else test_nothing_got_lost fails. Was it removed or renamed on
purpose, and does the owner agree (CONTRIBUTING.md)? Then change the list here too, in the same pull
request. A new part goes on the list, so it can't get lost either."""
import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import simulate_team                                   # noqa: E402
from pagerace import Browser, LiveRace, open_hub, season_start       # noqa: E402
from hub import Hub                                    # noqa: E402
from schedpdf import schedule_pdf                      # noqa: E402

MENU = ["Home", "Car", "Trackmap", "Rival stops", "Stint plan", "Coach", "Compare laps", "Driver stats", "Setups", "Handling", "Sessions",
        "Fuel data", "demo"]
TITLE = {"home": "Home", "team": "Car #10", "race": "Trackmap", "field": "Rival stops", "report": "Rival stops", "plan": "Stint plan",
         "coach": "Coach", "compare": "Compare laps", "drivers": "Driver stats", "setups": "Setups", "handling": "Handling", "sessions": "Sessions", "fuel": "Fuel data",
         "account": "Team and account"}

# headings, tiles, buttons and fields during a race: a label on the page starts with it
PARTS = {
    "home": ["Recent sessions"],
    "team": ["Fuel", "Box in", "Next stop", "Fuel per lap", "Lap time", "Fuel to finish", "If you stop now", "One stop fewer",
             "Stint plan", "Follow in the race", "Where we come out of a stop", "Rivals in our class", "Laps", "Stints", "Drivers",
             "Pit stops", "Last laps"],
    "race": ["Bigger map"],
    "field": ["Now", "How accurate", "Predictions scored", "Mean error", "Exact lap", "Within ±1 lap", "Recent stops"],
    "report": ["Now", "How accurate", "Fuel stops: mean error", "Bias", "Exact lap", "Within ±1 lap", "Final stops in the window",
               "Accuracy per type of stop", "Per-car fuel learning", "Fuel stops: accuracy vs. how far ahead", "Per car",
               "Every stop", "Fuel model check on our car", "Prediction history per car"],
    "plan": ["The whole season", "Dry", "Wet", "New plan", "Delete", "Green flag", "Race length", "Follow in the race", "Laps", "Stops", "One stop fewer",
             "Stints", "Drivers in the dry", "Add", "Race numbers and limits", "Tank", "Stop with a full tank", "Formation lap",
             "Left at a stop", "Spare at the finish", "Most stints in a row", "Fewest laps per driver"],
    "coach": ["Track", "Driver", "Compare with", "Where the time goes", "Your best lap", "Your best corners in one lap", "Their best lap",
              "Every corner", "My lap files", "Add a lap file"],
    "compare": ["Add .ibt files", "Track", "Lap A", "Lap B", "Time", "Speed", "Laps on the hub"],
    "drivers": ["Races", "Practice", "All sessions", "Best lap per track", "Best", "Average", "Per race"],
    "setups": ["Track", "Driver", "Setups driven here", "What differs", "Setup A", "Setup B", "Lap times on both", "Every option of both"],
    "handling": ["Track", "Driver", "Setup A", "Setup B", "Front: extra steering", "Rear: slip", "The setup or the driving?", "Corner by corner", "Ride height, brakes and tyres"],
    "sessions": ["Trackmap", "Rival stops"],
    "fuel": ["Track", "Car", "Fuel per lap (VRS)", "Tank (every track)", "Add", "Overview", "Tanks per car model", "Settings", "Save settings"],
    "account": ["You: demo", "Change your password", "Log out", "Notifications in", "Your agent key", "New key", "Team BP-Racing",
                "Leave the team", "Invite a teammate", "Make an invite link", "The team's agent keys", "New key for the whole team",
                "Name", "Rename", "Teams on this hub", "Add a team"],
}
# under the title of every page in the menu's Setup group
EXPERIMENTAL = "Experimental: these numbers and suggestions can be wrong. Keep your old setup, and test a change in practice, never first in a race."
# words anywhere on the page: the lines above, beside and under all that
WORDS = {
    "home": ["Live now", "driving", "Open Car", "next in the season · ", "Circuit Paul Ricard", "week 3 of 6", "Pick your start", "All sessions"],
    "team": ["time left", "lap 3", "pos P", "live", "window L", "pit menu", "driving now", "this stint", "since lap", "incidents (team)",
             "limit 17x", "watching", "race avg", "Next: Jim after lap", "stop now", "box at lap", "our plan"],
    "race": ["time left", "leader on lap", "us after a stop now", "leader", "behind us", "in the pit lane", "start/finish"],
    "field": ["time left", "leader finishes after lap", "fill rate", "No fuel data for", "download the events"],
    "report": ["predictions", "predicted stop lap", "actual stop"],
    "plan": ["next in the season · week 3 of 6", "Pick a start to plan it", "iRacing's schedule", "no message for", "now"],
    "coach": ["Work on this first", "Corner 1: ", "Grades", "Habits", "It costs", "Get to full throttle", "Brake 12 m later", "Speed (km/h)", "Throttle (%)", "Brake (%)"],
    "setups": [EXPERIMENTAL, "high_downforce_endurance (2)", "changed since saved", "Rear ARB setting", "on the wheel, as driven", "49.50 %",
               "other options in the garage are the same", "Different because of this or the fuel", "doesn't prove a better setup", "Fuel at the line"],
    "handling": [EXPERIMENTAL, "7 laps, fuel 80 L", "Not the same for A and B", "the car pushes (understeer)", "The rear slides more", "B more", "B less", "what chance gives", "± ",
                 "not a slow corner's against a fast one's", "No teammate has 5 laps on setup A", "Slow corners", "Medium corners", "Fast corners", "Marked on the map: where A and B clearly differ",
                 "Front ride height", "Lowest under the splitter", "ABS at work", "Left front tyre", "kPa"],
    "compare": ["Alt+L", "drop them on this page", "is 0.682 s faster than", "loses most"],
}
# charts and maps
CHARTS = {"team": 2, "race": 1, "report": 6, "coach": 5, "compare": 2, "drivers": 2, "handling": 11}
# every table's columns
TABLES = {
    "team": [["Stint", "Driver", "Laps", "Around"], ["Stop", "Pit loss", "Position", "Around us"],
             ["Class", "Car", "Next stop", "Window", "Laps to stop", "Stops"], ["#", "Driver", "Laps", "Avg lap", "Best", "L/lap", "Inc"],
             ["Lap", "Driver", "Pit lane", "Stationary", "Fuel added"], ["Lap", "Driver", "Time", "Fuel"]],
    "race": [["P", "Car", "Gap", "Int", "Last", "Best", "Avg", "Last 5 avg", "Top speed km/h", "Laps", "Pit stops"]],
    "field": [["P", "Car", "Usable tank", "Lap", "Fuel est. (L)", "Next stop", "Window", "Laps to stop", "Stops", "Last stop: 10 laps out",
               "5 laps out", "1 lap out"],
              ["Car", "Lap", "Stationary", "Fuel added (est.)", "At stint start", "10 laps out", "5 laps out", "1 lap out"]],
    "report": [["Stop type", "Stops", "Predictions", "Mean abs error", "Bias", "Exact lap", "Within ±1", "In window"],
               ["Car", "Fuel/lap", "Usable tank", "Stops", "Scored (fuel)", "MAE", "Bias", "Worst"],
               ["Race time", "Car", "Lap", "Stationary", "Pit lane", "Fuel left (est.)", "Added (est.)"]],
    "plan": [["Week", "Track", "Races (your time)"], ["Stint", "Time", "Driver", "Laps", "Fuel at the stop"], ["Driver", "Lap time", "Fuel per lap", "Here from", "Until"]],
    "coach": [["Corner", "Time (s)", "Way in", "Way out", "Slowest", "Brake from", "Hardest brake", "Full throttle from"]],
    "compare": [["Corner", "Time (s)", "Brake point", "Speed at braking", "Peak brake", "Apex speed", "Full throttle", "Exit speed",
                 "Top speed after"], ["Track", "Driver", "Lap", "Time", "Session"]],
    "drivers": [["Driver", "Best", "Gap", "Average", "Laps"], ["Sector"]],
    "setups": [["Setup", "Driver", "Clean laps", "Best", "Typical", "Fuel (L)", "Track (°C)", "Last driven"], ["Option", "A", "B"], ["Typical lap", "A", "B"]],
    "handling": [["Corners", "Way in", "Middle", "Way out"], ["Corner", "Extra steering (°/g)", "Rear slip (°/g)"], ["Over the whole lap", "A", "B"]],
    "sessions": [["Session", "Drivers", "Laps", "Stops", "Best lap"]],
    "fuel": [["Car", "Fuel per lap", "Tank", "Laps / tank"], ["Car", "Tank (L)", "Usable (L)", "Fill rate (L/s)", "Tracks"]],
    "account": [["When", "Email", "Push"], ["Member", "Role", "Since"], ["Key", "Starts", "Made", "Last used"], ["Team", "Members", "Owners"]],
}
LABELS = """() => [...document.querySelectorAll('#app :is(h1,h2,h3,.k,button,.btn,label,summary,.team)')].filter(x => x.offsetParent)
    .map(x => x.textContent.trim().replace(/\\s+/g, ' '))"""
CHART = """() => [...document.querySelectorAll('#app svg')].filter(x => x.getBoundingClientRect().width > 60).length"""
COLUMNS = """() => [...document.querySelectorAll('#app table')].map(t => [...t.querySelectorAll('th')].map(x => x.textContent.trim()))"""
BROKEN = """() => [...document.querySelectorAll('.tag')].filter(x => x.getClientRects().length > 1).map(x => x.textContent.trim())"""

# each draw() against the same HTML written from scratch: what the smooth updates left must be equal
WATCH = """() => {
  window.T = {draws: 0, wrong: []};
  const flat = root => {
    const c = root.cloneNode(true);
    c.querySelectorAll('[data-n],[data-t]').forEach(x => x.textContent = '');       // still on their way to the new value
    c.querySelectorAll('[style=""]').forEach(x => x.removeAttribute('style'));
    const f = x => x.nodeType === 3 ? x.nodeValue : x.nodeType !== 1 ? '' :
      `<${x.nodeName} ${[...x.attributes].map(a => a.name + '=' + a.value).sort().join(' ')}>${[...x.childNodes].map(f).join('')}</>`;
    return [...c.childNodes].map(f).join('');
  };
  const real = draw;
  draw = (root, html, animate) => {
    real(root, html, animate);
    T.draws++;
    const t = document.createElement('div');
    t.innerHTML = html;
    const a = flat(root), b = flat(t);
    if (a !== b) { let i = 0; while (a[i] === b[i]) i++; T.wrong.push(a.slice(i - 60, i + 60) + ' <> ' + b.slice(i - 60, i + 60)); }
  };
}"""

browser = race = None


def setUpModule():
    global browser, race
    try:
        browser = Browser()
    except Exception as e:                      # no Playwright, or not its browser
        if os.environ.get("PAGES_REQUIRED"):
            raise
        raise unittest.SkipTest(f"no browser to test with ({type(e).__name__}): see the top of tests/test_pages.py")
    race = LiveRace()


def tearDownModule():
    if race:
        race.close()
    if browser:
        browser.close()


class Pages(unittest.TestCase):
    def setUp(self):
        browser.errors.clear()

    def tearDown(self):
        self.assertEqual(browser.errors, [], "errors in the page's script")

    def open(self, url, tab, **options):
        page = browser.page(url, **options)
        self.addCleanup(page.context.close)
        page.goto(f"{url}/#{tab}")
        self.loaded(page, tab)
        return page

    def loaded(self, page, tab):
        page.wait_for_selector(f"#app .team:text-is('{TITLE[tab]}')")

    def go(self, page, tab):
        page.evaluate(f"location.hash = '#{tab}'")
        self.loaded(page, tab)


class Page1DuringTheRace(Pages):
    """In real time from 1:01 into the simulated race. (The classes run in the order of their names.)"""

    def test_nothing_got_lost(self):
        self.assertEqual(set(PARTS), set(TITLE), "every page has its list")
        page = self.open(race.url, "team")
        for tab in TITLE:
            self.go(page, tab)
            if tab == "race":                          # the leaderboard with all its columns
                page.click("[data-rsz]")
            for what, missing in (("part", self.no_part), ("words", self.no_words), ("column", self.no_column), ("chart", self.no_chart)):
                for _ in range(25):                    # some pages fetch in steps
                    lost = missing(page, tab)
                    if not lost:
                        break
                    page.wait_for_timeout(200)
                with self.subTest(page=TITLE[tab], what=what):
                    self.assertEqual(lost, [], f"gone from {TITLE[tab]} (#{tab}). Removed on purpose? See the top of tests/test_pages.py")

    def no_part(self, page, tab):
        have = [h.casefold() for h in page.evaluate(LABELS)]
        return [w for w in PARTS[tab] if not any(h.startswith(w.casefold()) for h in have)]

    def no_words(self, page, tab):
        text = " ".join(page.inner_text("#app").split()).casefold()
        return [w for w in WORDS.get(tab, []) if w.casefold() not in text]

    def no_column(self, page, tab):
        """The columns missing from the table that's most like it."""
        have, out = page.evaluate(COLUMNS), []
        for want in TABLES.get(tab, []):
            out += min(([c for c in want if c not in h] for h in have or [[]]), key=len)
        return out

    def no_chart(self, page, tab):
        n = page.evaluate(CHART)
        return [f"{CHARTS[tab] - n} of {CHARTS[tab]} charts"] if n < CHARTS.get(tab, 0) else []

    def test_the_menu_opens_every_page(self):
        page = self.open(race.url, "home")
        self.assertEqual([x.strip() for x in page.locator("#side .navl").all_inner_texts()], MENU)
        for link in page.locator("#side .navl").all():
            tab = link.get_attribute("data-tab")
            link.click()
            self.loaded(page, tab)
            self.assertEqual(page.locator("#side .navl.on").get_attribute("data-tab"), tab)

    def test_the_setup_pages_say_theyre_experimental(self):
        page = self.open(race.url, "setups")
        for menu in ("#side", "#sheet"):
            group = page.locator(f"{menu} .navg:has-text('Setup')")
            self.assertEqual(group.text_content(), "Setupexperimental")
        for tab in page.evaluate("MENU.find(g => g[0] === 'Setup')[1]"):
            self.go(page, tab)
            self.assertEqual(page.locator("#app .top .tag").inner_text(), "Experimental")
            self.assertEqual(page.locator("#app .expnote").inner_text(), EXPERIMENTAL)
        for tab in ("home", "team", "coach"):                          # and nothing of it anywhere else
            self.go(page, tab)
            self.assertNotIn("experimental", page.inner_text("#app").casefold())

    def test_two_setups_side_by_side(self):
        page = self.open(race.url, "setups")
        page.wait_for_selector("#suA")
        first = lambda: page.locator(".suab").first.locator("tr").nth(1).inner_text().split()
        self.assertEqual(first()[-2:], ["1", "3"])
        other = page.input_value("#suB")
        page.select_option("#suA", other)                              # the same twice: they change places
        page.wait_for_function("v => $id('suA').value === v && $id('suB').value !== v", arg=other)
        self.assertEqual(first()[-2:], ["3", "1"])
        page.select_option("#sudriver", "Bas")
        page.wait_for_selector("text=One setup so far")
        page.click("#suall summary")
        self.assertIn("-3.8 deg", page.inner_text("#suall"))
        page.select_option("#sudriver", "")
        page.wait_for_selector("#suA")

    def test_handling_on_one_setup_or_two(self):
        page = self.open(race.url, "handling")
        page.wait_for_selector("#haA")
        front = lambda: page.locator("#hafront tr").nth(1).inner_text()
        self.assertIn("B more", front())                               # the stiffer rear (A, the last one) pushes less
        a, b = page.input_value("#haA"), page.input_value("#haB")
        page.select_option("#haA", b)                                  # the same twice: they change places
        page.wait_for_function("v => $id('haA').value === v && $id('haB').value !== v", arg=b)
        self.assertIn("B less", front())
        self.assertIn("extra steering 6.", page.inner_text("#hamates"))      # Bas on that one: it pushes less for him
        page.select_option("#haB", "none")
        page.wait_for_function("() => $id('haB').value === 'none' && !document.querySelector('#hafront .dot')")
        self.assertNotIn("what chance gives", page.inner_text("#handling"))
        page.select_option("#hadriver", "Bas")
        page.wait_for_function("() => $id('hadriver').value === 'Bas' && !$id('haB')")        # he drove one setup here
        self.assertIn("clearly has less of it nowhere", page.inner_text("#hamates"))
        page.select_option("#hadriver", "Tom")
        page.wait_for_selector("text=too few laps: 3 of the 5 this page needs")
        self.assertIn("Not counted: 1 lap on tyres still warming up", page.inner_text("#handling"))
        self.assertEqual(page.locator("#hafront").count(), 0)

    def test_the_menu_on_a_phone(self):
        page = self.open(race.url, "home", width=390, height=844)
        self.assertFalse(page.is_visible("#side"))
        page.click("#more")
        page.click("#sheet [data-tab=fuel]")
        self.loaded(page, "fuel")
        self.assertEqual(page.locator("#sheet.open").count(), 0)

    def test_every_page_fits_every_screen(self):
        page = self.open(race.url, "home")
        for width in (360, 390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            for tab in TITLE:
                self.go(page, tab)
                page.wait_for_timeout(250)
                with self.subTest(page=TITLE[tab], width=width):
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, "scrolls sideways")
                    text = page.inner_text("#app")
                    for bad in ("undefined", "NaN", "[object"):
                        self.assertNotIn(bad, text)
                    self.assertEqual(page.evaluate(BROKEN), [], "a label's box falls apart over two lines")

    def test_updates_draw_what_a_new_page_would(self):
        for tab, clock, wait in (("team", "#car", 6000), ("race", "#rhead", 6000), ("field", "#field", 9000)):
            page = self.open(race.url, tab)
            page.wait_for_selector(f"{clock} [data-t]")
            page.evaluate(WATCH)
            before = page.locator(f"{clock} [data-t]").first.inner_text()
            page.wait_for_timeout(wait)
            with self.subTest(page=TITLE[tab]):
                seen = page.evaluate("T")
                self.assertEqual(seen["wrong"][:1], [])
                self.assertGreater(seen["draws"], 2)
                self.assertNotEqual(page.locator(f"{clock} [data-t]").first.inner_text(), before, "the clock stands still")

    def test_the_stint_plan_can_be_followed_or_not(self):
        page = self.open(race.url, "team")
        switch = page.locator("[data-follow]")
        page.wait_for_selector(".nextup")                              # who drives next
        for want in ("false", "true"):
            switch.click()
            page.wait_for_selector(f"[data-follow][aria-checked={want}]")
            page.wait_for_timeout(1500)                                # the hub kept it: still so after the next answer
            self.assertEqual(switch.get_attribute("aria-checked"), want)
            self.assertEqual(page.locator(".nextup").count(), int(want == "true"))

    def test_log_out_and_in(self):
        page = self.open(race.url, "account")
        page.click("#logout")
        page.wait_for_selector("#login")
        self.assertFalse(page.is_visible("#side"))
        page.fill("#login [autocomplete=username]", "demo")
        page.fill("#login [type=password]", "demodemo")
        page.click("#login button.primary")
        page.wait_for_selector("#side .navl.on")


class Page2WhenItStops(Pages):
    """The agents go quiet, then the race ends: on the same page, as on the pit wall."""

    def test_no_data_and_then_the_review(self):
        page = self.open(race.url, "team")
        page.wait_for_selector(".keyp")
        race.pause()
        page.wait_for_selector(".banner:has-text('No data from any teammate')", timeout=30000)
        self.assertIn("NO DATA", page.inner_text("#strip"))
        race.finish()
        page.wait_for_selector(".banner:has-text('Session over')", timeout=40000)
        self.assertIn("how the advice held up", page.inner_text("#app").casefold())
        self.go(page, "home")
        page.wait_for_selector(".hero")
        for button in ("Open the race", "Rival stops", "Compare drivers"):
            self.assertEqual(page.locator(f".hero .btn:has-text('{button}')").count(), 1, button)
        car, = race.hub.cars.values()                                  # the result, first
        self.assertEqual(" ".join(page.inner_text(".hero:not(.next) .nums2 > div").split()), f"P{car.race['pos']} of {len(car.board.lineup)} finished")
        num = "(r) => resultNum(r, (v, t) => v.replace(/<[^>]*>/g, '') + ', ' + t)"
        for r, text in (({"pos": 7, "cars": 40, "cpos": 3, "class_cars": 25, "flag": True}, "P3 of 25, finished in class, P7 overall"),
                        ({"pos": 1, "cars": 40, "cpos": 1, "class_cars": 25, "flag": True}, "P1 of 25, finished in class, P1 overall"),
                        ({"pos": 4, "cars": None, "cpos": 4, "class_cars": None, "flag": False}, "P4, last known position"), (None, "")):
            self.assertEqual(page.evaluate(num, r), text)
        page.click(".hero .btn:has-text('Open the race')")
        page.wait_for_selector("#strip .st.review")
        page.click("#backnow")
        page.wait_for_selector("#strip .st.review", state="detached")


class Page3NewTeam(Pages):
    def test_a_plan_for_the_next_race_of_the_season(self):
        """iRacing's schedule: a race picked from it fills in the plan. The page is open before the hub has it."""
        with tempfile.TemporaryDirectory() as d:
            hub = Hub("k", d)
            srv, url = open_hub(hub)
            try:
                page = browser.page(url)
                self.addCleanup(page.context.close)
                page.goto(f"{url}/#plan")
                page.wait_for_selector("#pstart")
                self.assertEqual(page.locator("#season").count(), 0)
                hub.season.put(schedule_pdf(season_start()))
                page.wait_for_selector("#season", timeout=15000)       # by itself, within 10 s
                self.assertIn("Circuit Paul Ricard", page.inner_text("#season .top2"))
                page.click("#season summary")
                for width in (360, 768, 1440):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, f"the season scrolls sideways at {width}")
                    self.assertEqual(page.locator("#seasonall .btn:visible").count(), 18)
                starts = page.locator("#season .top2 [data-race]")
                self.assertEqual(starts.count(), 3)
                starts.nth(1).click()
                race = hub.season_view()["weeks"][2]
                self.assertEqual(page.evaluate("new Date($id('plstart').value) / 1000"), race["starts"][1]["green"])
                self.assertEqual((page.input_value("#plt"), page.input_value("#pllen")), ("Circuit Paul Ricard - Grand Prix", "3:00"))
                page.select_option("#plrace", "3-0")                   # another week, and back
                self.assertEqual(page.input_value("#plt"), "Circuit des 24 Heures du Mans - 24 Heures du Man")      # as iRacing's list has it
                page.select_option("#plrace", "2-1")
                page.click("#plc")
                page.fill("#plc", "296 gt3")
                page.keyboard.press("Enter")
                page.click("#plmake")
                page.wait_for_selector("#season .top2 [data-openplan]")
                plan, = hub.plans.list()
                self.assertEqual((plan["track"], plan["start"], plan["minutes"]), (race["track"], race["starts"][1]["green"], 180))
                self.assertEqual(page.locator("#season .top2 [data-race]").count(), 2)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_home_shows_our_coming_race(self):
        """The season's next race on Home, also before anyone drove: a start picked there makes the plan, and then Home has it."""
        with tempfile.TemporaryDirectory() as d:
            hub = Hub("k", d)
            hub.season.put(schedule_pdf(season_start()))
            race = hub.season_view()["weeks"][2]
            old = {"track": "monza full", "car": "ferrari296gt3", "start": 1.7e9, "minutes": 180,
                   "drivers": [{"name": n, "dry": {"lap": 115.0, "fpl": 3.4}} for n in ("Jim", "Bas")]}
            hub.plans.put(old)
            srv, url = open_hub(hub)
            try:
                page = self.open(url, "home")
                page.wait_for_selector("#nextrace")
                self.assertEqual(page.locator(".steps").count(), 1)
                self.assertIn("next in the season · ", page.inner_text("#nextrace").casefold())
                self.assertIn("Nobody in the team has driven here yet", page.inner_text("#nextrace"))
                self.assertEqual(page.locator("#nextrace [data-nextrace]").count(), 3)
                page.locator("#nextrace [data-nextrace]").nth(1).click()
                page.wait_for_selector("#pnew")
                self.assertEqual((page.evaluate("new Date($id('plstart').value) / 1000"), page.input_value("#plt")), (race["starts"][1]["green"], "Circuit Paul Ricard - Grand Prix"))
                page.click("#plmake")                                  # the car and the drivers come from the last plan
                page.wait_for_selector("#season .top2 [data-openplan]")
                self.go(page, "home")
                page.wait_for_selector("#nextrace [data-nextplan]")
                self.assertIn("The plan isn't finished: Jim: enter a lap time", page.inner_text("#nextrace"))
                new = hub.plans.list()[0]
                self.assertEqual(new["start"], race["starts"][1]["green"])
                p = hub.plans.get(new["id"])
                hub.plans.put({**p["doc"], "drivers": old["drivers"]}, new["id"], p["version"])
                page.reload()
                page.wait_for_selector("#nextrace .pbar")
                text = page.inner_text("#nextrace")
                plan = hub.plan_view(new["id"])["dry"]
                for part in ("Jim", "Bas", f"{plan['laps']}\nlaps", f"{plan['stops']}\npit stop", "green flag", "session opens, "):
                    self.assertIn(part, text)
                for width in (360, 768, 1440):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, f"scrolls sideways at {width}")
                page.click("#nextrace [data-nextplan]")
                page.wait_for_selector("#season")
                self.assertIn("Paul Ricard", page.inner_text("#plan .ptop + .card"))
                p, later = hub.plans.get(new["id"]), hub.season_view()["weeks"][3]
                hub.plans.put({**p["doc"], "track": later["track"], "track_name": later["track_name"], "start": later["starts"][0]["green"]}, new["id"], p["version"])
                page.reload()                                          # planned a week later instead: that's our next race, on both pages
                page.wait_for_selector("#season")
                self.assertRegex(page.inner_text("#season .top2").casefold(), "next race · week 4 of 6\\s+circuit des 24 heures")
                self.go(page, "home")
                page.wait_for_selector("#nextrace")
                self.assertRegex(page.inner_text("#nextrace").casefold(), "next race · in [^\\n]+\\s+circuit des 24 heures")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_without_the_schedule_a_plan_is_filled_in_by_hand(self):
        with tempfile.TemporaryDirectory() as d:
            hub = Hub("k", d)
            hub.season.error = "iRacing answered 403"
            srv, url = open_hub(hub)
            try:
                page = self.open(url, "plan")
                page.wait_for_selector("text=couldn't load iRacing's season schedule (iRacing answered 403)")
                page.click("#pstart")
                page.wait_for_selector("#pnew")
                self.assertEqual(page.locator("#plrace").count(), 0)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_an_empty_hub_says_how_to_start(self):
        with tempfile.TemporaryDirectory() as d:
            srv, url = open_hub(Hub("k", d))
            try:
                page = self.open(url, "home")
                page.wait_for_selector(".steps")
                for tab in TITLE:
                    if tab != "team":                                  # Home, while nothing runs
                        self.go(page, tab)
                        page.wait_for_timeout(150)
                page.context.close()
            finally:
                srv.shutdown()
                srv.server_close()


class Page4AfterRain(Pages):
    """A race with rain from lap 30: laps on rain tyres are open circles, with numbers of their own."""

    def test_wet_laps_are_apart(self):
        with tempfile.TemporaryDirectory() as d:
            with contextlib.redirect_stdout(io.StringIO()):
                _, hub, _ = simulate_team.run(data_dir=os.path.join(d, "hub"), rain=True)
            for car in hub.cars.values():                              # a minute ago: over
                car.race_wall -= 60
                car.updated -= 60
            srv, url = open_hub(hub)
            try:
                page = self.open(url, "drivers", width=390, height=844)
                card = page.locator(".trk[data-track]")
                self.assertEqual(card.locator("tr.cond").all_inner_texts(), ["Dry", "Wet"])
                self.assertEqual(page.locator(".trk tr.cond").count(), 4)             # per track and per race
                for mark in ("circle.wet", "circle:not(.wet)"):
                    self.assertGreater(card.locator(mark).count(), 15, mark)
                for key in ("on slicks", "on rain tyres"):
                    self.assertEqual(card.locator(f".legend span:has-text('{key}')").count(), 1)
                self.assertEqual(card.locator(".secs th").all_inner_texts()[1:], ["Jim"])        # only Jim drove in the dry
                page.click("[data-dc=Wet]")
                self.assertEqual(card.locator(".secs th").all_inner_texts()[1:], ["Bas", "Jim"])
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, "scrolls sideways")
                self.go(page, "home")
                page.wait_for_selector(".lead")
                for laps in ("dry laps", "wet laps"):
                    self.assertIn(laps, page.inner_text(".lead"))
                page.click(".hero .btn:has-text('Open the race')")
                page.wait_for_selector(".charts circle.wet")
                self.assertEqual(page.locator(".charts .legend span:has-text('on rain tyres')").count(), 2)
                self.assertGreater(page.locator(".charts circle:not(.wet)").count(), 40)
                page.context.close()
            finally:
                srv.shutdown()
                srv.server_close()
                hub.close()


if __name__ == "__main__":
    unittest.main()
