r"""The practice overlay (a trial): the Coach page's advice in a small window over iRacing, while you practise.

    .\start-agent.ps1 -Overlay            # the agent and the overlay, in one window; Ctrl+C stops both
    uv run overlay.py                     # only the overlay
    uv run overlay.py --try               # without iRacing: your best lap on the hub, driven again

At the three corners that cost you the most it says what to change, counts down with beeps to where the other driver
brakes (or is back at full throttle), and on the next straight how it went. It compares you with what you chose on the
Coach page for that track and car (Show this in the car), else with your fastest teammate there. Only in practice;
iRacing has to run in borderless window mode.

Drag the window where you want it, the mouse wheel makes it bigger or smaller, the right button closes it.

A process of its own next to agent.py: if it hangs or stops, the agent goes on sending the team's fuel and laps. It only
reads: iRacing's telemetry (60 times a second) and, with the agent's key, the hub. What it says and when is livecoach.py.
Standard library and pyirsdk.
"""
from __future__ import annotations

import argparse
import atexit
import errno
import itertools
import json
import math
import os
import shutil
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import wave
import zlib

import coach
from ibtsync import config_dir
from laps import STEP
from livecoach import COUNT_S, FILE, TICKS, Frame, LiveCoach, Plan

HZ = 60
FETCH_S = 10.0                # the hub is asked again this often, only while you're not driving
RETRY_S = 5.0                 # and this soon after it didn't answer
ONLY_ONE = 47813              # a port on this PC: who has it is the overlay that runs
PRACTICE = ("practice", "offline testing")
BG, INK, INK2, LINE = "#0c0c0c", "#f5f4f2", "#bdbab4", "#3a3835"
GOOD, BAD, ACCENT, NEAR, OFF, TROUGH = "#2fb457", "#ff6257", "#f73b00", "#ffb199", "#57544f", "#2a2927"
YOU, OTHER = "#3987e5", "#f73b00"                     # the dashboard's first two drivers
LOUD, QUIET = 0.9, 0.62       # how solid the window is: with something to say, and with only the gap


def say(text):
    """A line for whoever looks at the window it was started from, the agent's with start-agent.ps1 -Overlay."""
    print("overlay:", text, flush=True)


def went_wrong(e):
    """An error nobody expected, in one line: what and where."""
    at = traceback.extract_tb(e.__traceback__)[-1]
    return f"!! {type(e).__name__}: {e} ({os.path.basename(at.filename)}, line {at.lineno})"


# ---- the hub ------------------------------------------------------------------------------------------------------------
class Hub:
    """What to work on, from the team's hub, with the agent's key. Only reads."""

    def __init__(self, url, key, timeout=8.0):
        self.url, self.key, self.timeout = url.rstrip("/"), key, timeout
        self.seen = {}                     # path -> (ETag, answer)

    def get(self, path, **q):
        q = {k: v for k, v in q.items() if v}
        path += "?" + urllib.parse.urlencode(q) if q else ""
        tag, old = self.seen.get(path, (None, None))
        headers = {"X-Team-Key": self.key, **({"If-None-Match": tag} if tag else {})}
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url + path, headers=headers), timeout=self.timeout) as r:
                out, tag = json.loads(r.read()), r.headers.get("ETag")
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return old
            if e.code == 401:
                raise PermissionError("The hub doesn't know this agent key.") from None
            raise
        if tag:
            if len(self.seen) > 50:
                self.seen.clear()
            self.seen[path] = (tag, out)
        return out

    def plan(self, track, car, driver, against=None):
        """(Plan or None, why not): this driver against `against` (a teammate's name or "self"), else what they chose on the Coach
        page for here, else their fastest teammate there; who loses nothing to that one, against their own best corners."""
        ask = lambda ref: self.get("/api/coach", track=track, car=car, driver=driver, ref=ref)
        lap = lambda i: self.get("/api/laps/" + i)
        best = lambda who: lap(coach.pick(self.get("/api/laps")["laps"], track, car, who)[0]["id"])
        v = ask(None if not against else "self" if against == "self" else f"driver:{against}")
        sel, a, car_has = v["sel"], v["analysis"], v.get("overlay") or {}         # none with `against`, or from a hub of before
        kind, _, val = (car_has.get("ref") or "").partition(":")
        file, note = self.get("/api/coach/ghosts/" + val) if kind == "ghost" else None, car_has.get("note")
        here = coach.option(v["options"], track, car)
        if not here and not file:
            return None, "Nobody on the team has a clean lap here in this car yet."
        if not here or not coach.same(sel["driver"], driver):       # no laps of this driver here: that one's best lap
            names = [d["name"] for d in here["drivers"]] if here else []
            other = FILE if file else next((n for n in names if coach.same(n, against or val)), names[0])
            theirs = file or best(other)
            try:
                return Plan("learn", coach.analyze([theirs], [theirs]), theirs, other, note), None
            except ValueError:                                      # a track where nobody brakes: only the gap
                return Plan("gap", None, theirs, other, note), None
        if file:                                                    # onto our own laps' metres, as the Coach does it
            mine = best(driver)
            length = mine["track_len_m"]
            try:
                file = {**file, "ch": coach._fit(file, len(mine["ch"]["t"]), length), "track_len_m": length}
            except ValueError as e:                                 # another layout of the track
                return None, str(e)
            return Plan("advice" if a else "gap", a, file, FILE, note), None
        if a is None:                                               # nobody brakes, or one lap so far and nobody else's
            other = sel["ref"].partition(":")[2] or None
            return Plan("gap", None, best(other or driver), other, note), None
        if a["kind"] == "driver" and not a["worst"] and not against and not car_has.get("chosen"):
            own = ask("self")["analysis"]
            a = own if own and own["worst"] else a
        if a["kind"] == "self":
            return Plan("advice", a, lap(a["mine"]["best_id"]), None, note), None
        return Plan("advice", a, lap(a["ref"]["best_id"]), a["ref"]["driver"], note), None


class Fetcher(threading.Thread):
    """Keeps the plan up to date, in a thread of its own: as you get to a track, and while you're in the pits or out of the car
    (your new laps get to the hub a minute after you leave it). On the track only as long as it has nothing yet."""

    def __init__(self, hub, against=None):
        super().__init__(daemon=True)
        self.hub, self.against = hub, against
        self.where = None                  # (track, car, driver), set by the telemetry's thread
        self.driving = False
        self.got = None                    # (where, plan, why not)
        self.trouble = self.told = None    # what went wrong the last time; what was said about it
        self.wake = threading.Event()

    def go(self, where, driving):
        new = where != self.where
        self.where, self.driving = where, driving
        if new:
            self.wake.set()

    def run(self):
        while True:
            self.wake.wait(self.once())
            self.wake.clear()

    def once(self):
        """Ask the hub if it's time to; the seconds until the next look."""
        where = self.where
        if not where or self.driving and self.got and self.got[0] == where:
            return FETCH_S
        try:
            self.got, self.trouble = (where, *self.hub.plan(*where, self.against)), None
        except PermissionError as e:
            self.trouble = str(e)
        except Exception as e:                 # whatever the hub answers, the next time may do
            self.trouble = f"No answer from the hub ({getattr(e, 'reason', None) or type(e).__name__})."
        text = self.trouble or self.got[2]
        if text and text != self.told:
            say(text)
        self.told = text
        return RETRY_S if self.trouble else FETCH_S


# ---- iRacing ------------------------------------------------------------------------------------------------------------
class Sim:
    """iRacing's telemetry. read() waits for the next frame: ("car", Frame) while you sit in the car in a practice, else
    why there's nothing to coach: "closed", "away" (the garage, a replay, a teammate drives), "session" (no practice),
    "wet" (the track is declared wet; with a Frame too).

    where: (track, car, driver) of the practice you're in, in the garage too; None in any other session, so nobody asks
    the hub anything during a race."""

    def __init__(self, ir):
        self.ir, self.where, self.last = ir, None, None
        self.num = None                    # the session `where` is about
        self.read_it = False               # since we got in the car

    def _session(self):
        """Which track, car and driver, if it's a practice; read once as you get in the car, as it takes a moment."""
        ir = self.ir
        di = ir["DriverInfo"] or {}
        cars = di.get("Drivers") or []
        mine = [d for d in cars if d.get("CarIdx") == di.get("DriverCarIdx")]
        me = next((d for d in mine if d.get("UserID") == di.get("DriverUserID")), {})
        if not me and mine and not ir["OnPitRoad"]:      # in the pits it may still be the one who drove before us
            me = mine[0]
        sessions = (ir["SessionInfo"] or {}).get("Sessions") or []
        kind = next((s.get("SessionType") for s in sessions if s.get("SessionNum") == self.num), None)
        where = ((ir["WeekendInfo"] or {}).get("TrackName"), me.get("CarPath"), me.get("UserName"))
        self.read_it = bool(kind and all(where))         # else it isn't all there yet: the next frame again
        self.where = where if self.read_it and kind.lower() in PRACTICE else None

    def read(self):
        ir = self.ir
        if not (ir.is_initialized and ir.is_connected):
            if ir.is_initialized:
                ir.shutdown()
            self.last = self.where = self.num = None
            ir.startup()
            time.sleep(1.0)
            return "closed", None
        ir.freeze_var_buffer_latest()          # waits for iRacing's next frame, at most 32 ms
        try:
            return self._frame()
        finally:
            ir.unfreeze_var_buffer_latest()

    def _frame(self):
        ir = self.ir
        t = ir["SessionTime"]
        if self.last and self.last[0] == t:    # no new frame: never spin
            time.sleep(0.003)
            return self.last[1]
        out = self._look(t)
        if out[1] is None:
            time.sleep(0.05)
        self.last = (t, out)
        return out

    def _look(self, t):
        ir = self.ir
        if ir["SessionNum"] != self.num:
            self.num, self.where, self.read_it = ir["SessionNum"], None, False
        if not ir["IsOnTrack"]:                # "physics running with player in car"
            self.read_it = False
            return "away", None
        if not self.read_it:
            self._session()
        d, p = ir["LapDist"], ir["LapDistPct"]
        if not self.read_it or d is None or p is None or p < 0:
            return "away", None
        if self.where is None:
            return "session", None
        f = Frame(t, d, p, ir["Speed"], ir["Throttle"], ir["Brake"], bool(ir["OnPitRoad"]), ir["PlayerTrackSurface"] == 0,
                  ir["PlayerCarMyIncidentCount"] or 0)
        return "wet" if ir["WeatherDeclaredWet"] else "car", f


def iracing():
    """The simulator through pyirsdk, without the line it prints every second as long as iRacing isn't there (we say once
    that we wait for it); None when pyirsdk isn't installed."""
    try:
        import irsdk
    except ImportError:
        return None
    irsdk.print = lambda *_: None
    return Sim(irsdk.IRSDK())


def play(laps, t0=0.0, hz=HZ):
    """Laps from the hub driven again, one after the other, as frames of telemetry."""
    k, start = 0, t0
    for lap in laps:
        ch, n, length = lap["ch"], len(lap["ch"]["t"]), lap["track_len_m"]
        at, ts = [i * STEP for i in range(n)] + [length], ch["t"] + [lap["lap_time"]]
        j = 0
        while (t := t0 + k / hz) < start + lap["lap_time"]:
            while j < n - 1 and ts[j + 1] <= t - start:
                j += 1
            x = (t - start - ts[j]) / (ts[j + 1] - ts[j]) if ts[j + 1] > ts[j] else 0.0
            i = min(j + 1, n - 1)
            v, thr, brk = (ch[c][j] + (ch[c][i] - ch[c][j]) * x for c in ("v", "thr", "brk"))
            d = at[j] + (at[j + 1] - at[j]) * x
            yield Frame(t, d, d / length, v / 3.6, thr / 100, brk / 100)
            k += 1
        start += lap["lap_time"]


class Replay:
    """--try: a lap from the hub instead of iRacing, in real time: a moment in the pits, the last metres to the line, then lap after lap."""

    def __init__(self, lap, where, pits_s=6.0):
        self.where, self.start = where, time.monotonic() + pits_s
        self.pits = Frame(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, True)
        self.frames = enumerate(itertools.dropwhile(lambda f: f.p < 0.98, play(itertools.repeat(lap), 1000.0)))

    def read(self):
        if time.monotonic() < self.start:
            time.sleep(0.05)
            return "car", self.pits
        k, f = next(self.frames)
        time.sleep(max(0.0, self.start + k / HZ - time.monotonic()))
        return "car", f


# ---- sound ------------------------------------------------------------------------------------------------------------
class Sound:
    """The beeps: two short ones, then a longer and higher one at the point itself (higher still for the throttle)."""
    TONES = {"tick": (880, 0.07), "brake": (1320, 0.22), "throttle": (1760, 0.16)}

    def __init__(self, on=True, volume=0.6):
        self.out, self.files, self.told = None, {}, False
        if not on:
            return
        try:
            import winsound
        except ImportError:
            say("no beeps: they need Windows")
            return
        folder = tempfile.mkdtemp(prefix="teamdash_")
        atexit.register(shutil.rmtree, folder, ignore_errors=True)
        self.out = winsound
        self.files = {name: self.tone(os.path.join(folder, name + ".wav"), *t, volume) for name, t in self.TONES.items()}

    def play(self, name):
        """At once, while we go on reading telemetry."""
        if not self.out:
            return
        try:
            self.out.PlaySound(self.files[name], self.out.SND_FILENAME | self.out.SND_ASYNC | self.out.SND_NODEFAULT)
        except RuntimeError as e:              # no sound device, or a headset that was just switched off
            if not self.told:
                say(f"no beep: {e}")
            self.told = True

    @staticmethod
    def tone(path, freq, secs, volume, rate=44100):
        n = int(rate * secs)
        soft = lambda i: min(1.0, i / (rate * 0.004), (n - i) / (rate * 0.01))          # no clicks
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            at = lambda i: int(32767 * volume * soft(i) * math.sin(2 * math.pi * freq * i / rate))
            w.writeframes(b"".join(struct.pack("<h", at(i)) for i in range(n)))
        return path


# ---- the graph ----------------------------------------------------------------------------------------------------------
def _rgb(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def _stroke(px, w, top, h, ys, colour, thick):
    """A line through ys (a height per column) into the pixels px, with soft edges: Tk's own lines are jagged on Windows."""
    col = _rgb(colour)
    for x in range(w):
        cover = {}
        for part in (-1, 0, 1):                # three slices of the column
            q = max(0.0, min(w - 1.0, x + part / 3))
            i = min(int(q), w - 2)
            slope = ys[i + 1] - ys[i]
            y, half = ys[i] + slope * (q - i), thick / 2 * math.sqrt(1 + slope * slope)
            lo, hi = max(top, y - half), min(top + h, y + half)
            for row in range(int(lo), math.ceil(hi)):
                cover[row] = cover.get(row, 0.0) + max(0.0, min(hi, row + 1) - max(lo, row)) / 3
        for row, c in cover.items():
            o = (row * w + x) * 3
            for k in range(3):
                px[o + k] = round(px[o + k] + (col[k] - px[o + k]) * min(1.0, c))


def _png(px, w, h):
    rows = b"".join(b"\0" + bytes(px[y * w * 3:(y + 1) * w * 3]) for y in range(h))
    part = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    head = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", head) + part(b"IDAT", zlib.compress(rows, 1)) + part(b"IEND", b"")


def graph(g, w, h, thick=2.2):
    """The corner just driven as a PNG: the speed, and under it the pedal the advice was about; ours over the other's."""
    px = bytearray(_rgb(BG) * (w * h))
    line = bytes(_rgb(LINE) * w)
    gap = max(4, round(h * 0.07))
    up = round((h - gap) * 0.6)
    slow, fast = min(min(x) for x in g["v"]), max(max(x) for x in g["v"])
    parts = ((g["v"], 0, up, slow, max(fast, slow + 1)), (g[g["pedal"]], up + gap, h - up - gap, 0, 100))
    for (mine, other), top, high, lo, hi in parts:
        for y in (top, top + high - 1):
            px[y * w * 3:(y + 1) * w * 3] = line
        room = high - 2 * thick
        for values, colour in ((other, OTHER), (mine, YOU)):
            n = len(values) - 1
            ys = []
            for x in range(w):
                q = x * n / (w - 1)
                i = min(int(q), n - 1)
                v = values[i] + (values[i + 1] - values[i]) * (q - i)
                ys.append(top + thick + room * (1 - (v - lo) / (hi - lo)))
            _stroke(px, w, top, high, ys, colour, thick)
    return _png(px, w, h)


# ---- the window ---------------------------------------------------------------------------------------------------------
class Window:
    """The overlay itself. Sizes are for a screen 1080 pixels high and grow with it."""
    W, PAD, GAP_W, DIST_W, BAR_H, GRAPH_H = 600, 16, 104, 80, 16, 124      # with only the gap it's as narrow as that

    def __init__(self, path, graphs=True, size=None, tk=None):
        if os.name == "nt":                    # real pixels, also when Windows enlarges everything
            try:
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except (ImportError, AttributeError, OSError):
                pass
        if tk is None:
            import tkinter as tk
        self.tk, self.path, self.graphs = tk, path, graphs
        self.root = root = tk.Tk()
        root.withdraw()
        root.title("teamdash overlay")
        root.configure(bg=BG)
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", LOUD)        # from the start: Windows makes the window anew the first time this changes
        self.family = "Segoe UI" if os.name == "nt" else "Helvetica Neue"
        self.screen = root.winfo_screenheight() / 1080
        saved = {"size": size} if size else read_json(path)
        big = saved.get("size")
        self.size = big if isinstance(big, (int, float)) and 0.5 <= big <= 2.5 else 1.0
        self.xy = (saved["x"], saved["y"]) if all(isinstance(saved.get(k), int) for k in "xy") else None
        self.c = tk.Canvas(root, bg=BG, highlightthickness=0)
        self.c.pack(fill="both", expand=True)
        root.bind("<ButtonPress-1>", self._grab)
        root.bind("<B1-Motion>", self._drag)
        root.bind("<ButtonRelease-1>", self._drop)
        root.bind("<MouseWheel>", self._wheel)
        root.bind("<Button-2>" if sys.platform == "darwin" else "<Button-3>", lambda e: root.destroy())
        self.shown, self.alpha, self.key, self.image = False, None, None, None
        self.box = self.grabbed = None         # (width, height, x, y); where the mouse holds it
        self.held = (None, -1e9)               # the gap on the screen, and since when
        if os.name == "nt":
            self._unseen()

    def _unseen(self):
        """Windows: Tk makes the first window it shows the active one (SetActiveWindow in its tkWinWm.c), which took the keyboard from
        iRacing as you got in the car. So that happens now, as it starts, invisible, and who had the keyboard gets it back."""
        import ctypes
        from ctypes import wintypes
        user = ctypes.WinDLL("user32")
        user.GetForegroundWindow.restype, user.SetForegroundWindow.argtypes = wintypes.HWND, (wintypes.HWND,)
        front = user.GetForegroundWindow()
        self.root.attributes("-alpha", 0.0)
        self.root.geometry("1x1+0+0")
        self.root.deiconify()
        self.root.update()
        self.root.withdraw()
        if front:
            user.SetForegroundWindow(front)

    # ---- where it is and how big
    def px(self, n):
        return round(n * self.screen * self.size)

    def _grab(self, e):
        self.grabbed = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _drag(self, e):
        self.xy = (e.x_root - self.grabbed[0], e.y_root - self.grabbed[1])
        self._place()

    def _drop(self, e):
        """Let go of: where the mouse is now, as on a busy PC its last move doesn't always come."""
        if self.grabbed and self.box[2:] != (e.x_root - self.grabbed[0], e.y_root - self.grabbed[1]):
            self._drag(e)
        self._save()

    def _wheel(self, e):
        x, y = self.box[2] + self.px(self.W) / 2, self.box[3]
        self.size = round(max(0.5, min(2.5, self.size * (1.05 if e.delta > 0 else 1 / 1.05))), 3)
        self.xy, self.key = (round(x - self.px(self.W) / 2), y), None
        self._save()

    def _save(self):
        if self.xy is None:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump({"x": self.xy[0], "y": self.xy[1], "size": self.size}, f)
        except OSError:
            pass                               # then it's at its first place again the next time

    def _place(self, h=None, w=None):
        w, h = w or self.box[0], h or self.box[1]
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x, y = self.xy or ((sw - self.px(self.W)) // 2, round(sh * 0.05))
        self.box = (w, h, x, y)
        self.root.geometry(f"{w}x{h}+{x}+{y}")          # "+-5": left of the first screen

    # ---- on and off
    def hide(self):
        if self.shown:
            self.root.withdraw()
            self.shown = False

    def _show(self, alpha):
        if self.shown and alpha == self.alpha:
            return
        if not self.shown:
            self.root.deiconify()
            self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", alpha)
        self.shown, self.alpha = True, alpha
        if os.name == "nt":
            self._quiet()

    def _quiet(self):
        """Windows: a click on it doesn't take the keyboard from iRacing; round corners where Windows has them."""
        try:
            import ctypes
            from ctypes import wintypes
            user, dwm = ctypes.WinDLL("user32"), ctypes.WinDLL("dwmapi")
            user.GetAncestor.restype, user.GetAncestor.argtypes = wintypes.HWND, (wintypes.HWND, wintypes.UINT)
            user.GetWindowLongW.restype, user.GetWindowLongW.argtypes = wintypes.LONG, (wintypes.HWND, ctypes.c_int)
            user.SetWindowLongW.restype, user.SetWindowLongW.argtypes = wintypes.LONG, (wintypes.HWND, ctypes.c_int, wintypes.LONG)
            dwm.DwmSetWindowAttribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
            hwnd = user.GetAncestor(self.root.winfo_id(), 2)                                 # the window around Tk's own
            user.SetWindowLongW(hwnd, -20, user.GetWindowLongW(hwnd, -20) | 0x08000000)      # GWL_EXSTYLE, WS_EX_NOACTIVATE
            dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)            # round; Windows 11 only
        except (ImportError, AttributeError, OSError) as e:
            say(f"the window stays plain ({e})")

    # ---- drawing
    def font(self, size, weight="normal"):
        return (self.family, -self.px(size), weight)

    def _text(self, x, y, text, size, colour=INK, weight="normal", anchor="nw", room=None):
        """A text, smaller when it doesn't fit its room."""
        item = self.c.create_text(self.px(x), self.px(y), text=text, fill=colour, font=self.font(size, weight), anchor=anchor)
        while room and size > 15:
            box = self.c.bbox(item)
            if box[2] - box[0] <= self.px(room):
                break
            size -= 1
            self.c.itemconfigure(item, font=self.font(size, weight))
        return item

    def draw(self, view, live):
        """What LiveCoach.view says. All of it is drawn again only when it says something else; the gap, the distance and
        the bar just change."""
        mode = view["mode"]
        todo = live.todo() if mode == "pits" else None
        loud = mode != "drive" or bool(view["text"])
        key = (mode, str(todo), *(view.get(k) for k in ("over", "text", "good", "look")), view.get("bar") is None,
               id(view.get("graph")), self.size)
        if key != self.key:
            self.key = key
            self.c.delete("all")
            h = (self._pits(*todo) if mode == "pits" else self._drive(view, live) if mode == "drive" else
                 self._note(view.get("text") or "Out lap: it starts at the line"))
            self._place(self.px(h), self.px(self.W if loud else self.PAD + self.GAP_W))
        if mode == "drive":
            self._move(view)
        self._show(LOUD if loud else QUIET)

    def _pits(self, title, lines):
        self._text(self.PAD, 12, title, 17, INK, "bold", room=self.W - 2 * self.PAD)
        y = 42
        for corner, what, cost in lines:
            if corner:
                self._text(self.PAD, y, corner, 16, INK2)
            room = self.W - 2 * self.PAD - (160 if corner else 0)
            self._text(self.PAD + (90 if corner else 0), y, what, 16, GOOD if what == "Done" else INK, room=room)
            self._text(self.W - self.PAD, y, cost, 16, INK2, anchor="ne")
            y += 26
        return y + 10

    def _note(self, text):
        self._text(self.PAD, 12, text, 17, INK2, room=self.W - 2 * self.PAD)
        return 46

    def _drive(self, v, live):
        x = self.PAD + self.GAP_W
        self.gap = self._text(self.PAD, 9, "", 30, INK, "bold")
        self._text(self.PAD, 46, f"s to {live.name or 'your best'}", 14, INK2, room=self.GAP_W - 8)
        self.dist = self.bar = None
        if not v["text"]:
            return 72
        room = self.W - x - self.PAD - (self.DIST_W if v["dist"] is not None else 0)
        self._text(x, 11, v["over"], 15, INK2, room=room)
        self._text(x, 30, v["text"], 27, GOOD if v["good"] else INK, "bold", room=room)
        y = 74
        if v["bar"] is not None:
            self.dist = self._text(self.W - self.PAD, 34, "", 21, INK2, "bold", anchor="ne")
            box = [self.px(k) for k in (self.PAD, y, self.W - self.PAD, y + self.BAR_H)]
            self.c.create_rectangle(*box, fill=TROUGH, outline="")
            self.bar = self.c.create_rectangle(*box, fill={"now": ACCENT, "near": NEAR, "off": OFF}.get(v["look"], INK), outline="")
            for t in TICKS:
                q = box[0] + (box[2] - box[0]) * (1 - t / COUNT_S)
                self.c.create_rectangle(q - 1, box[1], q + 1, box[3], fill=BG, outline="")
            self.span = box
            y += self.BAR_H + 14
        elif v["graph"] and self.graphs:
            w, h = self.px(self.W - 2 * self.PAD), self.px(self.GRAPH_H)
            thick = max(2.0, 2.4 * self.screen * self.size)
            self.image = self.tk.PhotoImage(master=self.root, data=graph(v["graph"], w, h, thick))
            q = self.PAD
            q = self._key(q, y, "Speed and brake" if v["graph"]["pedal"] == "brk" else "Speed and throttle", None)
            q = self._key(q, y, "You", YOU)
            self._key(q, y, live.name[0].upper() + live.name[1:] if live.name else "Your best", OTHER)
            self.c.create_image(self.px(self.PAD), self.px(y + 22), image=self.image, anchor="nw")
            y += 22 + self.GRAPH_H + 12
        return y

    def _key(self, x, y, text, colour):
        """A word of the graph's legend, with its line; where the next one starts."""
        if colour:
            self.c.create_rectangle(self.px(x), self.px(y + 8), self.px(x + 16), self.px(y + 11), fill=colour, outline="")
            x += 22
        item = self._text(x, y, text, 14, INK2)
        return self.c.bbox(item)[2] / (self.screen * self.size) + 18

    def _move(self, v):
        """What changes all the time: the gap (ten times a second, so you can read it), the distance and the bar."""
        now = time.monotonic()
        if now - self.held[1] >= 0.1:
            g = v["gap"]
            t = "\u2013" if g is None else f"{g:+.2f}".replace("-", "\u2212") if abs(g) >= 0.005 else "0.00"     # none: after a reset
            self.held = ((t, BAD if t[:1] == "+" else GOOD if t[:1] == "\u2212" else INK), now)
        self.c.itemconfigure(self.gap, text=self.held[0][0], fill=self.held[0][1])
        if self.bar:
            a, top, b, low = self.span
            self.c.coords(self.bar, a, top, a + (b - a) * v["bar"], low)
            self.c.itemconfigure(self.dist, text="" if v["dist"] is None else f"{v['dist']} m")


# ---- together -----------------------------------------------------------------------------------------------------------
class Overlay:
    """The telemetry's thread: frames in, beeps and a view out. The window draws the newest view in the main thread."""
    WORDS = {"closed": "waiting for iRacing", "away": "waiting until you're in the car", "session": "no practice: nothing to show",
             "wet": "the track is declared wet and the laps to compare with are dry ones: nothing to show"}

    def __init__(self, sim, fetcher, sound, log=None):
        self.sim, self.fetcher, self.sound, self.log = sim, fetcher, sound, log
        self.live = self.plan = self.view = None
        self.state = self.where = None

    def step(self):
        """One frame."""
        state, f = self.sim.read()
        if state != self.state:
            self.state = state
            if state in self.WORDS:
                say(self.WORDS[state])
        where = self.sim.where
        self.fetcher.go(where, f is not None and not f.pit)
        if state != "car":
            self.view = self._note("Declared wet: no coaching, the laps to compare with are dry ones.") if f and f.pit else None
            return
        got = self.fetcher.got
        plan, why = got[1:] if got and got[0] == where else (None, None)
        if plan is not self.plan and (f.pit or self.live is None or where != self.where):       # new advice: only in the pits
            self._take(plan, where)
        if self.live is None:
            self.view = self._note(why or self.fetcher.trouble or "Asking the hub for your laps here.") if f.pit else None
            return
        for what, x in self.live.update(f):
            if what == "beep":
                self.sound.play(x)
            else:
                self._tell(what, x)
        self.view = (self.live.view, self.live)

    @staticmethod
    def _note(text):
        return {"mode": "note", "text": text}, None

    def _take(self, plan, where):
        """Another plan; the same one again keeps what's done by now."""
        known = lambda p: p and (p.kind, p.analysis, p.lap["id"], p.note)
        if known(plan) != known(self.plan) or where != self.where:
            self.live = LiveCoach(plan) if plan else None
            if plan:
                title, lines = self.live.todo()
                for text in [title] + ["  " + " ".join(x for x in line if x) for line in lines]:
                    say(text)
        self.plan, self.where = plan, where

    def _tell(self, what, x):
        """A corner's result, a lap or a hole in it: a line to read back later, and one in the log."""
        if what == "result":
            say(f"{x['over']}. {x['text']}")
        elif what == "hole":
            say(f"no telemetry for {x['secs']:.1f} s at {x['d']} m, so that corner doesn't count")
        else:
            say(f"Lap: {int(x['time'] // 60)}:{x['time'] % 60:06.3f}, {x['gap']:+.2f} s")
        if self.log:
            self.log({"what": what, "track": self.where[0], "car": self.where[1], "against": self.plan.other or "self",
                      **{k: v for k, v in x.items() if k not in ("graph", "over")}})

    def run(self):
        told = None
        while True:
            try:
                self.step()
            except Exception as e:             # say it and go on: a strange frame is no reason to stop
                text = went_wrong(e)
                if text != told:
                    say(text)
                told = text
                time.sleep(1.0)


def read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as f:       # Windows PowerShell 5.1 writes a BOM
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def logger(path):
    """Each corner's result and each lap as a line of JSON, to see after a while whether it helps. Stays on this PC."""
    def write(x):
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"at": round(time.time()), **x}) + "\n")
        except OSError:
            pass
    return write


def who_am_i(hub, driver, name):
    """For --try: the track and car this driver drove last, and their name as their laps have it. ValueError says who
    there are."""
    opts = hub.get("/api/coach")["options"]
    names = {d["name"] for g in opts for d in g["drivers"]}
    want = (driver or name or "").strip().lower()
    found = [n for n in names if n.lower() == want] or [n for n in names if want and want in n.lower()]
    if not names:
        raise ValueError("There are no laps on the hub yet.")
    if len(found) != 1:
        raise ValueError("Who are you? Add --driver with one of these names: " + ", ".join(sorted(names)))
    last = lambda g: max((d["last"] for d in g["drivers"] if d["name"] == found[0]), default=-1)
    g = max(opts, key=last)
    return g["track_path"], g["car_path"], found[0]


def main():
    saved = read_json(os.path.join(config_dir(), "agent.json"))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hub", default=saved.get("hub"), help="the hub's address (default: the agent's)")
    ap.add_argument("--key", default=os.environ.get("TEAMDASH_KEY") or saved.get("key"), help="the agent key (default: the agent's)")
    ap.add_argument("--against", metavar="NAME", help="a teammate's name as on the Coach page, or self: your own best corners "
                                                      "(default: what you chose on the Coach page, else your fastest teammate)")
    ap.add_argument("--no-beeps", action="store_true", help="only the window")
    ap.add_argument("--volume", type=float, default=0.6, help="of the beeps, 0 to 1 (default %(default)s)")
    ap.add_argument("--no-graph", action="store_true", help="only words after a corner")
    ap.add_argument("--size", type=float, help="of the window: 1 is normal, 0.5 to 2.5; also puts it back in its first place")
    ap.add_argument("--try", dest="replay", action="store_true", help="without iRacing: your best lap on the hub, driven again")
    ap.add_argument("--driver", help="with --try: your name in iRacing")
    args = ap.parse_args()
    if not args.hub or not args.key:
        return "No hub or agent key yet: start the agent once with start-agent.ps1, or give --hub and --key."
    with socket.socket() as lock:
        try:
            lock.bind(("127.0.0.1", ONLY_ONE))
        except OSError as e:
            if e.errno == errno.EADDRINUSE:    # else Windows keeps that port for something else: then without
                return "The overlay is already running."
        return start(args, saved)


def start(args, saved):
    """Runs until the window is closed or Ctrl+C; why not, if it can't."""
    hub = Hub(args.hub, args.key)
    fetcher = Fetcher(hub, args.against)
    if args.replay:
        try:
            where = who_am_i(hub, args.driver, saved.get("name"))
            plan, why = hub.plan(*where, args.against)
            if plan is None:
                return why
            best = coach.pick(hub.get("/api/laps")["laps"], *where)[0]
            sim = Replay(hub.get("/api/laps/" + best["id"]), where)
        except (ValueError, PermissionError) as e:
            return str(e)
        except OSError as e:
            return f"No answer from the hub at {args.hub}: {getattr(e, 'reason', e)}"
        fetcher.got = (where, plan, None)
        log = None
    else:
        sim, log = iracing(), logger(os.path.join(config_dir(), "overlay-log.jsonl"))
        if sim is None:
            return "pyirsdk is not installed: uv sync"
    overlay = Overlay(sim, fetcher, Sound(not args.no_beeps, max(0.0, min(1.0, args.volume))), log)
    window = Window(os.path.join(config_dir(), "overlay.json"), not args.no_graph, args.size)
    say("it runs, and shows up once you're in the car. Drag it where you want it; the mouse wheel changes its size, the right "
        "button stops it")
    if args.against:
        say(f"it compares you with {'your own best corners' if args.against == 'self' else args.against} (--against), whatever you choose "
            "on the Coach page")
    stop = threading.Event()                   # Ctrl+C: Tk would only report it and leave the window as it is
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    fetcher.start()
    threading.Thread(target=overlay.run, daemon=True).start()
    told = None

    def tick():
        nonlocal told
        if stop.is_set():
            window.root.destroy()
            return
        try:
            view = overlay.view
            window.draw(*view) if view else window.hide()
        except Exception as e:                 # the next view may do
            text = went_wrong(e)
            if text != told:
                say(text)
            told = text
        window.root.after(15, tick)
    window.root.after(50, tick)
    window.root.mainloop()
    say("stopped")
    return None


if __name__ == "__main__":
    sys.exit(main())
