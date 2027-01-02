"""The overlay on Windows, as a driver starts it: start-agent.ps1 runs the agent and the overlay next to a pretend iRacing
(fakesim.py, under iRacing's own names) and a real hub. It opens windows and moves the mouse, so it only runs where
OVERLAY_WINDOWS is set (.github/workflows/windows.yml); with OVERLAY_SHOTS, a folder, it keeps pictures of the screen."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from hub import Hub, serve                    # noqa: E402
from livecoach import Frame                   # noqa: E402
from overlay import HZ, ONLY_ONE, play        # noqa: E402
from tests import fakesim                     # noqa: E402
from tests.test_coach import CAR, TRACK, drive                # noqa: E402
from tests.test_hub import Browser            # noqa: E402

CTRL_C = ("import ctypes, sys; k = ctypes.WinDLL('kernel32'); k.FreeConsole(); k.AttachConsole(int(sys.argv[1])); "
          "k.SetConsoleCtrlHandler(None, True); k.GenerateConsoleCtrlEvent(0, 0)")
GAME = "iRacing.com Simulator"            # a borderless window over the whole screen, in front of what's open already
OPEN_GAME = (f"import tkinter as tk; r = tk.Tk(); r.title({GAME!r}); r.overrideredirect(True); r.configure(bg='#2b3a33'); "
             "r.geometry(f'{r.winfo_screenwidth()}x{r.winfo_screenheight()}+0+0'); r.attributes('-topmost', True); r.update(); "
             "r.attributes('-topmost', False); r.mainloop()")
SHOT = ("Add-Type -AssemblyName System.Windows.Forms, System.Drawing; $s = [Windows.Forms.Screen]::PrimaryScreen.Bounds; "
        "$b = New-Object Drawing.Bitmap $s.Width, $s.Height; [Drawing.Graphics]::FromImage($b).CopyFromScreen($s.Location, "
        "[Drawing.Point]::Empty, $s.Size); $b.Save('{}')")


class Driving(threading.Thread):
    """Jim in the pretend iRacing, 60 frames a second: in the garage until told to take the seat, in the pits until told to drive, then
    Bas's lap over and over."""

    def __init__(self, lap):
        super().__init__(daemon=True)
        self.box = Frame(10.0, 60.0, 0.03, 0.0, 0.0, 0.0, True)
        self.sim = fakesim.FakeSim(fakesim.info(TRACK, CAR, "Jim", 22), fakesim.values(self.box, seat=False))
        self.lap, self.now = lap, self.box
        self.seat, self.go, self.stop = threading.Event(), threading.Event(), threading.Event()

    def run(self):
        t0, k, laps = time.monotonic(), 0, None
        while not self.stop.is_set():
            k += 1
            t = 10.0 + k / HZ
            if self.go.is_set():
                if laps is None:                         # on the track at 85 % of a lap, so the line comes soon; slowly at
                    laps = play(iter(lambda: self.lap, None), t)       # first, as out of the pits (at speed it's a reset)
                    f = next(x for x in laps if x.p > 0.85)._replace(v=5.0)
                    late = t - f.t
                else:
                    f = next(laps)
                self.now = f._replace(t=f.t + late)
            else:
                self.now = self.box._replace(t=t)
            self.sim.frame(fakesim.values(self.now, seat=self.seat.is_set()))
            time.sleep(max(0.0, t0 + k / HZ - time.monotonic()))


@unittest.skipUnless(os.name == "nt" and os.environ.get("OVERLAY_WINDOWS"), "the real programs on Windows: set OVERLAY_WINDOWS")
class OnWindows(unittest.TestCase):
    def setUp(self):
        import ctypes
        from ctypes import wintypes
        self.user = u = ctypes.WinDLL("user32")
        u.FindWindowW.restype, u.FindWindowW.argtypes = wintypes.HWND, (wintypes.LPCWSTR, wintypes.LPCWSTR)
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        u.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
        u.IsWindowVisible.argtypes = (wintypes.HWND,)
        u.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        self.rect = wintypes.RECT
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out, self.conf = (os.path.join(self.tmp.name, x) for x in ("out.txt", "teamdash"))

    def said(self):
        with open(self.out, encoding="utf-8", errors="replace") as f:
            return f.read()

    def until(self, what, ok, secs, runs=None):
        """Waits for it; not any longer once the program it comes from (runs) has ended."""
        end = time.monotonic() + secs
        while not (got := ok()):
            over = runs is not None and runs.poll() is not None
            if over or time.monotonic() > end:
                self.shot("failed")
                self.fail(f"{'it ended' if over else f'not in {secs} s'}: {what}\n{self.said()}")
            time.sleep(0.1)
        return got

    def shot(self, name):
        folder = os.environ.get("OVERLAY_SHOTS")
        if folder:
            os.makedirs(folder, exist_ok=True)
            subprocess.run(["powershell", "-NoProfile", "-Command", SHOT.format(os.path.join(os.path.abspath(folder), name + ".png"))], check=False)

    def window(self):
        """(left, top, width, height) of the overlay on the screen, None when it isn't there."""
        import ctypes
        hwnd = self.user.FindWindowW(None, "teamdash overlay")
        if not hwnd or not self.user.IsWindowVisible(hwnd):
            return None
        r = self.rect()
        self.user.GetWindowRect(hwnd, ctypes.byref(r))
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def front(self):
        """The title of the window that has the keyboard."""
        import ctypes
        title = ctypes.create_unicode_buffer(200)
        self.user.GetWindowTextW(self.user.GetForegroundWindow(), title, 200)
        return title.value

    def mouse(self, *what):
        for x in what:
            self.user.mouse_event(x, 0, 0, 0, 0)
            time.sleep(0.2)

    def read(self, name):
        try:
            with open(os.path.join(self.conf, name), encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def test_a_practice(self):
        jim, bas = drive("Jim", True), drive("Bas Tester", False, seed=2)
        hub = Hub("agentkey", os.path.join(self.tmp.name, "hub"))
        for x in jim + bas:
            hub.laps.add({**x, "driver_id": sum(map(ord, x["driver"]))})
        srv = serve(hub, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        os.makedirs(self.conf)
        with open(os.path.join(self.conf, "agent.json"), "w", encoding="utf-8-sig") as f:      # as Windows PowerShell 5.1 writes it
            json.dump({"hub": f"http://127.0.0.1:{srv.server_address[1]}", "key": "agentkey", "name": "Jim"}, f)
        tools = os.path.join(self.tmp.name, "tools")
        os.makedirs(tools)
        with open(os.path.join(tools, "git.cmd"), "w") as f:                                   # no git pull in here
            f.write("@echo Already up to date.\n")
        env = {**os.environ, "PATH": tools + os.pathsep + os.environ["PATH"], "APPDATA": self.tmp.name, "PYTHONUNBUFFERED": "1",
               # the Python this test runs on, though APPDATA is another folder now: with another one uv makes .venv anew
               "UV_PYTHON_INSTALL_DIR": os.environ.get("UV_PYTHON_INSTALL_DIR") or os.path.join(os.environ["APPDATA"], "uv", "python")}
        driving = Driving(bas[0])
        driving.start()
        self.addCleanup(driving.stop.set)
        with open(self.out, "wb") as out:
            p = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(ROOT, "start-agent.ps1"),
                                  "-Overlay", "-Shortcut"], env=env, stdout=out, stderr=subprocess.STDOUT,
                                 creationflags=subprocess.CREATE_NEW_CONSOLE)
        self.addCleanup(p.kill)
        self.until("the overlay", lambda: "overlay: waiting until you're in the car" in self.said(), 120, p)
        self.until("the agent", lambda: "you are DRIVING" in self.said(), 60, p)
        self.assertIsNone(self.window())
        game = subprocess.Popen([sys.executable, "-c", OPEN_GAME])
        self.addCleanup(game.wait)
        self.addCleanup(game.kill)
        self.until("the game", lambda: self.user.FindWindowW(None, GAME), 30, game)
        time.sleep(1.0)
        self.user.SetCursorPos(500, 600)                                                       # back in the game, as with a click
        self.mouse(0x0002, 0x0004)
        self.until("the game in front", lambda: self.front() == GAME, 5)
        driving.seat.set()
        self.until("the advice", lambda: "overlay: Against Bas: 0:37.45" in self.said(), 30, p)
        link = next(x.split(": ", 1)[1].strip() for x in self.said().splitlines() if x.startswith("Shortcut on your desktop: "))
        self.addCleanup(os.remove, link)
        self.assertEqual(os.path.basename(link), "teamdash agent and overlay.lnk")
        says = subprocess.run(["powershell", "-NoProfile", "-Command", f"(New-Object -ComObject WScript.Shell).CreateShortcut('{link}').Arguments"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertTrue(says.endswith('start-agent.ps1" -Overlay'), says)

        # in the pits: what this stint is about
        x, y, w, h = self.until("the window", self.window, 10)
        self.shot("1 pits")
        hwnd = self.user.FindWindowW(None, "teamdash overlay")
        style = self.user.GetWindowLongW(hwnd, -20)
        for name, bit in (("on top", 0x8), ("see-through", 0x80000), ("takes no focus", 0x08000000), ("not in the taskbar", 0x80)):
            self.assertTrue(style & bit, f"{name}: {style:#x}")
        big = self.user.GetSystemMetrics(1) / 1080
        self.assertAlmostEqual(w, 600 * big, delta=2)
        self.assertEqual(self.front(), GAME, "it took the keyboard as it came up")

        # the mouse: drag it, make it bigger
        self.user.SetCursorPos(x + 20, y + 20)
        self.mouse(0x0002)
        for k in range(1, 11):
            self.user.SetCursorPos(x + 20 - 10 * k, y + 20 + 5 * k)
            time.sleep(0.03)
        self.mouse(0x0004)
        self.until("dragged", lambda: self.read("overlay.json") and self.window()[:2] == (x - 100, y + 50), 5)
        self.assertEqual({k: v for k, v in json.loads(self.read("overlay.json")).items() if k != "size"}, {"x": x - 100, "y": y + 50})
        self.user.mouse_event(0x0800, 0, 0, 120, 0)
        self.until("bigger", lambda: json.loads(self.read("overlay.json") or "{}").get("size") == 1.05, 5)
        self.until("bigger on the screen", lambda: abs(self.window()[2] - 630 * big) <= 2, 5)
        self.assertEqual(self.front(), GAME, "a click took the keyboard")

        # another comparison chosen on the Coach page, while Jim is in the pits, and back
        acc, page = srv.teams.accounts, Browser(f"http://127.0.0.1:{srv.server_address[1]}")
        acc.add_member(1, acc.create_user("Jim", "jim-secret"), "owner")
        self.assertEqual(page("/api/login", {"name": "Jim", "password": "jim-secret"})[0], 200)
        choose = lambda ref: self.assertEqual(page("/api/coach/overlay", {"track": TRACK, "car": CAR, "ref": ref}), (200, {"ok": True}))
        choose("self")
        self.until("the choice", lambda: "overlay: Your best here: 0:38.13" in self.said(), 20, p)
        time.sleep(0.5)
        self.shot("2 chosen")
        self.assertIsNotNone(page("/api/coach")[1]["overlay"]["seen"]["has"])
        choose(None)
        self.until("the fastest teammate again", lambda: self.said().count("overlay: Against Bas: 0:37.45") == 2, 20, p)
        self.assertEqual(self.front(), GAME, "new advice took the keyboard")

        # a lap of 37 s, and another where this machine was too busy for a moment in the first (then that corner doesn't count)
        logged = lambda what: [x for x in map(json.loads, self.read("overlay-log.jsonl").split("\n")[:-1]) if x["what"] == what]
        driving.go.set()
        self.until("the out lap", lambda: self.window() and self.window()[3] < 60 * big, 20)
        self.until("counting down", lambda: 300 < driving.now.d < 395 and self.window() and self.window()[2] > 500 * big, 60)
        self.shot("3 countdown")
        result = self.until("how it went", lambda: logged("result"), 70)[0]
        self.shot("4 result")
        self.until("only the gap", lambda: self.window()[2] < 150 * big, 10)
        self.shot("5 gap")
        lap = self.until("a lap", lambda: logged("lap"), 90)[0]
        self.assertEqual((result["corner"], result["good"], result["against"]), (1, True, "Bas Tester"))
        self.assertLess(abs(result["lost"]), 0.03)
        self.assertLess(abs(lap["gap"]), 0.03)
        self.assertIn('"Jim"', json.dumps(hub.state()), "the agent sent nothing")
        self.assertEqual(self.said().count("!!"), 0, self.said())
        self.assertEqual(self.front(), GAME, "it took the keyboard on the way")

        # Ctrl+C in that window stops both
        subprocess.run([sys.executable, "-c", CTRL_C, str(p.pid)], check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.until("the starter stops", lambda: p.poll() is not None, 20)
        self.until("the overlay stops", lambda: "overlay: stopped" in self.said() and not self.window(), 10)
        with socket.socket() as s:
            s.bind(("127.0.0.1", ONLY_ONE))                                                    # nobody left that holds it
        print(self.said().encode("ascii", "replace").decode())                                 # a log of Python 3.12 has cp1252


if __name__ == "__main__":
    unittest.main()
