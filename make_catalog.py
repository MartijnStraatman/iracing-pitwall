"""Build iracing_catalog.json: every iRacing car and track layout by the names iRacing uses.

The source is iRacing's own support pages, "Filepath for active iRacing cars/tracks": one table
each, name | file path. A track's layouts are listed as "<venue> - <layout>", the way the sim
reports a session's track (TrackDisplayName - TrackConfigName). The path is what the sim reports
as CarPath / TrackName, with spaces for backslashes (\\spa\\2024\\up -> "spa 2024 up"): unlike the
name it is spelled the same everywhere (the page writes "Huracán", the sim "Huracan").

The hub serves the catalog to the Fuel data tab's picklists. Run again when iRacing adds cars
or tracks, then commit the new json:

    uv run make_catalog.py                       # fetch both pages
    uv run make_catalog.py --from cars.html tracks.html
"""
from __future__ import annotations

import argparse
import datetime as dt
import html.parser
import json
import os
import re
import urllib.request

CARS_URL = "https://support.iracing.com/support/solutions/articles/31000172625-filepath-for-active-iracing-cars"
TRACKS_URL = "https://support.iracing.com/support/solutions/articles/31000176962-filepath-for-active-iracing-tracks"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "iracing_catalog.json")


class Rows(html.parser.HTMLParser):
    """The rows of every table: [(cell texts, first cell bold)]."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.row, self.cell, self.bold = [], None, None, False

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row, self.bold = [], False
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
            if not self.row:
                self.bold = "bold" in (dict(attrs).get("style") or "")
        elif tag in ("b", "strong") and self.row == [] and self.cell is not None:
            self.bold = True

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if any(self.row):
                self.rows.append((self.row, self.bold))
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


def modified(page):
    m = re.search(r"Modified on:\s*([^<]+?)\s*<", page)
    return m.group(1).strip() if m else None


def sim_path(p):
    """'\\spa\\2024\\up' -> 'spa 2024 up' (how the sim reports it)."""
    return " ".join(x for x in p.strip().split("\\") if x).lower()


def legacy(name):
    return name.startswith("[Legacy]")


# The picklist groups cars by what they race in; first match wins. The page has no categories,
# so they come from the names (a car no rule knows goes under "Other road").
GROUPS = [
    ("Legacy", r"^\[Legacy\]"),
    ("GTP / Hypercar", r"\bGTP$|Hybrid V8|\b499P\b|ARX-06"),
    ("LMP2", r"\bP217\b"),
    ("LMP3", r"\bJS P320\b"),
    ("GT3", r"\bGT3\b(?!.*\bCup\b)"),
    ("GTE", r"\bGTE\b|\bRSR\b"),
    ("GT4", r"\bGT4\b"),
    ("TCR", r"\bTCR\b"),
    ("Dirt and off-road", r"\bDirt\b|Off Road|Cross Car|\bWRC\b|WRX|Beetle"),
    ("Oval", r"NASCAR|ARCA|Late Model|Modified|Legends|Silver Crown|Sprint Car|Street Stock|Mini Stock"),
    ("Cup and one-make", r"\bCup\b|Challenge|\bGR86\b|Clio|Solstice|Spec Racer|Kia Optima|Mission R|BMW M2 CSR"),
    ("Formula", r"Dallara|Formula|\bF[34]\b|FF1600|Indy Pro|USF|Lotus|MP4-30|Williams|\bW1[23]\b|Skip Barber"),
]
ORDER = [g for g, _ in GROUPS[1:]] + ["Other road", "Legacy"]


def group(name):
    return next((g for g, rx in GROUPS if re.search(rx, name)), "Other road")


def parse_cars(page):
    rows = Rows()
    rows.feed(page)
    cars, seen = [], set()
    for cells, _ in rows.rows:
        if len(cells) < 2 or not cells[1].startswith("\\") or cells[0].upper() in ("NAME", "OFFICIAL CAR NAME"):
            continue
        name, path = cells[0], sim_path(cells[1])
        if (name, path) in seen:
            continue                                   # listed twice on the page
        seen.add((name, path))
        cars.append({"name": name, "path": path, "group": group(name), "legacy": legacy(name)})
    return cars


def parse_tracks(page):
    """A layout is '<venue> - <layout>' (as the sim splits it into TrackDisplayName and
    TrackConfigName). The bold rows are the venues' headings: kept only for a venue that has no
    layout rows (a track with one layout)."""
    rows = Rows()
    rows.feed(page)
    tracks, seen, heading = [], set(), None

    def add(name, path):
        if (name, path) in seen:
            return
        seen.add((name, path))
        venue, _, layout = name.partition(" - ")
        tracks.append({"name": name, "venue": venue, "layout": layout, "path": path, "legacy": legacy(name)})

    lone = []                                          # headings without layout rows
    for cells, bold in rows.rows:
        if len(cells) < 2 or not cells[1].strip().strip("\\") or cells[0].upper() == "NAME":
            continue
        if " " in cells[1].strip():
            continue                                   # not a path: a heading or a note
        if bold:
            if heading and heading[2] == 0:
                lone.append(heading[:2])
            heading = [cells[0], sim_path(cells[1]), 0]
            continue
        if heading:
            heading[2] += 1
        add(cells[0], sim_path(cells[1]))
    if heading and heading[2] == 0:
        lone.append(heading[:2])
    for name, path in lone:                           # a one-layout track, unless it's a parent folder
        if not any(t["path"].startswith(path + " ") for t in tracks):
            add(name, path)
    return tracks


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (teamdash catalog)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="files", nargs=2, metavar=("CARS_HTML", "TRACKS_HTML"),
                    help="saved copies of the two pages instead of fetching them")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()
    if args.files:
        pages = [open(f, encoding="utf-8", errors="replace").read() for f in args.files]
    else:
        pages = [fetch(CARS_URL), fetch(TRACKS_URL)]
    cars, tracks = parse_cars(pages[0]), parse_tracks(pages[1])
    if len(cars) < 100 or len(tracks) < 200:
        raise SystemExit(f"only {len(cars)} cars and {len(tracks)} tracks found: did the pages change?")
    cars.sort(key=lambda c: (ORDER.index(c["group"]), c["name"].lower()))
    doc = {"groups": ORDER,
           "source": {"cars": CARS_URL, "cars_modified": modified(pages[0]),
                      "tracks": TRACKS_URL, "tracks_modified": modified(pages[1]),
                      "built": dt.date.today().isoformat()},
           "cars": cars, "tracks": tracks}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1, ensure_ascii=False)
        f.write("\n")
    print(f"{args.out}: {len(cars)} cars, {len(tracks)} track layouts "
          f"(pages modified {doc['source']['cars_modified']} / {doc['source']['tracks_modified']})")


if __name__ == "__main__":
    main()
