"""The Setup pages (experimental): on Setups the setup each lap was driven on, as a sheet laid out like iRacing's garage, and
where another one differs; on Setup files the team's own setup files (SetupFiles). Hub side, standard library only.

An agent's lap has its "rig" (ibtcar.py): the garage as iRacing writes it ("Chassis/LeftFront/Camber":
"-4.0 deg"; every car has its own options and names for them), the setup's name, and what the driver had on
the wheel that lap. Laps with the same garage are one setup, whatever it's called and whoever drove it
(setup_id): what you can't set (temperatures, wear, what follows from the rest) and what's for a run (the
fuel) doesn't count, and neither does what's on the wheel, which is the sheet's last part.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import os
import re
import statistics
import struct
import threading
import time
import unicodedata
import zlib
from urllib.parse import quote

KNOWN_V = 2                    # the "rig" this hub keeps whole (ibtcar.RIG_V), and the version it's stored as
RIG_V = 9                      # a newer agent's is taken too, up to here; that agent sends it again once the hub knows more
MAX_VALUES, MAX_KEY, MAX_TEXT = 200, 180, 60        # ibtcar's
# what's on the wheel: its name, the lowest and highest value, iRacing's option for it in the garage, unit, decimals
WHEEL = {"bias": ("Brake bias", 0, 100, r"BrakePressureBias", "%", 2), "abs": ("ABS", -1, 100, r"Abs(Setting)?", None, 0),
         "tc": ("Traction control", -1, 100, r"(Tc|TractionControl)(Setting)?", None, 0)}
NUMBERS = {"air": (-50, 80), "track_temp": (-50, 120), "fuel": (0, 500)}

# iRacing's names, by the end of them or the section they're in
MEASURED = re.compile(r"^(UpdateCount|Last\w+|TreadRemaining)$")            # from the last run, not a setting
FOLLOWS = re.compile(r"^(CornerWeight|F\w?[Ww]t[Dd]ist|CrossWeight|\w*SplitterHeight)$")      # from the springs, heights and fuel
ON_WHEEL = re.compile(r"^(BrakePressureBias|(Abs|Tc|ThrottleShape|TractionControl)\w*)$")
LOOKS = re.compile(r"^(\w*Led\w*|Dash\w*|DisplayPage)$")                      # the lights and the dash
CALC = re.compile(r"^Aero\w*Calc")                                          # the garage's calculator


# ---- a lap's "rig", as an agent sends it -------------------------------------------------------------
def _num(v, what, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"rig: {what} out of range")
    return round(float(v), 2)


def validate(rig):
    """A lap's "rig" as it's stored; ValueError says what's wrong."""
    if not isinstance(rig, dict) or not isinstance(rig.get("setup"), dict):
        raise ValueError("rig: no setup")
    v, values, dc = rig.get("v"), rig["setup"], rig.get("dc") or {}
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= RIG_V:
        raise ValueError("rig: unknown version")
    if not 0 < len(values) <= MAX_VALUES or not all(
            isinstance(k, str) and isinstance(x, str) and 0 < len(k) <= MAX_KEY and len(x) <= MAX_TEXT for k, x in values.items()):
        raise ValueError("rig: not a setup")
    if rig.get("name") is not None and not isinstance(rig["name"], str) or not isinstance(dc, dict):
        raise ValueError("rig: not a setup")
    out = {"v": min(v, KNOWN_V), "setup": dict(values), "name": (rig.get("name") or "").strip()[:MAX_TEXT] or None,
           "modified": rig.get("modified") is True,
           "dc": {k: _num(dc[k], k, lo, hi) for k, (_, lo, hi, *_) in WHEEL.items() if dc.get(k) is not None}}
    for k, (lo, hi) in NUMBERS.items():
        out[k] = None if rig.get(k) is None else _num(rig[k], k, lo, hi)
    return out


def summary(rig):
    """What the laps' index keeps of it."""
    return {"setup_id": setup_id(rig["setup"]), "setup_name": rig["name"], "setup_modified": rig["modified"], "rig_v": rig["v"],
            **{k: rig.get(k) for k in ("dc", *NUMBERS)}}


# ---- what makes a setup ------------------------------------------------------------------------------
def kind(key, heights=False):
    """"set" (an option in the garage), "follows" (from the others), "wheel", or None: not worth showing.
    heights: this car's ride heights follow from its spring perches."""
    *path, leaf = key.split("/")
    if CALC.match(path[-1] if path else "") or MEASURED.match(leaf) or LOOKS.match(leaf) or leaf == "FuelLevel":
        return None
    if ON_WHEEL.match(leaf):
        return "wheel"
    if FOLLOWS.match(leaf) or (heights and leaf == "RideHeight"):
        return "follows"
    return "set"


def _perches(values):
    return any("PerchOffset" in k for k in values)


def setup_id(values):
    """The same for the same garage."""
    h = _perches(values)
    own = sorted((k, v) for k, v in values.items() if kind(k, h) == "set")
    return hashlib.sha1(repr(own).encode()).hexdigest()[:12]


WORDS = {"arb": "ARB", "rarb": "Rear ARB", "farb": "Front ARB", "rh": "ride height", "ls": "low speed", "hs": "high speed", "comp": "compression",
         "rbd": "rebound", "cyl": "cylinder", "toein": "toe-in", "tire": "tyre", "tires": "tyres", "abs": "ABS", "tc": "TC",
         "mgu": "MGU", "k": "K", "omi": "", "imo": ""}


def words(name):
    """iRacing's name in words: "LsCompDamping" -> "Low speed compression damping"."""
    if re.match(r"F\w?[Ww]t[Dd]ist$", name):
        return "Weight on the front"
    parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name.replace("ToeIn", "Toein")) or [name]
    text = " ".join(w for w in (WORDS.get(p.lower(), p.lower()) for p in parts) if w)
    return text[:1].upper() + text[1:]


# ---- the sheet: a garage laid out as iRacing's, the front beside the rear --------------------------------
TABS = {"": "Setup", "TiresAero": "Tyres and aero", "DriveBrake": "Drive and brakes"}        # where words() doesn't do
BOXES = {"FrontBrakes": "Front and brakes", "FrontBrakesLights": "Front, brakes and lights", "GearsDifferential": "Gears and differential",
         "InCarAdjustments": "In the car"}
FOLLOW = "Follows from the rest"
PLACE = re.compile(r"^(Left|Right)?(Front|Rear)(?![a-z])(\w*)$")          # a box of one corner or end: "LeftFront", "RearDampers"
OWN = re.compile(r"^(Front|Rear)(?![a-z])(\w+)$")                        # an option that says it itself: "RearMasterCyl"
VALUE = re.compile(r"^([-+]?\d+(?:\.\d+)?)(?:\s*([^\d\s:(-][^(\d]*?))?(?:\s*\([^)]*\))?$")      # "-4.0 deg", "49.0%", "3 (ABS)"


def _place(key):
    """(tab, box, end, side, name) of an option: ("Chassis", "LeftFront", "Front", "Left", "Camber"). end, side: None
    for what has none; of an end without a side, the name is the same for the front and the rear ("ArbSetting", also of
    the rear's "RarbSetting")."""
    *path, leaf = key.split("/")
    if len(path) == 1 and PLACE.match(path[0]):
        path = ["", *path]
    tab, box = path[0] if path else "", path[-1] if len(path) > 1 else ""
    at, own = PLACE.match(box), OWN.match(leaf)
    if at and at.group(1):
        return tab, box, at.group(2), at.group(1), leaf
    if own:
        return tab, box, own.group(1), None, own.group(2)
    return tab, box, at.group(2) if at else None, None, re.sub(r"^[FR]arb", "Arb", leaf)


def _row(what, **cells):
    """One line: {"what", "unit", "differs", and "front" and "rear", or "only": {"a", "b"}}. A value is text, [left, right] when
    those aren't the same, None when that setup doesn't have it. The unit is the line's when its numbers share one."""
    flat = [v for c in cells.values() for x in c.values() for v in (x if isinstance(x, list) else [x]) if v is not None]
    hits = {v: VALUE.match(v) for v in flat}
    units = {m.group(2) or "" for m in hits.values() if m}
    unit = units.pop() if len(units) == 1 else None

    def show(v):
        if isinstance(v, list):
            return [show(x) for x in v]
        m = v is not None and hits[v]
        return v if not m else m.group(1) if unit is not None else " ".join(x for x in m.groups() if x)
    return {"what": what, "unit": unit or None, "differs": any("b" in c and c["a"] != c["b"] for c in cells.values()),
            **{k: {w: show(v) for w, v in c.items()} for k, c in cells.items()}}


def sheet(a, b=None):
    """The garage of one setup, or of two, in iRacing's order: [{"name": its tab, "groups": [{"name", "follows", "rows": [_row]}]}].
    First what the front and the rear both have, or each wheel (no name); then the other options, by iRacing's box; last
    what you can't set (follows). Every option is on it once."""
    setups_ = {"a": a} if b is None else {"a": a, "b": b}
    h = any(_perches(s) for s in setups_.values())
    places = {k: _place(k) for k in dict.fromkeys(k for s in setups_.values() for k in s) if kind(k, h) in ("set", "follows")}
    ends = {}                                              # (tab, name) -> the ends that have it, as one value for both sides
    for tab, _, end, side, name in places.values():
        if end and not side:
            ends.setdefault((tab, name), set()).add(end)
    rows = {}                                              # a line -> {(end, side): key}; of an option on its own: {None: key}
    for k, (tab, box, end, side, name) in places.items():
        pair, alone = side or end and len(ends[tab, name]) == 2, (tab, box, None, k)
        line = (tab, None, PLACE.match(box).group(3) if side else "axle", name) if pair else alone
        if not pair or (end, side) in rows.get(line, ()):        # two options with one name for the same place: the second on its own
            rows[alone] = {None: k}
        else:
            rows.setdefault(line, {})[end, side] = k
    twice = [(tab, name) for tab, _, part, name in rows if part is not None]
    tabs = {}
    for (tab, box, part, name), keys in rows.items():
        value = lambda s, *at: s.get(keys.get(at))
        if part is None:
            k = keys[None]
            what, end = words(k.split("/")[-1]), places[k][2]
            row = _row(f"{end} {what}" if what.startswith("ARB") and end else what, only={w: s.get(k) for w, s in setups_.items()})
        else:
            def both(s, end):
                left, right = value(s, end, "Left"), value(s, end, "Right")
                return value(s, end, None) if (end, None) in keys else left if left == right else [left, right]
            what = words(name) + ("" if twice.count((tab, name)) == 1 else ", whole axle" if part == "axle" else f", {words(part).lower()}" if part else "")
            row = _row(what, **{end.lower(): {w: both(s, end) for w, s in setups_.items()} for end in ("Front", "Rear")})
        follows = kind(next(iter(keys.values())), h) == "follows"
        title = FOLLOW if follows else None if part is not None else BOXES.get(box) or words(box) or None
        tabs.setdefault(tab, {}).setdefault((follows, title), []).append(row)
    out = []
    for tab, groups_ in tabs.items():
        gs = [{"name": None if [r["what"] for r in rs] == [title] else title, "follows": f, "rows": rs}
              for (f, title), rs in sorted(groups_.items(), key=lambda g: (g[0][0], g[0][1] is not None))]
        out.append({"name": TABS.get(tab) or words(tab), "groups": gs})
    return out


# ---- the page ------------------------------------------------------------------------------------------
def _range(vals):
    vals = [v for v in vals if v is not None]
    return [min(vals), max(vals)] if vals else None


def _typical(ls, near):
    """The median of a driver's laps at pace: at most `near` times their best."""
    best = min(s["lap_time"] for s in ls)
    return round(statistics.median(s["lap_time"] for s in ls if s["lap_time"] <= best * near), 3)


def _when(s):
    """Puts laps in the order they were driven: `start` is when their file began, `t_start` the session's clock."""
    return s.get("start") or 0, s.get("t_start") or 0, s["id"]


def groups(laps, near=1.03):
    """The setups of these laps (the index's, of one track and car), the last one driven first: [{"id", "label", "names", "saved" (the names
    it was driven under as it's saved), "modified", "laps", "best", "last", "lap" (one with it),
    "drivers": [{"name", "laps", "best", "typical"}], "fuel", "track_temp", "air", "wheel"}], and how many
    laps have no setup."""
    by, unknown = {}, 0
    for s in laps:
        if s.get("setup_id"):
            by.setdefault(s["setup_id"], []).append(s)
        else:
            unknown += 1
    out, first, last = [], {}, {}
    for sid, ls in by.items():
        ls.sort(key=_when)
        first[sid], last[sid] = _when(ls[0]), _when(ls[-1])
        who, names, saved = {}, {}, set()
        for s in ls:
            who.setdefault(s["driver"].lower(), []).append(s)
            if s.get("setup_name"):
                names[s["setup_name"]] = names.get(s["setup_name"], 0) + 1
                if not s.get("setup_modified"):
                    saved.add(s["setup_name"])
        out.append({"id": sid, "names": sorted(names, key=lambda n: (-names[n], n)), "saved": sorted(saved), "modified": bool(ls[-1].get("setup_modified")),
                    "laps": len(ls), "best": min(s["lap_time"] for s in ls), "first": ls[0].get("start") or 0, "last": ls[-1].get("start") or 0,
                    "lap": ls[-1]["id"], "fuel": _range(s.get("fuel") for s in ls), "track_temp": _range(s.get("track_temp") for s in ls),
                    "air": _range(s.get("air") for s in ls),
                    "wheel": {k: _range((s.get("dc") or {}).get(k) for s in ls) for k in WHEEL},
                    "drivers": sorted(({"name": x[0]["driver"], "laps": len(x), "best": min(s["lap_time"] for s in x), "typical": _typical(x, near)}
                                       for x in who.values()), key=lambda d: d["best"])})
    # one name for several setups (it was changed): numbered as they were first driven
    seen = {}
    for g in sorted(out, key=lambda g: first[g["id"]]):
        n = g["names"][0] if g["names"] else "Setup without a name"
        seen[n] = seen.get(n, 0) + 1
        g["label"] = n + (f" ({seen[n]})" if seen[n] > 1 else "")
    return sorted(out, key=lambda g: last[g["id"]], reverse=True), unknown


def wheel(ga, a, gb=None, b=None):
    """The sheet's last part: what the driver had on the wheel in the laps of these setups (groups' entries, with their
    garages a and b); what the telemetry doesn't say, as it left the garage ("garage": True)."""
    groups_, garages = {"a": ga, **({"b": gb} if gb else {})}, {"a": a, **({"b": b} if gb else {})}
    keys = [k for k in dict.fromkeys(k for g in garages.values() for k in g) if kind(k) == "wheel"]
    rows = []
    for k, (what, _, _, option, unit, digits) in WHEEL.items():
        vals = {w: _span(g["wheel"][k], digits) for w, g in groups_.items()}
        if any(vals.values()):
            rows.append({"what": what, "unit": unit, "differs": len(set(vals.values())) > 1, "only": vals})
            keys = [x for x in keys if not re.fullmatch(option, x.split("/")[-1])]
    names = {k: next((w[0] for w in WHEEL.values() if re.fullmatch(w[3], k.split("/")[-1])), None) or words(k.split("/")[-1]) for k in keys}
    rows += [{**_row(names[k], only={w: g.get(k) for w, g in garages.items()}), "garage": True} for k in keys]
    return {"name": "On the wheel, as driven", "groups": [{"name": None, "follows": False, "rows": rows}]} if rows else None


def _span(r, digits):
    """[49, 49.5] -> "49.0–49.5", [3, 3] -> "3"."""
    if r is None:
        return None
    texts = [f"{x:.{digits}f}" for x in r]
    if digits > 1 and all(t.endswith("0") for t in texts):
        texts = [t[:-1] for t in texts]
    return "–".join(dict.fromkeys(texts))


# ---- setup files (.sto), shared in the team ------------------------------------------------------------
MAX_FILE = 500_000             # bytes; a GT3's is 18 KB, most of it iRacing's own notes on it
FILE_ID = re.compile(r"^[0-9a-f]{16}$")


def check_file(data):
    """ValueError unless this is an iRacing setup file. The values in it are encrypted, so its start has to tell:
    a version (3 in 2026), and then how long the rest is."""
    version, size = struct.unpack_from("<2I", data) if len(data) >= 16 else (0, 0)
    if not 1 <= version <= 99:
        raise ValueError("This isn't an iRacing setup file (.sto).")
    if version == 3 and 16 + size > len(data):
        raise ValueError("This setup file is cut short: copy it again from the PC it was made on.")


def _line(text, most):
    """What someone typed as one line, without control or invisible characters."""
    text = "".join(" " if unicodedata.category(c)[0] == "C" else c for c in str(text or ""))
    return " ".join(text.split())[:most].strip()


def file_name(name):
    """A file's name without its folder and .sto, and without what Windows doesn't take in one."""
    name = re.sub(r'[<>:"|?*]', "", re.split(r"[\\/]", _line(name, 300))[-1])
    return re.sub(r"(\.sto)+$", "", name.strip(), flags=re.I).strip(" .")[:100].strip(" .") or "setup"


def download_header(name):
    """Content-Disposition for a setup file, its name in plain letters and as it is."""
    plain = re.sub(r"[^A-Za-z0-9 ._()+-]+", "_", name)
    return f"attachment; filename=\"{plain}.sto\"; filename*=UTF-8''{quote(name + '.sto', safe='')}"


class SetupFiles:
    """The setup files the team shares, <data>/setups/<id>.json.gz: each with the file as it came and what was said
    about it. The same file again is the one that's here, unless it's for another track (or car)."""

    MAX_FILES, MAX_BYTES = 1000, 100_000_000

    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, "setups")
        self.lock = threading.Lock()
        self._known = None             # id -> what's listed; read when it's first asked for

    def _path(self, fid):
        return os.path.join(self.dir, fid + ".json.gz")

    def _read(self, fid):
        try:
            with gzip.open(self._path(fid), "rt", encoding="utf-8") as f:
                return {**json.load(f), "id": fid}
        except (OSError, EOFError, ValueError, TypeError, zlib.error):
            return None

    def _all(self):
        if self._known is None:
            try:
                ids = [n[:-8] for n in os.listdir(self.dir) if n.endswith(".json.gz") and FILE_ID.match(n[:-8])]
            except OSError:
                ids = []
            self._known = {fid: {k: v for k, v in e.items() if k != "data"} for fid in ids if (e := self._read(fid))}
        return self._known

    def add(self, data, name, car, track=None, note=None, by=None, uid=None, now=None):
        """(what's listed of it, True if new). car, track: their keys (Catalog), no track: for any. by, uid: who shares it.
        ValueError: no setup file, or no car; OverflowError: no room."""
        if not str(name or "").lower().endswith(".sto"):
            raise ValueError("This isn't an iRacing setup file (.sto).")
        check_file(data)
        car, track = _line(car, 80), _line(track, 80) or None
        if not car:
            raise ValueError("Pick the car this setup is for.")
        fid = hashlib.sha256(b"\0".join((data, car.encode(), (track or "").encode()))).hexdigest()[:16]
        e = {"name": file_name(name), "car": car, "track": track, "note": _line(note, 300) or None, "by": by, "uid": uid,
             "at": time.time() if now is None else now, "size": len(data)}
        with self.lock:
            have = self._all()
            if fid in have:
                return dict(have[fid]), False
            if len(have) >= self.MAX_FILES or sum(x["size"] for x in have.values()) + len(data) > self.MAX_BYTES:
                raise OverflowError("There's no room for another setup file: delete some old ones first.")
            os.makedirs(self.dir, exist_ok=True)
            tmp = self._path(fid) + ".tmp"
            with open(tmp, "wb") as f:
                f.write(gzip.compress(json.dumps({**e, "data": base64.b64encode(data).decode()}).encode("utf-8"), 6))
            os.replace(tmp, self._path(fid))
            have[fid] = {**e, "id": fid}
            return dict(have[fid]), True

    def list(self):
        """What's listed of every file, the newest first."""
        with self.lock:
            return sorted((dict(e) for e in self._all().values()), key=lambda e: (-e["at"], e["id"]))

    def get(self, fid):
        """One file, its bytes in "data", or None."""
        if not isinstance(fid, str) or not FILE_ID.match(fid):
            return None
        with self.lock:
            e = self._read(fid)
        return {**e, "data": base64.b64decode(e["data"])} if e else None

    def delete(self, fid):
        with self.lock:
            if self._all().pop(fid, None) is None:
                return False
            try:
                os.remove(self._path(fid))
            except FileNotFoundError:
                pass
            return True


# iRacing writes the name of the file a setup was loaded from into the telemetry: that's how a file and the laps on it find
# each other, in the file's car and, when it's for one track, there
def _called(name, car):
    return ((name or "").strip().casefold()[:MAX_TEXT].strip(), (car or "").strip().casefold())


def _there(f, track):
    return f["track"] is None or f["track"].casefold() == (track or "").strip().casefold()


def driven(files, laps):
    """Per file (its id) what was driven on it last: {"track", "car", "setup" (its id in groups), "laps", "best", "drivers"}. laps: the
    index's; on a setup that was changed since it was saved they aren't on the file."""
    by, out = {}, {}
    for s in laps:
        if s.get("setup_id") and s.get("setup_name") and not s.get("setup_modified"):
            by.setdefault(_called(s["setup_name"], s.get("car_path")), []).append(s)
    for f in files:
        ls = [s for s in by.get(_called(f["name"], f["car"]), ()) if _there(f, s.get("track_path"))]
        if ls:
            last = max(ls, key=_when)
            ls = sorted((s for s in ls if (s["setup_id"], s.get("track_path")) == (last["setup_id"], last.get("track_path"))), key=lambda s: s["lap_time"])
            out[f["id"]] = {"track": last.get("track_path"), "car": last.get("car_path"), "setup": last["setup_id"], "laps": len(ls),
                            "best": ls[0]["lap_time"], "drivers": list(dict.fromkeys(s["driver"] for s in ls))}
    return out


def file_of(g, files, track, car):
    """The newest of the shared files that hold this setup (one of groups'), or None. Changed in the garage it still has the name of the
    file it came from, so only the names it was saved under count."""
    names = {_called(n, car) for n in g["saved"]}
    return next((f["id"] for f in files if _called(f["name"], f["car"]) in names and _there(f, track)), None)
