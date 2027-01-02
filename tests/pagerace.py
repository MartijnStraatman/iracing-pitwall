"""For test_pages.py: a hub with everything on it (the simulated race, held at a moment and then in real
time, laps for Compare laps and Coach, a season's schedule, a stint plan) and a browser that only reaches that hub."""
import datetime as dt
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import simulate_team as S                     # noqa: E402
from hub import Hub, serve                    # noqa: E402
from schedpdf import schedule_pdf             # noqa: E402
from test_coach import drive                  # noqa: E402
from test_setups import BASE, change, sto     # noqa: E402

LIVE_T = 3650.0                               # both our drivers drove, everyone had a stop


def open_hub(hub):
    """(server, address) with the login demo / demodemo, in iRacing Jim: Coach has something to say to him."""
    srv = serve(hub, "127.0.0.1", 0)
    acc = srv.teams.accounts
    uid = acc.create_user("demo", "demodemo", admin=True)
    acc.add_member(1, uid, "owner")
    acc.set_profile(uid, iracing="Jim")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def season_pdf():
    """A season's schedule with the next race in week 3, its three starts in two and three days: also when the tests run at a weekend,
    with the real series' starts on that day half over."""
    day = dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=2)
    return schedule_pdf(day - dt.timedelta(weeks=2), when=f"Races {day:%A}s 9 and 19 GMT and {day + dt.timedelta(days=1):%A}s 17 GMT")


class LiveRace:
    """simulate_team's race in a thread: as fast as it goes to LIVE_T, then in real time; pause() stops
    the agents, finish() runs it to the flag."""

    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ready, self.go, self.fast = threading.Event(), threading.Event(), threading.Event()
        self.go.set()
        self.hub, self.error = None, None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.wait(self.ready, 120)
        self.srv, self.url = open_hub(self.hub)

    def _run(self):
        real, S.Hub = S.Hub, self._make_hub
        try:
            S.run(fast=True, data_dir=os.path.join(self.dir.name, "hub"), field=True, tick=self._tick)
        except Exception as e:                # say it in the test, not only in the thread
            self.error = e
            self.ready.set()
        finally:
            S.Hub = real

    def _make_hub(self, *a, **k):
        self.hub = Hub(*a, **k)
        for lap in drive("Jim", True) + drive("Bas", False, seed=2):
            lap.pop("id")
            soft = lap["driver"] == "Jim" and lap["lap"] > 3              # Jim changed the rear after three laps
            lap["rig"] = {"v": 1, "setup": change(BASE, RarbSetting="1", CornerWeight="3890 N") if soft else BASE, "name": "high_downforce_endurance", "modified": soft,
                          "dc": {"bias": 49.5 if soft else 50.0, "abs": 4, "tc": 5}, "air": 19.0, "track_temp": 27.0, "fuel": 60.0 - 2 * lap["lap"]}
            self.hub.laps.add(lap)
        self.hub.shared.add(sto("race"), "high_downforce_endurance.sto", "ferrari296gt3", lap["track_path"], "Race, full tank", "Bas", 2)
        self.hub.shared.add(sto("wet"), "wet_base.sto", "ferrari296gt3", "misano gp", None, "Bas", 2, now=time.time() - 9 * 86400)
        self.hub.season.put(season_pdf())
        return self.hub

    def _plan(self):
        meta = next(iter(self.hub.cars.values())).meta
        self.hub.plans.put({"track": self.hub._track_key(meta["track"], meta["track_path"]), "track_name": meta["track"],
                            "car": self.hub.fuel.catalog.car_key(meta.get("car_path") or meta["car_name"]),
                            "start": time.time() - LIVE_T, "minutes": S.RACE_S / 60,
                            "drivers": [{"name": n} for _, n in S.DRIVERS], "live": True})

    def _tick(self, race):
        if race.t < LIVE_T or self.fast.is_set():
            return
        if not self.ready.is_set():
            self._plan()
            self.ready.set()
        self.go.wait()
        time.sleep(0.09)

    def wait(self, event, seconds):
        if not event.wait(seconds):
            raise TimeoutError("the simulated race didn't get there")
        if self.error:
            raise self.error

    def pause(self):
        self.go.clear()

    def finish(self):
        self.fast.set()
        self.go.set()
        self.thread.join(180)
        if self.thread.is_alive() or self.error:
            raise self.error or TimeoutError("the simulated race didn't finish")

    def close(self):
        self.fast.set()
        self.go.set()
        self.thread.join(180)
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        self.dir.cleanup()


class Browser:
    """Playwright's Chromium (or $PAGES_BROWSER: firefox, webkit). Only the test's hub can be reached:
    the pages must work without iRacing's pictures, and the tests without internet."""

    def __init__(self):
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        try:
            self.browser = getattr(self.pw, os.environ.get("PAGES_BROWSER", "chromium")).launch()
        except Exception:
            self.pw.stop()
            raise
        self.errors = []                      # what went wrong in any page's script

    def page(self, url, login=True, width=1440, height=900, **options):
        ctx = self.browser.new_context(viewport={"width": width, "height": height}, service_workers="block", **options)
        ctx.route(lambda u: not u.startswith(url), lambda r: r.abort())
        ctx.set_default_timeout(10000)
        if login:
            r = ctx.request.post(url + "/api/login", data={"name": "demo", "password": "demodemo"}, headers={"X-Teamdash": "1"})
            assert r.ok, r.text()
        page = ctx.new_page()
        page.on("pageerror", lambda e: self.errors.append(f"{page.url}: {e}"))
        return page

    def close(self):
        self.browser.close()
        self.pw.stop()
