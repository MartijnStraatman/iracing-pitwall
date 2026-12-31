"""iRacing's season schedule for the Stint plan page: every race of one series (the GT Endurance Series),
read from the PDF iRacing publishes for the running season and renews each Tuesday. Hub side, stdlib.

iRacing's data API has the schedule too, but needs an OAuth client, and iRacing isn't giving those out
(2026-12-31). The PDF is public: the hub fetches it once a day. Everything that knows the PDF is in read():
another source only has to give the same document.

  read(pdf)      {series, season, when, weeks: [{week, date, track, minutes, starts: [epoch s]}]}
  SeasonStore    <data>/season.json: the last schedule read; start() keeps it up to date"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import zlib

URL = "https://members-assets.iracing.com/public/schedulepdf/SeasonSchedule.pdf"
SERIES = "GT Endurance Series"        # its name starts with this; the sponsor after it changes
MAX_FILE = 4_000_000                  # 0.5 MB in 2027 Season 1
MAX_TEXT = 40_000_000                 # all its pages unpacked (1.3 MB)
EVERY_S = 86400.0                     # fetch a new one after this long
RETRY_S = 900.0                       # look whether it's time, and try again after a failure
GREEN_S = 20 * 60.0                   # from a start on the schedule (the session opens: practice, qualifying) to the
GREEN_MAX_S = 3600.0                  # ... green flag, until the hub has seen one of our races (Hub.green_after)
PATHS = {                             # tracks the schedule names otherwise than iRacing's list (iracing_catalog.json)
    "Road America - Full Course": "roadamerica full",
    "Circuit des 24 Heures du Mans - 24 Heures du Mans": "lemans full",
}
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

OBJ = re.compile(rb"\b(\d{1,9}) 0 obj\b")
CONTENTS = re.compile(rb"/Contents (\d{1,9}) 0 R")
# in a page: where the next text goes, its size, a text
TEXT = re.compile(rb"1 0 0 1 ([\d.]{1,12}) [\d.]{1,12} Tm|/F\d+ ([\d.]{1,8}) Tf|\(((?:\\.|[^\\()])*)\)\s*Tj", re.S)
ESCAPE = re.compile(rb"\\([0-7]{1,3}|.)", re.S)
WEEK = re.compile(r"Week (\d+) \((\d{4}-\d\d-\d\d)\)")


def _pages(data):
    """Each page's drawing commands, in the file's order: the reading order, as iText writes a page once it's full."""
    objs, left = {}, MAX_TEXT
    for part in data.split(b"endobj"):
        m = OBJ.search(part)
        if m:
            objs[m[1]] = part[m.end():]
    for o in list(objs.values()):
        m = CONTENTS.search(o) if re.match(rb"\s*<<\s*/Type\s*/Page\b", o) else None
        head, found, body = objs.get(m[1], b"").partition(b"stream") if m else (b"", b"", b"")
        if not found:
            continue
        if b"/FlateDecode" in head:
            try:
                body = zlib.decompressobj().decompress(body.lstrip(b"\r\n"), left)
            except zlib.error:
                raise ValueError("the PDF is damaged") from None
        left -= len(body)
        if left <= 0:
            raise ValueError("the PDF is too big")
        yield body


def _texts(data):
    """(x, font size, text) of every text with a place of its own: the series' headings and tables, not
    the table of contents."""
    def char(m):
        c = m[1]
        return bytes([int(c, 8) & 255]) if c[:1].isdigit() else c
    for page in _pages(data):
        x = size = None
        for m in TEXT.finditer(page):
            if m[1]:
                x = float(m[1])
            elif m[2]:
                size = float(m[2])
            elif x is not None and size:
                yield x, size, ESCAPE.sub(char, m[3]).decode("cp1252", "replace").strip()


def starts(when, date):
    """'Races Saturdays 9 and 19 GMT and Sundays 17 GMT' in the race week from `date` on -> epoch seconds."""
    out, day = set(), None
    for name, h, m in re.findall(r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*|\b(\d{1,2})(?::(\d\d))?\b", when.lower()):
        if name:
            day = DAYS.index(name)
        elif day is not None and int(h) < 24 and int(m or 0) < 60:
            d = date + dt.timedelta(days=(day - date.weekday()) % 7)
            out.add(dt.datetime(d.year, d.month, d.day, int(h), int(m or 0), tzinfo=dt.timezone.utc).timestamp())
    return sorted(out)


def read(data, series=SERIES):
    """The series' season from the PDF's bytes. ValueError says what's wrong: rather no schedule than a wrong one."""
    if not data.startswith(b"%PDF"):
        raise ValueError("this isn't iRacing's schedule: not a PDF")
    head, cells = [], []
    for x, size, text in _texts(data):           # headings are 14 and 12 pt, the table 9, a page's number 12
        if size >= 12 and (text.isdigit() or not text):
            continue
        if not head:
            if size >= 14 and text.startswith(series):
                head.append((size, text))
        elif size >= 12:
            if cells:
                break                            # the next series
            head.append((size, text))
        else:
            cells.append((x, text))
    if not head:
        raise ValueError(f"the {series} isn't in iRacing's schedule")
    title = re.match(r"(.*?)[\s-]*\b(20\d\d Season \d)", head[0][1])
    big = [t for size, t in head if size >= 14]
    when = " ".join(big[next((i for i, t in enumerate(big) if re.match(r"Races?\b", t)), len(big)):])
    cols = sorted({x for x, _ in cells})         # week, track, settings, length
    if len(cols) != 4 or not re.search(r"\b(GMT|UTC)\b", when):
        raise ValueError("iRacing's schedule looks different: it can't be read")
    weeks = []
    for x, text in cells:
        m = WEEK.match(text) if x == cols[0] else None
        if m:
            weeks.append({"week": int(m[1]), "date": dt.date.fromisoformat(m[2]), "track": [], "length": []})
        elif weeks and x in (cols[1], cols[3]):
            weeks[-1]["track" if x == cols[1] else "length"].append(text)
    out = []
    for i, w in enumerate(weeks):
        track = re.split(r"\s*\(\d{4}-\d\d-\d\d", " ".join(w["track"]))[0].strip()      # then the date in the sim
        mins, at = re.match(r"(\d+) mins?\b", " ".join(w["length"])), starts(when, w["date"])
        if w["week"] != i + 1 or not track or not mins or not at:
            raise ValueError(f"iRacing's schedule can't be read (week {i + 1})")
        out.append({"week": w["week"], "date": w["date"].isoformat(), "track": track, "minutes": int(mins[1]), "starts": at})
    if not out:
        raise ValueError("iRacing's schedule has no weeks for this series")
    return {"series": title[1] if title else head[0][1], "season": title[2] if title else "", "when": when, "weeks": out}


class SeasonStore:
    """One for the whole hub: every team plans from the same schedule."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "season.json")
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.doc, self.read_at = None, 0.0
        self.error = None                # why the last fetch failed
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            self.doc, self.read_at = d["doc"], d["read_at"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"season.json can't be read ({e}): the schedule is fetched again", flush=True)

    def put(self, data, now=None):
        """The PDF's bytes. ValueError: it can't be read, the schedule stays as it was."""
        doc, now = read(data), time.time() if now is None else now
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"doc": doc, "read_at": now}, f, indent=1, ensure_ascii=False)
            os.replace(tmp, self.path)
            self.doc, self.read_at = doc, now
        return doc

    def due(self, now):
        return self.doc is None or now - self.read_at > EVERY_S

    def fetch(self, now=None):
        """Get it from iRacing. After a failure the schedule stays as it was and `error` says why."""
        try:
            with urllib.request.urlopen(URL, timeout=30) as r:
                data = r.read(MAX_FILE + 1)
            if len(data) > MAX_FILE:
                raise ValueError("iRacing's schedule is too big")
            doc, error = self.put(data, now), None
        except urllib.error.HTTPError as e:
            error = f"iRacing answered {e.code}"
        except ValueError as e:
            error = str(e)
        except Exception as e:           # no way out, no answer, a full disk: never the end of the thread
            error = f"it can't be fetched: {getattr(e, 'reason', None) or e or type(e).__name__}"
        if error != self.error or not error:
            print(f"season schedule: {error or '{series}, {season}: {n} weeks'.format(**doc, n=len(doc['weeks']))}", flush=True)
        self.error = error
        return error is None

    def start(self):
        threading.Thread(target=self._loop, name="season", daemon=True).start()
        return self

    def stop(self):
        self.stop_ev.set()

    def _loop(self):
        while True:
            if self.due(time.time()):
                self.fetch()
            if self.stop_ev.wait(RETRY_S):
                return
