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
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import simulate_team                                   # noqa: E402
from pagerace import Browser, LiveRace, open_hub, season_pdf         # noqa: E402
from hub import Hub                                    # noqa: E402
from olapfile import lap_file                          # noqa: E402
from test_laps import make_lap                         # noqa: E402
from test_setups import sto                            # noqa: E402

MENU = ["Home", "Car", "Trackmap", "Rival stops", "Stint plan", "Coach", "Compare laps", "Driver stats", "Setups", "Setup files",
        "Sessions", "Fuel data", "demo"]
TITLE = {"home": "Home", "team": "Car #10", "race": "Trackmap", "field": "Rival stops", "report": "Rival stops", "plan": "Stint plan",
         "coach": "Coach", "compare": "Compare laps", "drivers": "Driver stats", "setups": "Setups", "setupfiles": "Setup files",
         "sessions": "Sessions", "fuel": "Fuel data", "account": "Team and account"}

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
    "setups": ["Track", "Driver", "Setup A", "Setup B", "Every option", "Only what differs (2)", "Tyres and aero", "Chassis", "Dampers", "On the wheel, as driven",
               "Lap times on both", "Setups driven here"],
    "setupfiles": ["Share a setup", "Choose setup files", "Shared with the team", "Ferrari 296 GT3", "Download", "delete"],
    "sessions": ["Trackmap", "Rival stops"],
    "fuel": ["Track", "Car", "Fuel per lap (VRS)", "Tank (every track)", "Add", "Overview", "Tanks per car model", "Settings", "Save settings"],
    "account": ["You: demo", "Change your password", "Log out", "Notifications in", "Your agent key", "New key", "Team BP-Racing",
                "Leave the team", "Invite a teammate", "Make an invite link", "The team's agent keys", "New key for the whole team",
                "Name", "Rename", "Teams on this hub", "Add a team"],
}
# under the title of every page in the menu's Setup group
EXPERIMENTAL = {
    "setups": ("Experimental: these are the values iRacing wrote into the telemetry file as the car left the garage. Check them in your own garage "
               "before you copy a setup, and try it in practice first."),
    "setupfiles": "Experimental: sharing setup files is new. Try a teammate's setup in practice first, never straight in a race.",
}
# words anywhere on the page: the lines above, beside and under all that
WORDS = {
    "home": ["Live now", "driving", "Open Car", "next in the season · ", "Circuit Paul Ricard", "week 3 of 6", "Pick your start", "All sessions"],
    "team": ["time left", "lap 3", "pos P", "live", "window L", "pit menu", "driving now", "this stint", "since lap", "incidents (team)",
             "limit 17x", "watching", "race avg", "Next: Jim after lap", "stop now", "box at lap", "our plan"],
    "race": ["time left", "leader on lap", "us after a stop now", "leader", "behind us", "in the pit lane", "start/finish"],
    "field": ["time left", "leader finishes after lap", "fill rate", "No fuel data for", "download the events"],
    "report": ["predictions", "predicted stop lap", "actual stop"],
    "plan": ["next in the season · week 3 of 6", "Pick a start to plan it", "iRacing's schedule", "no message for", "now"],
    "coach": ["In your car", "The practice overlay compares you with Bas: your fastest teammate here.", "a small window over iRacing while you practise",
              "-File .\\start-agent.ps1 -Overlay -Shortcut", "Work on this first", "Corner 1: ", "Grades", "Habits", "It costs", "Get to full throttle", "Brake 12 m later", "Speed (km/h)", "Throttle (%)", "Brake (%)"],
    "setups": [EXPERIMENTAL["setups"], "high_downforce_endurance (2)", "changed since saved", "clean laps, best", "ARB setting", "Camber deg", "Rear Wing setting degrees",
               "Gears and differential", "Follows from the rest", "Corner weight N", "49.5", "Traction control", "Typical lap", "Fuel at the line", "Track temperature",
               "doesn't prove a better setup", "Download its file", "share its file under Setup files"],
    "setupfiles": [EXPERIMENTAL["setupfiles"], "or drop them on this page", "Check first whether its seller allows sharing", "high_downforce_endurance", "Race, full tank",
                   "Driven by Bas, Jim, best", "see its values", "Misano World Circuit Marco Simoncelli", "Documents\\iRacing\\setups\\ferrari296gt3", "My Setups"],
    "compare": ["Alt+L", "drop them on this page", "is 0.682 s faster than", "loses most"],
}
# charts and maps
CHARTS = {"team": 2, "race": 1, "report": 6, "coach": 5, "compare": 2, "drivers": 2}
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
    "setups": [["Setup", "Driver", "Clean laps", "Best", "Typical", "Fuel (L)", "Track (°C)", "Last driven"], ["Chassis", "Front", "Rear"], ["Lap times on both", "A", "B"]],
    "setupfiles": [["Setup", "Track", "Shared by"]],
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
            self.assertEqual(page.locator("#app .expnote").inner_text(), EXPERIMENTAL[tab])
        for tab in ("home", "team", "coach"):                          # and nothing of it anywhere else
            self.go(page, tab)
            self.assertNotIn("experimental", page.inner_text("#app").casefold())

    def test_the_setup_as_a_sheet_and_another_where_it_differs(self):
        page = self.open(race.url, "setups")
        page.wait_for_selector("#suA")
        line = lambda what: page.locator(".sheet tr", has=page.locator(f"td.l:text-matches('^{what}')")).locator("td:not(.l)").all_inner_texts()
        rows = lambda: page.locator(".sheets .sheet td.l").count()
        new, old = page.input_value("#suA"), page.input_value("#suB")
        self.assertEqual(line("ARB setting"), ["4", "1\n3"])            # both of the rear, A above B
        self.assertEqual((line("Camber"), line("Diff preload")), (["−3.8", "−2.9"], ["80"]))
        self.assertEqual(page.locator(".sheet .dif").count(), 3)       # the brake bias too, and the corner weight, which follows
        full = rows()
        page.click("text=Only what differs")
        self.assertLess(rows(), full - 8)
        self.assertEqual((line("ARB setting"), line("Camber"), page.locator("h3:text-is('Dampers')").count()), (["4", "1\n3"], [], 0))
        self.assertIn("other options are the same on both", page.inner_text("#setups"))
        page.select_option("#suA", old)                                # the same twice: they change places, and the switch stays
        page.wait_for_function("v => $id('suA').value === v && $id('suB').value !== v", arg=old)
        self.assertEqual((line("ARB setting"), line("Camber")), (["4", "3\n1"], []))
        page.click("text=Every option")
        self.assertEqual(rows(), full)
        page.select_option("#suB", "none")                             # one alone
        page.wait_for_selector("text=Only what differs", state="detached")
        self.assertEqual((line("ARB setting"), page.locator(".sheet .dif, .sheet .dot").count()), (["4", "3"], 0))
        page.click(f"[data-setup='{new}']:visible")                    # the other one, from the list: still alone
        page.wait_for_function("v => $id('suA').value === v", arg=new)
        self.assertEqual((line("ARB setting"), page.input_value("#suB")), (["4", "1"], "none"))
        page.reload()                                                  # and after a reload
        page.wait_for_selector("#suA")
        self.assertEqual((page.input_value("#suA"), page.input_value("#suB")), (new, "none"))
        page.select_option("#sudriver", "Bas")
        page.wait_for_selector("text=One setup so far")
        self.assertEqual((line("Camber"), page.locator("#suB").count()), (["−3.8", "−2.9"], 0))

    def test_a_setup_file_from_one_driver_to_another(self):
        """Shared, found, downloaded as it was, and deleted; what's in it shows on Setups."""
        page = self.open(race.url, "setupfiles")
        file = lambda name, data: {"name": name, "mimeType": "application/octet-stream", "buffer": data}
        names = lambda: page.locator("#sflist td.l > b").all_inner_texts()
        page.wait_for_selector("#sflist tr:has-text('wet_base')")
        page.set_input_files("#sfpick", [file("high_downforce_endurance.STO", sto("other")), file("notes.txt", b"no setup")])
        self.assertEqual((page.input_value("#sfc"), page.input_value("#sft")), ("Ferrari 296 GT3", "Test Ring"))         # where a setup by that name was driven
        self.assertIn("notes.txt: not a setup file", page.inner_text("#sfmsg"))
        page.click("#sfcancel")
        page.set_input_files("#sfpick", [file("quali_v3.sto", sto("quali")), file("broken.sto", b"no setup at all")])
        self.assertEqual((page.input_value("#sfc"), page.input_value("#sft")), ("Ferrari 296 GT3", "Any track"))         # our car in this race
        page.click("#sft")
        page.fill("#sft", "watkins boot")
        page.keyboard.press("Enter")
        page.fill("[data-note='0']", "15 L & <b>soft</b>")
        for width in (360, 1440):
            page.set_viewport_size({"width": width, "height": 900})
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, f"the form scrolls sideways at {width}")
        page.click("#sfshare")
        page.wait_for_selector("#sflist tr:has-text('quali_v3')")
        self.assertEqual(names(), ["quali_v3", "high_downforce_endurance", "wet_base"])                                  # the newest first
        self.assertIn("This isn't an iRacing setup file", page.inner_text(".sfnew .err"))                                # the other one is still there
        self.assertEqual((page.locator(".sfnew").count(), page.inner_text("#sfmsg")), (1, "Shared: quali_v3."))
        page.click("#sfcancel")
        row = page.locator("#sflist tr:has-text('quali_v3')")
        for part in ("15 L & <b>soft</b>", "Watkins Glen International · Boot", "demo"):
            self.assertIn(part, row.inner_text())
        with page.expect_download() as d:
            row.locator("a.btn").click()
        with open(d.value.path(), "rb") as f:
            self.assertEqual((d.value.suggested_filename, f.read()), ("quali_v3.sto", sto("quali")))
        page.select_option("#sftrack", label="Misano World Circuit Marco Simoncelli - Grand Prix")
        self.assertEqual(names(), ["wet_base"])
        page.select_option("#sftrack", "")
        page.once("dialog", lambda x: x.dismiss())                     # thought better of it
        row.locator("[data-del]").click()
        page.wait_for_timeout(300)
        self.assertEqual(len(race.hub.shared.list()), 3)
        page.once("dialog", lambda x: x.accept())
        row.locator("[data-del]").click()
        row.wait_for(state="detached")
        self.assertEqual([f["name"] for f in race.hub.shared.list()], ["high_downforce_endurance", "wet_base"])
        page.click("[data-values]")
        page.wait_for_selector("#setups .sheet")
        self.assertEqual((page.input_value("#suB"), page.locator("#setups .cmppick a:has-text('Download its file')").count()), ("none", 1))
        self.assertIn("high_downforce_endurance ·", page.locator("#suA option:checked").inner_text())                    # not (2), which was changed
        self.assertEqual(page.locator(".sheet tr:has-text('ARB setting') td:not(.l)").all_inner_texts(), ["4", "3"])

    def test_setup_files_dropped_on_the_page(self):
        page = self.open(race.url, "setupfiles")
        page.wait_for_selector("#sfpick", state="attached")
        drop = """([type, name]) => { const d = new DataTransfer(); d.items.add(new File([new Uint8Array(40)], name));
                  return $id('sfiles').dispatchEvent(new DragEvent(type, {dataTransfer: d, bubbles: true, cancelable: true})); }"""
        self.assertFalse(page.evaluate(drop, ["dragover", "race.sto"]))                                                  # false: the page takes it
        self.assertEqual(page.locator("#sfiles.drop").count(), 1)
        page.evaluate(drop, ["drop", "race.sto"])
        self.assertEqual((page.locator("#sfiles.drop").count(), page.inner_text(".sfnew b")), (0, "race"))

    def test_a_lap_file_to_compare_with(self):
        """As from a VRS datapack: added on Coach, compared with at once, and deleted; one that can't be read says why."""
        page = self.open(race.url, "coach")
        file = lambda name, **lap: {"name": name, "mimeType": "application/octet-stream", "buffer": lap_file(make_lap(), kind=b"BLAP", **lap)}
        page.click("#cofiles summary")
        page.set_input_files("#cofile", [file("123456_ferrari296gt3.blap", track="testring\\full", driver="Pro")])
        page.wait_for_selector("#cofiles [data-ghostdel]")
        lap = page.inner_text("#cofiles td:not(.l)")
        self.assertIn(f"123456_ferrari296gt3.blap: added (testring full, {lap}).", page.inner_text("#cofiles"))
        self.assertEqual(page.locator("#coref option:checked").inner_text(), f"My lap file: 123456_ferrari296gt3.blap · {lap}")
        page.click("#cotab summary")
        for words in ("Your lap file", "Where the time goes", "Brake 12 m later", "measured against your lap file", "A lap file has no speedometer"):
            self.assertIn(words.lower(), page.inner_text("#coach").replace("\u00a0", " ").lower())
        page.set_input_files("#cofile", [{**(f := file("newer.blap", version=4)), "buffer": f["buffer"][:0x5B0] + bytes(8) + f["buffer"][0x5B0:]}])
        page.wait_for_selector("#cofiles .err")
        self.assertIn("newer.blap: This lap file has a layout this hub doesn't know (version 4: no lap time", page.inner_text("#cofiles .err"))
        page.once("dialog", lambda x: x.accept())
        page.click("[data-ghostdel]")
        page.wait_for_selector("#cofiles [data-ghostdel]", state="detached")
        self.assertEqual(page.locator("#coref option:checked").inner_text()[:3], "Bas")                                  # back to the teammate

    def test_what_the_practice_overlay_compares_with(self):
        """*Show this in the car* on the Coach page, and what the overlay then gets; what it says when it can't."""
        page = self.open(race.url, "coach")
        acc = race.srv.teams.accounts
        uid, keys = acc.login("demo", "demodemo"), {"team": acc.new_key(1)}
        self.addCleanup(lambda: [acc.delete_key(1, acc.key(k)["id"]) for k in keys.values()])      # the other tests find it as it was
        self.addCleanup(race.hub.overlays.clear)
        sel = page.evaluate("coView.sel")

        def asks(whose):
            """The overlay, in the pits."""
            q = urllib.parse.urlencode({"track": sel["track"], "car": sel["car"], "driver": "Jim"})
            with urllib.request.urlopen(urllib.request.Request(f"{race.url}/api/coach?{q}", headers={"X-Team-Key": keys[whose]})) as r:
                return json.loads(r.read())["overlay"]["ref"]

        def says(*words):
            for x in words:
                page.wait_for_selector(f".cocar:has-text({json.dumps(x)})")
        show, auto = page.locator(".cocar .btn"), page.locator(".cocar .linkbtn")
        self.assertEqual((show.count(), auto.count()), (0, 0))                        # it has what's shown already
        page.select_option("#coref", "self")
        says("compares you with Bas: your fastest teammate here")
        show.click()
        says("compares you with your own best corners.", "start-agent.ps1 -Overlay -Shortcut")
        self.assertEqual((show.count(), auto.count(), asks("team")), (0, 1, "self"))
        page.evaluate("loadCoach()")
        says("Your overlay got this at ")
        page.select_option("#coref", "driver:Bas")
        show.click()
        says("compares you with Bas.", "Your overlay gets this in a few seconds.")
        self.assertEqual(asks("team"), "driver:Bas")
        says("Your overlay got this at ")                                             # by itself: the page asks again every 3 s

        page.click("#cofiles summary")
        page.set_input_files("#cofile", [{"name": "pro.blap", "mimeType": "application/octet-stream", "buffer": lap_file(make_lap(), track="testring\\full", driver="Pro")}])
        says("compares you with Bas.", "the agent needs a key of your own instead of the team's", "start-agent.ps1 -Setup -Overlay")
        show.click()
        says("You chose your lap file pro.blap for the practice overlay.")
        self.assertEqual(asks("team"), "driver:Bas")                                  # not with the team's key
        keys["own"] = acc.new_key(1, uid, "PC")
        self.assertTrue(asks("own").startswith("ghost:"))
        page.evaluate("loadCoach()")
        says("compares you with your lap file pro.blap.", "Your overlay got this at ")

        page.select_option("#coref", "self")
        page.route("**/api/coach/overlay", lambda r: r.abort())
        show.click()
        page.wait_for_selector(".toast.show:has-text('Not changed: no answer from the hub.')")
        page.unroute("**/api/coach/overlay")
        page.once("dialog", lambda x: x.accept())
        page.click("[data-ghostdel]")                                                 # the file it was compared with
        says("compares you with Bas: your fastest teammate here")
        page.select_option("#coref", "driver:Bas")
        page.wait_for_function("() => !document.querySelector('.cocar button')")
        page.select_option("#coref", "self")
        show.click()
        auto.click()
        says("compares you with Bas: your fastest teammate here")
        self.assertIsNone(acc.in_car(uid, 1, sel["track"], sel["car"]))

        page.select_option("#codriver", "Bas")                                        # Bas's laps: nothing about our car
        page.wait_for_selector("#coach .sub:has-text(\"These are Bas's laps\")")
        self.assertEqual(page.locator(".cocar").count(), 0)
        page.select_option("#codriver", "Jim")
        acc.set_profile(uid, iracing="")                                              # who is demo in iRacing?
        self.addCleanup(acc.set_profile, uid, iracing="Jim")
        page.evaluate("loadCoach()")
        says("Fill in your iRacing name under Team and account.")
        self.assertEqual(page.locator(".cocar button").count(), 0)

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
                hub.season.put(season_pdf())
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
            hub.season.put(season_pdf())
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
