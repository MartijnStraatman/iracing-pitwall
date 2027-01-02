"""A pretend iRacing for the programs that read its telemetry live, the agent and the overlay: its shared memory, laid out as
pyirsdk reads it. In a file (irsdk.IRSDK().startup(test_file=...), on any system) or, on Windows, under iRacing's own
names, with its event for every frame and its status page, so the programs themselves find it."""
from __future__ import annotations

import http.server
import mmap
import struct
import threading

import irsdk

TYPES = {"?": 1, "i": 2, "f": 4, "d": 5}                 # irsdk's variable types
CARS = 64


def info(track, car, driver, user_id, kind="Practice", length_m=2000.0):
    """The session info: one car, its driver, one session. A blank line between the sections, as iRacing has it."""
    return f"""---
WeekendInfo:
 TrackName: {track}
 TrackID: 465
 TrackLength: {length_m / 1000:.2f} km
 TrackDisplayName: {track}
 TrackConfigName: Full
 SubSessionID: 0
 SessionID: 0
 TeamRacing: 0

SessionInfo:
 Sessions:
 - SessionNum: 0
   SessionType: {kind}
   SessionName: PRACTICE

DriverInfo:
 DriverCarIdx: 3
 DriverUserID: {user_id}
 Drivers:
 - CarIdx: 3
   UserName: {driver}
   UserID: {user_id}
   TeamName: BP-Racing
   CarNumber: "10"
   CarPath: {car}
   CarScreenName: Ferrari 296 GT3
   CarClassShortName: GT3
   CarClassColor: 0xffda59
   CarIsPaceCar: 0

...
"""


def values(f, lap=1, fuel=50.0, seat=True):
    """What iRacing says at a frame of the overlay's (livecoach.Frame) with this PC's driver in car 3; seat: in it, not in the garage."""
    every = lambda x, rest: [x if i == 3 else rest for i in range(CARS)]
    surface = 0 if f.off else 1 if f.pit else 3
    return {"SessionTime": f.t, "SessionNum": 0, "SessionState": 4, "IsOnTrack": seat, "LapDist": f.d, "LapDistPct": f.p,
            "Speed": f.v, "Throttle": f.thr, "Brake": f.brk, "OnPitRoad": f.pit, "PlayerTrackSurface": surface,
            "PlayerCarMyIncidentCount": f.inc, "WeatherDeclaredWet": False, "FuelLevel": fuel, "PlayerCarIdx": 3, "SessionFlags": 0,
            "SessionTimeRemain": 3600.0, "SessionLapsRemainEx": 32767, "CarIdxLapCompleted": every(lap - 1, -1),
            "CarIdxLapDistPct": every(f.p, -1.0), "CarIdxOnPitRoad": every(f.pit, False), "CarIdxTrackSurface": every(surface, -1),
            "CarIdxPosition": every(1, 0), "CarIdxClassPosition": every(1, 0), "CarIdxLastLapTime": every(0.0, -1.0),
            "CarIdxBestLapTime": every(0.0, -1.0), "CarIdxTireCompound": every(0, -1)}


class FakeSim:
    BUFFERS = 3                              # as iRacing: one is written while the others are read

    def __init__(self, session_info, first, path=None):
        """first: the variables with their first values; a number, or a list for one per car. path: the file (None: Windows' own)."""
        self.at, pos = {}, 0
        for name, x in first.items():
            one, n = (x[0], len(x)) if isinstance(x, list) else (x, 1)
            code = "?" if isinstance(one, bool) else "i" if isinstance(one, int) else "d" if name == "SessionTime" else "f"
            pos = (pos + 7) // 8 * 8
            self.at[name] = (TYPES[code], pos, n, struct.Struct(f"<{n}{code}"))
            pos += self.at[name][3].size
        text = session_info.encode("cp1252")
        heads, info_at = 112, 112 + 144 * len(self.at)
        self.first, self.size, self.tick, self.event = (info_at + len(text) + 31) // 16 * 16, pos, 0, None
        if path:
            with open(path, "wb") as f:
                f.write(bytes(irsdk.MEMMAPFILESIZE))
            self.file = open(path, "r+b")
            self.mem = mmap.mmap(self.file.fileno(), 0)
        else:
            self._windows()
        for i, (name, (kind, offset, n, _)) in enumerate(self.at.items()):
            struct.pack_into("<iii4x32s", self.mem, heads + 144 * i, kind, offset, n, name.encode("ascii"))
        self.mem[info_at:info_at + len(text)] = text
        for k in range(self.BUFFERS):
            struct.pack_into("<iiii", self.mem, 48 + 16 * k, 0, self.first + k * ((pos + 15) // 16 * 16), 0, 0)
        struct.pack_into("<10i", self.mem, 0, 2, 1, 60, 1, len(text), info_at, len(self.at), heads, self.BUFFERS, pos)
        self.frame(first)

    def _windows(self):
        import ctypes
        self.mem = mmap.mmap(-1, irsdk.MEMMAPFILESIZE, tagname=irsdk.MEMMAPFILE)
        self.kernel = ctypes.WinDLL("kernel32")
        self.kernel.CreateEventW.restype = ctypes.c_void_p
        self.kernel.PulseEvent.argtypes = self.kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        self.event = self.kernel.CreateEventW(None, True, False, irsdk.DATAVALIDEVENTNAME)

        class Status(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "9")
                self.end_headers()
                self.wfile.write(b"running:1")

            def log_message(self, *a):
                pass
        self.status = http.server.ThreadingHTTPServer(("127.0.0.1", 32034), Status)
        threading.Thread(target=self.status.serve_forever, daemon=True).start()

    def frame(self, now):
        """The next frame: into the oldest buffer, and only then its number."""
        self.tick += 1
        k = self.tick % self.BUFFERS
        buf = struct.unpack_from("<i", self.mem, 52 + 16 * k)[0]
        for name, x in now.items():
            _, offset, n, how = self.at[name]
            how.pack_into(self.mem, buf + offset, *(x if n > 1 else (x,)))
        struct.pack_into("<i", self.mem, 48 + 16 * k, self.tick)
        if self.event:
            self.kernel.PulseEvent(self.event)

    def close(self):
        struct.pack_into("<i", self.mem, 4, 0)       # not connected any more
        if self.event:
            self.status.shutdown()
            self.status.server_close()
            self.kernel.CloseHandle(self.event)
        self.mem.close()
        if hasattr(self, "file"):
            self.file.close()
