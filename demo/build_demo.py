"""Builds the demo: the dashboard with a recorded, made-up race, as plain files for any web host (GitHub Pages).

    uv run demo/build_demo.py site                 # about a minute
    uv run python -m http.server -d site 8000      # http://localhost:8000/

race.py drives the race through the real agents into a real hub and keeps the hub's answers around our second pit stop.
The page is this commit's dashboard.html; player.js, put into its head, answers its questions from those files, and
card.html says what one is looking at. So the demo is never behind the app, and the app knows nothing of the demo.
"""
from __future__ import annotations

import datetime as dt
import glob
import hashlib
import json
import os
import shutil
import sys
import tempfile
from urllib.parse import parse_qsl, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REPO = os.environ.get("GITHUB_REPOSITORY") or "MartijnStraatman/iracing-pitwall"
BIG = 60_000                                       # an answer longer than this gets a file of its own, fetched when asked for
TITLE = "teamdash: a live pit wall for iRacing endurance teams"
ABOUT = ("Try it in your browser: a recorded, made-up race at the moment the car has to stop. Fuel, when to box, who drives next, "
         "where you come out, the rivals' stops, and a coach that compares your laps. Free and open source.")
# the page may only reach the demo's own files: it can't send anything anywhere
ONLY_US = ("default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self'; "
           "connect-src 'self'; base-uri 'none'; form-action 'none'")


def question(url):
    """A question to the hub the way player.js looks it up: its choices in order, without the team."""
    p = urlsplit(url)
    return p.path + "?" + "&".join(sorted(f"{k}={v}" for k, v in parse_qsl(p.query, keep_blank_values=True) if k != "team"))


def own_files_only(v):
    """Without the addresses of iRacing's map and logos: the demo shows our own outline and loads nothing from elsewhere."""
    if isinstance(v, dict):
        return {k: None if k in ("art", "logo") else own_files_only(x) for k, x in v.items()}
    return [own_files_only(x) for x in v] if isinstance(v, list) else v


def diff(a, b):
    """What makes b of a: {"s": value}, {"d": {key: diff}, "x": [keys gone]} or {"l": {index: diff}}."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = {"d": {k: diff(a[k], v) if k in a else {"s": v} for k, v in b.items() if k not in a or not same(a[k], v)}}
        gone = [k for k in a if k not in b]
        return {**out, "x": gone} if gone else out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return {"l": {str(i): diff(x, y) for i, (x, y) in enumerate(zip(a, b)) if not same(x, y)}}
    return {"s": b}


def changed(a, d):
    """a with a diff put into it, as player.js does."""
    if "s" in d:
        return d["s"]
    if "l" in d:
        return [changed(v, d["l"][str(i)]) if str(i) in d["l"] else v for i, v in enumerate(a)]
    return {**{k: v for k, v in a.items() if k not in d.get("x", ())}, **{k: changed(a.get(k), x) for k, x in d["d"].items()}}


def same(a, b):
    """Equal as JSON: to Python True is 1 and 1 is 1.0."""
    return a == b and dump(a) == dump(b)


def dump(v):
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False)


def sort(v):
    return json.dumps(v, sort_keys=True)


def rows(rec):
    """(the lines of race.json, {file name: answer}): what the page asks over and over as its first answer and then what changed."""
    out, files = [{"k": "about", "at": rec["at"], "key": rec["key"]}], {}
    for url, v in rec["once"].items():
        text = dump(own_files_only(v))
        if len(text) > BIG:
            name = f"answer-{hashlib.sha256(text.encode()).hexdigest()[:12]}.json"
            files[name] = text
            out.append({"k": "file", "u": question(url), "f": name})
        else:
            out.append({"k": "once", "u": question(url), "v": json.loads(text)})
    for url, answers in rec["live"].items():
        answers = [(t, own_files_only(v)) for t, v in answers]
        out.append({"k": "live", "u": question(url), "t": answers[0][0], "v": answers[0][1]})
        for (_, a), (t, b) in zip(answers, answers[1:]):
            d = diff(a, b)
            if sort(changed(a, d)) != sort(b):
                raise SystemExit(f"{url} at {t} s can't be played back")
            out.append({"k": "step", "u": question(url), "t": t, "d": d})
    return out, files


def moments(rec):
    """Where the card's buttons go, in seconds of the recording: just before the call, the pit lane and the way out."""
    cars = [(t, v["cars"][0]) for t, v in rec["live"]["/api/state"]]
    box = next(t for t, c in cars if c["plan"].get("status") == "box")
    pit = next(t for t, c in cars if c["in_pits"])
    out = max(t for t, c in cars if c["in_pits"]) + 1                   # the last: at the swap the car is gone for a moment
    return {"START": box - 16, "BOX": box - 3, "PIT": pit - 3, "OUT": out - 3}


def page(at, version):
    """dashboard.html with the player in its head, the card at its end, and its files beside it instead of at the hub's root."""
    with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
        s = f.read()
    owner, repo = REPO.split("/")
    url = f"https://{owner.lower()}.github.io/{repo}/"
    part = {}
    for name in ("player.js", "card.html"):
        with open(os.path.join(HERE, name), encoding="utf-8") as f:
            part[name] = f.read()
        for k, v in {**at, "VERSION": version, "REPO": f"https://github.com/{REPO}"}.items():
            part[name] = part[name].replace(f"%{k}%", str(v))
    meta = "".join(f'<meta {kind}="{k}" content="{v}">\n' for kind, k, v in (
        ("name", "description", ABOUT), ("property", "og:type", "website"), ("property", "og:title", TITLE), ("property", "og:description", ABOUT),
        ("property", "og:url", url), ("property", "og:image", url + "preview.png"), ("property", "og:image:width", 1200),
        ("property", "og:image:height", 630), ("name", "twitter:card", "summary_large_image")))
    for old, new in (("<head>", f'<head>\n<meta http-equiv="Content-Security-Policy" content="{ONLY_US}">\n<script>\n{part["player.js"]}</script>'),
                     ('<link rel="manifest" href="/manifest.webmanifest">', '<link rel="icon" href="icon-192.png">'),
                     ('<link rel="apple-touch-icon" href="/icon-192.png">', '<link rel="apple-touch-icon" href="icon-192.png">'),
                     ("<title>Team dashboard</title>", f"<title>{TITLE}</title>\n{meta}"), ("url(/inter.woff2)", "url(inter.woff2)")):
        if s.count(old) != 1:
            raise SystemExit(f"dashboard.html changed: {old!r} is in it {s.count(old)} times, the demo needs it once")
        s = s.replace(old, new)
    return s + part["card.html"]


def write(rec, folder):
    lines, files = rows(rec)
    race = "[\n" + ",\n".join(map(dump, lines)) + "\n]\n"
    files["race.json"] = race
    files["index.html"] = page(moments(rec), hashlib.sha256(race.encode()).hexdigest()[:12])
    os.makedirs(folder, exist_ok=True)
    for old in glob.glob(os.path.join(folder, "answer-*.json")):       # of an earlier build
        os.remove(old)
    for name, text in files.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    for path in ("static/inter.woff2", "static/icon-192.png", "demo/preview.png"):
        shutil.copy(os.path.join(ROOT, path), folder)
    return files


def last_saturday(now):
    """Session time 0 of the race: the newest Saturday 14:05 UTC that's at least four hours ago."""
    d = now - dt.timedelta(hours=4)
    day = d.date() - dt.timedelta(days=(d.weekday() - 5) % 7)
    t = dt.datetime.combine(day, dt.time(14, 5), dt.timezone.utc)
    return (t if t <= d else t - dt.timedelta(days=7)).timestamp()


def main():
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        raise SystemExit(__doc__)
    folder = os.path.abspath(sys.argv[1])
    began = last_saturday(dt.datetime.now(dt.timezone.utc))
    import race                                                     # sets the clock: not before this moment
    with tempfile.TemporaryDirectory() as tmp:
        rec = race.record(tmp, began)
    files = write(rec, folder)
    print(f"{folder}: {len(files)} files, {sum(len(x.encode()) for x in files.values()) / 1e6:.1f} MB; the buttons go to {moments(rec)}")


if __name__ == "__main__":
    main()
