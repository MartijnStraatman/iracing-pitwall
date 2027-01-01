"""iRacing's own lap files (.olap: optimal lap, .blap: best lap; what a VRS datapack has as its ghost
lap) as a lap on the hub's grid, to compare your laps with on the Coach page. Standard library only.

The layout (version 3; eight files looked at, of six tracks with 3, 5 and 6 sectors, one of them from a
VRS datapack, iRacing builds of December 2024 to December 2026; public notes on it:
github.com/BoYanZh/GhostCarGenerator):
  0x000  'OLAP' or 'BLAP', u32 version
  0x010  driver (latin-1 in files of 2024 and 2025, iRacing writes UTF-8 since), 0x090 car path, 0x53E track
         path (its parts joined by a backslash)
  0x5B0  u32 0, f32 lap time, u32 3, u32 number of sectors
  0x5C0  per sector 32 bytes: f32 start m, f32 end m, u32 samples, f32 spacing, f32, f32, f32 sector time, u32 3
  then   per sector its samples, 28 bytes each: f32 time in the sector, 5 x f32, then throttle, brake,
         clutch (0-255) and a gear byte. A sector's first one is where the sector before ended.
The 3 before the number of sectors is a 3 in every file. It was taken for that number at first, as the only
files then were of Misano, which has 3: any track with another number was refused (until 2027-01-01).
There's no speed, steering or GPS in them: the speed is distance over time.

GhostStore keeps each user's files to themselves (VRS allows a datapack for personal use only):
<data>/ghosts/<user id>/<id>.json.gz, never in LapStore, which the whole team sees.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import struct
import threading
import time

from laps import STEP

MAX_FILE = 4_000_000           # bytes; Misano's is 60 KB, a 25 km track's under 400 KB
ID_RE = re.compile(r"^[0-9a-f]{16}$")
TABLE = 0x5B0                  # the lap time and the number of sectors, then the sectors, then their samples
SECTOR = struct.Struct("<ffIffffI")
SAMPLE = 28


def _text(d, off, n=64):
    raw = d[off:off + n].split(b"\0", 1)[0]
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return raw.decode("latin-1").strip()


def _at(xs, ys, x, i):
    """ys at x between points i and i + 1 of xs."""
    a, b = xs[i], xs[i + 1]
    f = (x - a) / (b - a) if b > a else 0.0
    return ys[i] + (ys[i + 1] - ys[i]) * min(1.0, max(0.0, f))


def read(data):
    """The bytes of an .olap/.blap -> {"kind", "driver", "car_path", "track_path", "track_len_m",
    "lap_time", "step", "ch": {t, v, thr, brk}} on a grid of STEP metres. ValueError says why not."""
    if data[:4] not in (b"OLAP", b"BLAP"):
        raise ValueError("This isn't an iRacing lap file (.olap or .blap).")

    def unknown(why):                              # says enough to go on with only a picture of the page
        version = struct.unpack_from("<I", data, 4)[0]
        return ValueError(f"This lap file has a layout this hub doesn't know (version {version}: {why}).")
    try:
        lap_time, _, n_sec = struct.unpack_from("<fII", data, TABLE + 4)
        if not (math.isfinite(lap_time) and 10 <= lap_time <= 3600 and 1 <= n_sec <= 64):
            raise unknown("no lap time or sectors where they should be")
        secs = [SECTOR.unpack_from(data, TABLE + 16 + SECTOR.size * k) for k in range(n_sec)]
        off = TABLE + 16 + SECTOR.size * n_sec
        xs, ts, thr, brk, base, length = [], [], [], [], 0.0, 0.0
        for a, b, n, _, _, _, st, _ in secs:
            if not (all(math.isfinite(q) for q in (a, b, st)) and abs(a - length) < 1 and a < b <= 40000
                    and 2 <= n <= 50000 and st > 0):
                raise unknown("its sectors don't join up")
            for k in range(n):
                t = struct.unpack_from("<f", data, off)[0]
                p, q = data[off + 24], data[off + 25]
                off += SAMPLE
                if k == 0 and xs:                  # where the sector before ended
                    continue
                xs.append(a + (b - a) * k / (n - 1))
                ts.append(base + t)
                thr.append(p / 2.55)
                brk.append(q / 2.55)
            base, length = base + st, b
    except (struct.error, IndexError):
        raise ValueError("This lap file is cut short.") from None
    if (length < 200 or not all(math.isfinite(t) for t in ts) or any(b < a for a, b in zip(ts, ts[1:]))
            or abs(base - lap_time) > 0.5):
        raise unknown("its times don't add up")
    n = int(length // STEP) + 1
    ch, i = {"t": [], "thr": [], "brk": []}, 0
    for g in range(n):
        x = g * STEP
        while i < len(xs) - 2 and xs[i + 1] < x:
            i += 1
        for k, ys in (("t", ts), ("thr", thr), ("brk", brk)):
            ch[k].append(_at(xs, ys, x, i))
    ch["v"] = []
    for g in range(n):                             # over 8 m, before the times are rounded
        a, b = max(0, g - 2), min(n - 1, g + 2)
        dt = ch["t"][b] - ch["t"][a]
        ch["v"].append(round(min(500.0, (b - a) * STEP / dt * 3.6), 1) if dt > 0 else 0.0)
    for k, dec in (("t", 3), ("thr", 1), ("brk", 1)):
        ch[k] = [round(x, dec) for x in ch[k]]
    car, track = _text(data, 0x90), _text(data, 0x53E)
    if not car or not track:
        raise unknown("no car or track where they should be")
    return {"kind": data[:4].decode().lower(), "driver": _text(data, 0x10) or None, "car_path": car.lower(),
            "track_path": re.sub(r"[\\/]+", " ", track).lower(), "track_len_m": round(length, 1),
            "lap_time": round(lap_time, 3), "step": STEP, "ch": ch}


class GhostStore:
    """Each user's own lap files. Every call names the user, and reaches only theirs."""

    MAX_FILES = 200                # per user

    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, "ghosts")
        self.lock = threading.Lock()
        self._seen = {}            # (user, id) -> its summary

    def _folder(self, uid):
        return os.path.join(self.dir, str(int(uid)))

    def _ids(self, uid):
        try:
            return [n[:-8] for n in os.listdir(self._folder(uid)) if n.endswith(".json.gz") and ID_RE.match(n[:-8])]
        except OSError:
            return []

    def _read(self, uid, gid):
        try:
            with gzip.open(os.path.join(self._folder(uid), gid + ".json.gz"), "rt", encoding="utf-8") as f:
                return {**json.load(f), "id": gid}
        except (OSError, ValueError):
            return None

    def add(self, uid, data, name=None, now=None):
        """(id, True if new). ValueError if it isn't a lap file, OverflowError at the user's limit."""
        g = read(data)
        gid = hashlib.sha256(data).hexdigest()[:16]
        g["name"] = re.sub(r"[\x00-\x1f]", "", str(name or ""))[:120].strip() or f"{g['kind']} file"
        g["uploaded"] = now or time.time()
        with self.lock:
            ids = self._ids(uid)
            if gid in ids:
                return gid, False
            if len(ids) >= self.MAX_FILES:
                raise OverflowError("You have as many lap files as fit here: delete one first.")
            os.makedirs(self._folder(uid), exist_ok=True)
            path = os.path.join(self._folder(uid), gid + ".json.gz")
            with open(path + ".tmp", "wb") as f:
                f.write(gzip.compress(json.dumps(g, separators=(",", ":")).encode("utf-8"), 6))
            os.replace(path + ".tmp", path)
        return gid, True

    def list(self, uid):
        with self.lock:
            out = []
            for gid in self._ids(uid):
                s = self._seen.get((uid, gid))
                if s is None:
                    g = self._read(uid, gid)
                    if g is None:
                        continue
                    s = self._seen[(uid, gid)] = {k: v for k, v in g.items() if k != "ch"}
                out.append(s)
        return sorted(out, key=lambda s: -(s.get("uploaded") or 0))

    def get(self, uid, gid):
        if not isinstance(gid, str) or not ID_RE.match(gid):
            return None
        with self.lock:
            return self._read(uid, gid)

    def delete(self, uid, gid):
        if not isinstance(gid, str) or not ID_RE.match(gid):
            return False
        with self.lock:
            self._seen.pop((uid, gid), None)
            try:
                os.remove(os.path.join(self._folder(uid), gid + ".json.gz"))
            except OSError:
                return False
        return True
