"""Notifications: what happens in a team's sessions, sent to the teammates who asked for it, by
email and web push.

The hub looks at every loaded team every few seconds (`Notifier`). A `Detector` per team turns
what the hub knows about each team car into events, each once: a session starts, someone gets in
the car, a pit stop is done, box this lap, the driving PC's agent went quiet, a drive report when
a driver gets out, a session report when it ends. Every event has a key that is the same however
often it is seen (`stop:3`, `driving:2:Anna`); the keys sent are kept in `<team>/notified.json`,
so a restarted hub sends nothing twice, and a session that had ended before the hub looked
(older data, a restart after the flag) sends nothing at all. A penalty served without a swap is
sent as "Penalty, lap N" and doesn't start a stint (`TeamCar.stint_stops`). The events go to
`<team>/events.jsonl` (the account page shows the latest) and to every member of the team who
subscribed to that kind (accounts.py: subscriptions, email address, push subscriptions).

Email: SMTP with STARTTLS (a Gmail account with an app password), from the environment:
TEAMDASH_SMTP_HOST, TEAMDASH_SMTP_PORT (587), TEAMDASH_SMTP_USER, TEAMDASH_SMTP_PASSWORD,
TEAMDASH_MAIL_FROM (default: "teamdash <user>"). Web push: the hub's own VAPID key
(`<data>/vapid.pem`, made once) signs a token for the browser's push service (RFC 8292) and the
message is encrypted for the browser (RFC 8291, aes128gcm); that needs `cryptography`, the hub's
one dependency (its image, `uv run --group hub`). Without it there is no web push, the rest works.
Only the push services of Chrome, Firefox, Safari and Edge are accepted (PUSH_HOSTS): the hub's
network policy lets it reach those and the mail server, nothing else.
"""
from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import json
import os
import queue
import smtplib
import ssl
import statistics
import struct
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from urllib.parse import urlparse

from planner import same_name
from teamcore import GONE_REJOIN_S, TeamCar

EVENTS = {   # kind: (label, what it is)
    "session": ("A session starts", "The team car goes on track: practice, qualifying or the race."),
    "driving": ("Someone gets in the car", "At the start and at every driver swap (not when it's you)."),
    "next_driver": ("You drive next", "About 15 minutes before your stint, when the team follows a stint plan in the race. Only to you."),
    "stop": ("Pit stop done", "Its lap, time in the pit lane, fuel added and who got in."),
    "box": ("Box this lap", "The car has to pit at the end of this lap (race)."),
    "silent": ("The driving PC goes quiet", "Its agent stopped sending: the fuel plan is an estimate."),
    "incident": ("An incident", "Every new incident for the team car in a race, with the count (not when it's you)."),
    "incident_limit": ("Close to the incident limit", "A penalty or the race's limit is one contact away, or reached."),
    "drive_report": ("Drive report", "When a driver gets out: laps, best and average lap, fuel, incidents."),
    "session_report": ("Session report", "When the session ends: result, drivers, stints and stops."),
}
CHANNELS = ("email", "push")
NOT_ABOUT_YOU = ("driving", "box", "silent", "incident", "incident_limit")   # not sent to the driver they're about (iRacing name)
ONLY_TO_YOU = ("next_driver",)                         # ... and only to them (iRacing name, else the account's)
NEXT_S = 15 * 60           # the next driver hears it this long before their stint
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com")
PUSH_DOMAINS = (".notify.windows.com",)
CONTACT = "https://github.com/MartijnStraatman/iracing-pitwall"   # VAPID `sub`: who runs this sender
WATCH_S = 6 * 3600         # sessions with data newer than this are watched
RECENT_S = 15 * 60         # a stop or a drive that ended longer ago than this (session time) is old news
SETTLE_S = 8.0             # a stop is reported this long after the car left the pit lane: the reports merge
# a stop that ended with the car out of the world (a swap's blink, the garage) waits GONE_REJOIN_S
# (teamcore): at a swap the car is back in its stall on the incoming driver's PC a moment later
SILENT_S = 20.0            # the driving PC sent nothing for this long while others still send
SCAN_S = 2.0
FEED = 30                  # events kept per team for the account page


@dataclass
class Event:
    kind: str
    key: str               # the same each time it is seen
    car: str               # the TeamCar's key
    title: str
    body: str              # the email's text
    short: str             # the push notification's text
    about: str | None = None    # the driver it is about
    tab: str = "team"           # the dashboard tab a click opens
    t: float = 0.0
    sent: dict = field(default_factory=dict)


# ---- the events ------------------------------------------------------------------------------
def lap_time(s):
    if not s:
        return "–"
    m, sec = divmod(float(s), 60)
    return f"{int(m)}:{sec:06.3f}"


def duration(s):
    s = int(round(s or 0))
    h, rest = divmod(s, 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def _num(x, fmt="{:.1f}"):
    return fmt.format(x) if x is not None else "–"


def _when(x):
    return x["t_in"] if x.get("t_in") is not None else x["t_out"]


def settled(c, x, ended=False):
    """The stop is over: the car left the pit lane SETTLE_S ago, or left the world GONE_REJOIN_S ago
    without coming back (a swap brings it back in a second), or the session is over."""
    if x.get("t_out") is None:
        return False
    if ended:
        return True
    return c.race_t - x["t_out"] >= (SETTLE_S if x.get("progress_out") is not None else GONE_REJOIN_S)


class Detector:
    """One team's events, each once (see the module's docstring)."""

    def __init__(self, folder):
        self.path = os.path.join(folder, "notified.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                self.seen = json.load(f)
        except (OSError, ValueError):
            self.seen = {}
        self.follow = None           # Hub.follow: the stint plan in a car's race
        self.primed = set()          # cars looked at since the hub started
        self.dirty = False

    def scan(self, hub, now=None):
        now = time.time() if now is None else now
        out = []
        with hub.lock:
            for c in list(hub.cars.values()):
                if now - c.updated > WATCH_S:
                    self.primed.add(c.key)      # old: nothing to send, ever
                    continue
                self.follow = getattr(hub, "follow", None)
                out += self._car(c, now)
            if self.dirty:
                keep = {c.key for c in hub.cars.values() if now - c.updated < 86400}
                self.seen = {k: v for k, v in self.seen.items() if k in keep}
        if self.dirty:
            self._save()
        return out

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.seen, f)
        os.replace(tmp, self.path)
        self.dirty = False

    def _car(self, c, now):
        f = c.freshness(now)
        old = c.key not in self.primed and f["state"] == "ended"    # over before the hub looked
        self.primed.add(c.key)
        seen = self.seen.setdefault(c.key, {})
        out = []
        for key, ev, recent in self._detect(c, f, now, seen):
            if key in seen:
                continue
            seen[key] = round(now, 1)
            self.dirty = True
            if ev is not None and recent and not old:
                ev.key, ev.car, ev.t = key, c.key, now
                out.append(ev)
        return out

    def _detect(self, c, f, now, seen):
        m, r = c.meta, c.race or {}
        stype, track = m.get("session_type") or "Session", m.get("track") or "the track"
        where = f"{stype} at {track}"
        team = m.get("team")
        num = f"#{m['car_number']}" if m.get("car_number") else ""
        car = f"{team} {num}".strip() if team else (num or "the team car")
        live = f["state"] == "live"
        active = live and (f["fuel_fresh"] or r.get("our_prog") is not None)
        is_race = stype.lower().startswith("race")
        st = c.stats()
        laps = st["laps"]
        stops = sorted((x for x in c.stops if x.get("t_in") is not None or x.get("t_out") is not None), key=_when)
        sstops = c.stint_stops()            # the stops that end a stint: not a penalty served alone
        in_pits = any(x.get("t_out") is None for x in c.stops)
        driver = m.get("current_driver")
        ended = f["state"] == "ended"

        if active:
            body = f"{car} is on track: {where}" + (f", {m['car_name']}" if m.get("car_name") else "") + "."
            if driver:
                body += f" {driver} is driving."
            yield "session", Event("session", "", "", where, body, body), True

        if active and driver and driver != seen.get("@driver"):
            seen["@driver"] = driver        # a stop's out report can come before the new name
            self.dirty = True
            stint = f", stint {len(sstops) + 1}" if sstops else ""   # the swap's stop is still going on
            yield f"driving:{len(sstops)}:{driver}", Event(
                "driving", "", "", f"{driver} is driving", f"{driver} is driving the {car}: {where}{stint}.",
                f"{where}{stint}", about=driver), True

        for x in stops:
            if x.get("t_in") is None or not settled(c, x, ended):
                continue
            text = f"{_num(x.get('lane_s'), '{:.0f}')} s in the pit lane"
            if x.get("stall_s"):
                text += f" ({x['stall_s']:.0f} s stationary)"
            if x.get("fuel_added") is not None:
                text += f", +{x['fuel_added']:.1f} L"
            if x.get("swap"):
                text += f", {x.get('driver_in')} → {x.get('driver_out')}"
            elif x.get("driver_out"):
                text += f", {x['driver_out']} stays in"
            title = f"{'Penalty' if x.get('penalty') else 'Pit stop'}, lap {x.get('lap') or '?'}"
            if x.get("penalty"):
                text = "served: " + text
            yield f"stop:{x.get('id')}", Event(
                "stop", "", "", title, f"{car}, {where}: {text}.", text + "."), \
                c.race_t - x["t_out"] < RECENT_S

        if active and is_race and f["fuel_fresh"] and not in_pits:
            p = c.plan(st, now)
            if p.get("status") == "box" and p.get("box_lap") is not None:
                text = f"Lap {p['box_lap']}: box at the end of this lap"
                if p.get("add_at_box") is not None:
                    text += f", add {p['add_at_box']:.1f} L ({p.get('add_at_box_kind') or 'fuel'})"
                elif p.get("laps_left") is not None:
                    text += f", {p['laps_left']:.1f} laps of fuel left"
                yield f"box:{p['box_lap']}", Event("box", "", "", "Box this lap", f"{car}, {where}: {text}.",
                                                   text + ".", about=driver), True

        if active and is_race and self.follow:
            yield from self._next_driver(self.follow(c, st, c.plan(st, now), now), seen, driver, car, where)

        if active and is_race:
            yield from self._incidents(c, seen, car, where, driver, r)

        quiet = now - c.priv_wall
        last_out = max((x["t_out"] for x in stops if x.get("t_out") is not None), default=None)
        if (active and c.priv is not None and c.priv_from and quiet > SILENT_S and not in_pits
                and (r.get("state") or 0) < 5 and (last_out is None or c.race_t - last_out > 60)):
            text = (f"No data from {c.priv_from}'s agent for {quiet:.0f} s: the fuel plan is an estimate now. "
                    "Check their agent.")
            yield f"silent:{int(c.priv_wall)}", Event("silent", "", "", f"{c.priv_from}'s PC went quiet",
                                                      f"{car}, {where}: {text}", text, about=c.priv_from), True

        drives = []
        for s in st["stints"]:
            if drives and drives[-1]["driver"] == s["driver"]:
                drives[-1]["stints"].append(s)
            else:
                drives.append({"driver": s["driver"], "stints": [s]})
        for j, d in enumerate(drives):
            if not d["driver"]:
                continue
            nums = [s["stint"] for s in d["stints"]]
            after = sstops[nums[-1] - 1] if len(sstops) >= nums[-1] else None   # the stop that ended it
            if ended:
                recent = True
            elif after is not None and settled(c, after) and (after.get("swap") or j < len(drives) - 1):
                recent = c.race_t - after["t_out"] < RECENT_S
            else:                           # still driving, or the swap isn't over yet
                continue
            # the drive's stops: from the one before its first stint (not included) to the one after
            # its last; a penalty in between too
            lo = _when(sstops[nums[0] - 2]) if 2 <= nums[0] <= len(sstops) + 1 else float("-inf")
            hi = _when(after) if after is not None else float("inf")
            between = [x for x in stops if lo < _when(x) < hi]
            if after is not None and after.get("t_out") is not None:
                between = between + [after]
            dl = [l for l in laps if l["stint"] + 1 in nums]
            title, body, short = self._drive_text(d["driver"], nums, dl, between, car, where)
            yield f"drive_report:{nums[0]}:{d['driver']}", Event(
                "drive_report", "", "", title, body, short, about=d["driver"], tab="drivers"), recent

        if ended and laps:
            title, body, short = self._session_text(c, st, stops, car, where, is_race)
            yield "session_report", Event("session_report", "", "", title, body, short, tab="sessions"), True

    def _next_driver(self, plan, seen, driver, car, where):
        """The stint plan's next driver, NEXT_S before they get in (only at a swap); when the plan changes
        after that, the new one, and the one who heard it that it's off."""
        nxt = (plan or {}).get("next")
        if not nxt or plan.get("in_pits"):
            return
        told = seen.get("@next") or [None, None, 0]             # [stint, driver told, how many for this stint]
        if told[0] != nxt["n"]:
            told = [nxt["n"], None, 0]
        who = nxt["driver"] if nxt["swap"] else None
        if who == told[1] or (told[1] is None and nxt["in_s"] > NEXT_S):
            return
        n = told[2] + 1
        seen["@next"] = [nxt["n"], who, n]
        self.dirty = True
        mins = max(1, round(nxt["in_s"] / 60))
        if told[1]:
            text = f"The stint plan changed: {f'{who} drives' if who else f'{driver} stays in for'} stint {nxt['n']}"
            yield f"next_off:{nxt['n']}:{n}", Event("next_driver", "", "", "You're not next any more",
                                                    f"{told[1]}: {text}. {car}, {where}.", text + ".", about=told[1]), True
        if who:
            s = plan["stints"][1]
            text = (f"{driver or 'The driver'} boxes at the end of lap {nxt['lap']}, in about {mins} minute{'s' if mins != 1 else ''}. "
                    f"Your stint: laps {s['first']}–{s['last']}")
            yield f"next:{nxt['n']}:{n}", Event("next_driver", "", "", f"You drive next, in about {mins} min",
                                                f"{who}: {text}. {car}, {where}.", text + ".", about=who), True

    def _incidents(self, c, seen, car, where, driver, r):
        """A new incident (one event per count the team reaches), one contact (INC_NEAR) from a penalty
        or the limit, and a penalty step or the limit reached: the highest only, when the hub first
        sees a count that passed several (a restart, the first deploy)."""
        inc = c.incidents()
        n = (inc or {}).get("team")
        if n is None:
            return
        prev = seen.get("@inc")
        if not n:                           # none yet: the first one is "+4x"
            if prev is None:
                seen["@inc"] = 0
                self.dirty = True
            return
        if prev is None or n > prev:
            seen["@inc"] = n
            self.dirty = True
        lap = f" on lap {int(r['our_prog']) + 1}" if r.get("our_prog") is not None else ""
        nxt = inc.get("next")
        rest = ""
        if nxt:
            what = "a penalty" if nxt["kind"] == "penalty" else "the limit"
            rest = f"; {nxt['left']}x to {what} at {nxt['at']}x"
        elif inc.get("limit"):
            rest = f"; the limit is {inc['limit']}x"
        delta = f"+{n - prev}x" if prev is not None and n > prev else None
        who = f"{driver}: " if driver else ""
        text = f"{who}{delta or 'incidents'}{lap}, the team has {n}x{rest}"
        yield f"incident:{n}", Event("incident", "", "", f"Incident {delta}" if delta else f"Incidents: {n}x",
                                     f"{car}, {where}: {text}.", text + ".", about=driver), True
        if nxt and inc.get("near"):
            what = f"a penalty at {nxt['at']}x" if nxt["kind"] == "penalty" else f"the limit ({nxt['at']}x)"
            text = f"The team has {n}x: {nxt['left']}x to {what}"
            yield f"inc_near:{nxt['at']}", Event("incident_limit", "", "", f"{nxt['left']}x to {what}",
                                                 f"{car}, {where}: {text}.", text + ".", about=driver), True
        reached = inc.get("reached") or []
        for i, s in enumerate(reached):
            if s == "limit":
                title, text = "Incident limit reached", f"The team has {n}x, the limit is {inc['limit']}x"
            else:
                title, text = f"Incident penalty: {s}x", f"The team reached {s}x ({n}x now): iRacing gives a penalty"
            yield f"inc_step:{s}", Event("incident_limit", "", "", title, f"{car}, {where}: {text}.", text + ".",
                                         about=driver), i == len(reached) - 1

    @staticmethod
    def _drive_text(driver, nums, dl, stops, car, where):
        green = [l["lap_time"] for l in dl if l["green"]]
        fuel = [l["fuel_used"] for l in dl if l["valid"]]
        best, avg = TeamCar._best(dl), statistics.mean(green) if green else None
        fpl = statistics.mean(fuel) if fuel else None
        inc = sum(l.get("incidents") or 0 for l in dl)
        drove = sum(l["lap_time"] for l in dl if (l.get("lap_time") or 0) > 0)
        stints = f"stint {nums[0]}" if len(nums) == 1 else f"stints {nums[0]}–{nums[-1]}"
        span = f"laps {dl[0]['lap']}–{dl[-1]['lap']}" if dl else "no laps"
        lines = [f"{driver}'s drive in the {car}, {where}: {stints}, {span}.",
                 f"{len(dl)} laps in {duration(drove)}, best {lap_time(best)}, average {lap_time(avg)}"
                 f" ({len(green)} green laps)."]
        lines.append(f"Fuel: {_num(fpl, '{:.2f}')} L per lap. Incidents: {inc}.")
        if stops:
            lines.append("Pit stops: " + ", ".join(
                f"lap {x.get('lap') or '?'} ({_num(x.get('lane_s'), '{:.0f}')} s"
                + (", penalty" if x.get("penalty") else "")
                + (f", +{x['fuel_added']:.1f} L" if x.get("fuel_added") is not None else "")
                + (f", {x.get('driver_out')} got in" if x.get("swap") else "") + ")" for x in stops) + ".")
        short = f"{len(dl)} laps, best {lap_time(best)}, average {lap_time(avg)}"
        if fpl:
            short += f", {fpl:.2f} L/lap"
        return f"{driver}'s drive: {where}", "\n".join(lines), short + f", {inc}x."

    @staticmethod
    def _session_text(c, st, stops, car, where, is_race):
        r, laps = c.race or {}, st["laps"]
        best = TeamCar._best(laps)
        who = next((l.get("driver") for l in laps if l.get("lap_time") == best), None) if best else None
        head = f"{where}, {c.meta.get('car_name') or 'the car'} ({car})"
        if r.get("pos"):
            head += f": {'finished ' if is_race else ''}P{r['pos']}"
            if r.get("class_pos") and r["class_pos"] != r["pos"]:
                head += f" (P{r['class_pos']} in class)"
        lines = [head + ".",
                 f"{len(laps)} laps, best {lap_time(best)}" + (f" ({who})" if who else "")
                 + f", {len(stops)} pit stop{'s' if len(stops) != 1 else ''}.", "", "Drivers"]
        for d in sorted(st["drivers"], key=lambda d: -d["laps"]):
            lines.append(f"  {d['driver']}: {d['laps']} laps, best {lap_time(d['lap_best'])}, average "
                         f"{lap_time(d['lap_avg'])}, {_num(d['fpl'], '{:.2f}')} L/lap, {d['incidents']}x")
        lines += ["", "Stints"]
        for s in st["stints"]:
            lines.append(f"  {s['stint']}. {s['driver'] or '?'}: laps {s['first_lap']}–{s['last_lap']}, "
                         f"average {lap_time(s['lap_avg'])}, {_num(s['fpl'], '{:.2f}')} L/lap")
        if stops:
            lines += ["", "Pit stops"]
            for x in stops:
                lines.append(f"  lap {x.get('lap') or '?'}: {_num(x.get('lane_s'), '{:.0f}')} s in the lane"
                             + (", penalty" if x.get("penalty") else "")
                             + (f", +{x['fuel_added']:.1f} L" if x.get("fuel_added") is not None else "")
                             + (f", {x.get('driver_in')} → {x.get('driver_out')}" if x.get("swap") else ""))
        if is_race:
            said = _review_lines(c.review(st))
            if said:
                lines += ["", "How the advice held up"] + ["  " + x for x in said]
        short = f"{len(laps)} laps, best {lap_time(best)}" + (f" ({who})" if who else "")
        if r.get("pos"):
            short = f"P{r['pos']}, " + short
        return f"Session report: {where}", "\n".join(lines), short + "."


def _review_lines(rv):
    """The Team car tab's "How the advice held up" in a few lines (TeamCar.review)."""
    if not rv:
        return []
    sm, fin, out = rv["summary"], rv.get("finish"), []
    multi = any(x and x.get("pos") != x.get("cpos") for r in rv["stops"] for x in (r.get("pred"), r.get("out")))
    if sm["box_known"]:
        out.append(f"Came in on the box lap at {sm['on_box_lap']} of {sm['box_known']} stop{'s' if sm['box_known'] != 1 else ''}.")
    if sm["rejoin"]:
        gap = f" (its gap off by {sm['gap_err']:.1f} s, the median)" if sm.get("gap_err") is not None else ""
        out.append(f"Came out at the predicted {'class ' if multi else ''}position at {sm['cpos_ok']} of {sm['rejoin']}, "
                   f"behind the predicted car at {sm['ahead_ok']} of {sm['rejoin']}{gap}.")
    if sm["loss_measured"]:
        out.append(f"The stop's cost was off by {sm['loss_err']:.0f} s (the median of {sm['loss_measured']}"
                   + ("; the first stop had only the setting" if sm["loss"] > sm["loss_measured"] else "") + ").")
    if fin and fin.get("fuel_l") is not None:
        line = f"At the flag, lap {fin['lap']}: {fin['fuel_l']:.1f} L left"
        if fin.get("fuel_laps") is not None:
            line += f", {fin['fuel_laps']:.1f} lap{'' if abs(fin['fuel_laps'] - 1) < 0.05 else 's'}"
        line += "."
        if fin.get("last_kind") == "to finish":
            line += f" The last stop aimed for {fin['margin_laps']:g} lap of fuel spare."
        last = next((r for r in reversed(rv["stops"]) if not r["penalty"]), None)
        if last and last.get("advised_l") is not None and last.get("added_l") is not None and abs(last["added_l"] - last["advised_l"]) >= 1:
            d = last["added_l"] - last["advised_l"]
            line += f" It got {abs(d):.1f} L {'more' if d > 0 else 'less'} than advised."
        out.append(line)
    return out


# ---- email -----------------------------------------------------------------------------------
class Mailer:
    """SMTP with STARTTLS (submission, 587), logged in; one connection per batch."""

    def __init__(self, host, port, user, password, sender=None):
        self.host, self.port, self.user, self._password = host, int(port or 587), user, password
        self.sender = sender or formataddr(("teamdash", user))

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        host, user, pw = env.get("TEAMDASH_SMTP_HOST"), env.get("TEAMDASH_SMTP_USER"), env.get("TEAMDASH_SMTP_PASSWORD")
        if not (host and user and pw):
            return None
        return cls(host, env.get("TEAMDASH_SMTP_PORT") or 587, user, pw, env.get("TEAMDASH_MAIL_FROM"))

    def send(self, messages):
        """messages: [(to, subject, text)], sent over one connection."""
        domain = self.user.rpartition("@")[2] or None
        with smtplib.SMTP(self.host, self.port, timeout=20) as s:
            s.ehlo()
            s.starttls(context=ssl.create_default_context())
            s.ehlo()
            s.login(self.user, self._password)
            for to, subject, text in messages:
                msg = EmailMessage()
                msg["From"], msg["To"], msg["Subject"] = self.sender, to, subject
                msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid(domain=domain)
                msg.set_content(text)
                s.send_message(msg)


# ---- web push --------------------------------------------------------------------------------
def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def unb64u(s):
    s = str(s or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def push_endpoint_ok(url):
    """Only HTTPS to a known push service (and so where the network policy lets the hub go)."""
    try:
        u = urlparse(str(url or ""))
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return (u.scheme == "https" and port in (None, 443) and len(str(url)) <= 1000
            and (host in PUSH_HOSTS or any(host.endswith(d) and len(host) > len(d) for d in PUSH_DOMAINS)))


def _hkdf(salt, ikm, info, n):
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:n]


def encrypt(payload, p256dh, auth, salt=None, private_key=None):
    """RFC 8291 (aes128gcm, one record): the body a push service passes on to the browser.
    salt and private_key (the sender's one-time key) only for the RFC's test vector."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives import serialization
    ua_pub = unb64u(p256dh)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    key = private_key or ec.generate_private_key(ec.SECP256R1())
    as_pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = key.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(unb64u(auth), shared, b"WebPush: info\x00" + ua_pub + as_pub, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    rs = 4096
    if len(payload) + 17 + 16 > rs:
        raise ValueError("push message too long")
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + struct.pack("!IB", rs, len(as_pub)) + as_pub + body


def check_subscription(sub):
    """A browser's PushSubscription (toJSON): {endpoint, keys: {p256dh, auth}} -> (endpoint, p256dh, auth)."""
    if not isinstance(sub, dict) or not isinstance(sub.get("keys"), dict):
        raise ValueError("Send the browser's push subscription.")
    endpoint, keys = sub.get("endpoint"), sub["keys"]
    if not push_endpoint_ok(endpoint):
        raise ValueError("This browser's push service isn't one the hub can reach (Chrome, Firefox, Safari, Edge).")
    try:
        pub, auth = unb64u(keys.get("p256dh")), unb64u(keys.get("auth"))
    except (ValueError, TypeError):
        raise ValueError("The push subscription's keys don't decode.") from None
    if len(pub) != 65 or pub[0] != 4 or len(auth) != 16:
        raise ValueError("The push subscription's keys aren't P-256 ones.")
    return endpoint, keys["p256dh"], keys["auth"]


class Pusher:
    """Sends web push with the hub's VAPID key (made once, kept in key_path)."""

    def __init__(self, key_path, contact=CONTACT):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        self.contact = contact
        try:
            with open(key_path, "rb") as f:
                self.key = serialization.load_pem_private_key(f.read(), None)
        except FileNotFoundError:
            self.key = ec.generate_private_key(ec.SECP256R1())
            pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption())
            fd = os.open(key_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(pem)
            os.replace(key_path + ".tmp", key_path)
        self.public_key = b64u(self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                                  serialization.PublicFormat.UncompressedPoint))
        self._jwt = {}

    @classmethod
    def create(cls, key_path):
        """None when `cryptography` isn't installed: no web push."""
        try:
            import cryptography  # noqa: F401
        except ImportError:
            return None
        return cls(key_path)

    def token(self, endpoint, now=None):
        """The VAPID JWT for the endpoint's push service (RFC 8292), valid 12 h, made again after 1 h."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
        now = time.time() if now is None else now
        u = urlparse(endpoint)
        aud = f"{u.scheme}://{u.netloc}"
        t, tok = self._jwt.get(aud, (0, None))
        if tok and now - t < 3600:
            return tok
        head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        claims = b64u(json.dumps({"aud": aud, "exp": int(now) + 12 * 3600, "sub": self.contact},
                                 separators=(",", ":")).encode())
        r, s = decode_dss_signature(self.key.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
        tok = f"{head}.{claims}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
        self._jwt[aud] = (now, tok)
        return tok

    def send(self, sub, message, ttl=3600, urgency="normal"):
        """sub: {endpoint, p256dh, auth}; message: a dict (the service worker shows it). The push
        service's status: 201 delivered to it, 404/410 the subscription is gone."""
        endpoint = sub["endpoint"]
        if not push_endpoint_ok(endpoint):
            return 400
        body = encrypt(json.dumps(message, ensure_ascii=False).encode("utf-8"), sub["p256dh"], sub["auth"])
        req = urllib.request.Request(endpoint, data=body, method="POST", headers={
            "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
            "TTL": str(int(ttl)), "Urgency": urgency,
            "Authorization": f"vapid t={self.token(endpoint)}, k={self.public_key}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code


# ---- the notifier ----------------------------------------------------------------------------
URGENT = {"box": (120, "high"), "next_driver": (900, "high"), "driving": (900, "high"), "silent": (600, "high"), "stop": (1800, "normal"),
          "incident": (600, "normal"), "incident_limit": (900, "high"),
          "session": (3600, "normal"), "drive_report": (86400, "normal"), "session_report": (86400, "normal")}


class Notifier:
    """Watches the teams' hubs (Teams.hubs: the teams in use) and sends their events."""

    def __init__(self, teams, mailer=None, pusher=None, log=print):
        self.teams, self.acc = teams, teams.accounts
        self.mailer, self.pusher, self.log = mailer, pusher, log
        self.detectors, self.feeds = {}, {}
        self.jobs = queue.Queue()
        self.stop_ev = threading.Event()
        self.lock = threading.Lock()

    def start(self):
        threading.Thread(target=self._scan_loop, name="notify-scan", daemon=True).start()
        threading.Thread(target=self._deliver_loop, name="notify-send", daemon=True).start()
        return self

    def stop(self):
        self.stop_ev.set()
        self.jobs.put(None)

    def _scan_loop(self):
        while not self.stop_ev.wait(SCAN_S):
            try:
                self.scan()
            except Exception as e:      # never let one bad session stop the notifications
                self.log(f"notify: scan failed: {e!r}")

    def _deliver_loop(self):
        while True:
            job = self.jobs.get()
            if job is None:
                return
            try:
                self.deliver(*job)
            except Exception as e:
                self.log(f"notify: sending failed: {e!r}")

    # ---- events ----
    def scan(self, now=None):
        """Look at every loaded team once; queue what's new. Returns the events (tests)."""
        with self.teams.lock:
            hubs = list(self.teams.hubs.items())
        out = []
        for tid, hub in hubs:
            det = self.detectors.get(tid)
            if det is None:
                det = self.detectors[tid] = Detector(hub.data_dir)
            for ev in det.scan(hub, now):
                self.dispatch(tid, hub, ev)
                out.append((tid, ev))
        return out

    def dispatch(self, tid, hub, ev):
        """Who gets it, by which channel; queued for the sender thread, written to the feed."""
        mails, pushes = [], []
        for s in self.acc.subscribers(tid, ev.kind):
            if ev.kind in NOT_ABOUT_YOU and same_name(ev.about, s["iracing"]):
                continue
            if ev.kind in ONLY_TO_YOU and not same_name(ev.about, s["iracing"] or s["name"]):
                continue
            if "email" in s["channels"] and s["email"] and self.mailer:
                mails.append(s)
            if "push" in s["channels"] and self.pusher:
                pushes += self.acc.push_subs(s["user"])
        ev.sent = {"email": len(mails), "push": len(pushes)}
        feed = self._feed(tid, hub)
        with self.lock:
            feed.append(ev)
        try:
            with open(os.path.join(hub.data_dir, "events.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(self.event_json(ev), ensure_ascii=False) + "\n")
        except OSError as e:
            self.log(f"notify: {e}")
        if mails or pushes:
            self.jobs.put((tid, ev, mails, pushes))

    def _feed(self, tid, hub):
        with self.lock:
            feed = self.feeds.get(tid)
            if feed is None:
                feed = self.feeds[tid] = collections.deque(maxlen=FEED)
                try:
                    with open(os.path.join(hub.data_dir, "events.jsonl"), encoding="utf-8") as f:
                        for line in collections.deque(f, maxlen=FEED):
                            try:
                                feed.append(Event(**json.loads(line)))
                            except (ValueError, TypeError):
                                pass
                except OSError:
                    pass
            return feed

    @staticmethod
    def event_json(ev):
        return {k: getattr(ev, k) for k in ("kind", "key", "car", "title", "body", "short", "about", "tab", "t", "sent")}

    def recent(self, tid):
        hub = self.teams.hub(tid)
        if hub is None:
            return []
        feed = self._feed(tid, hub)
        with self.lock:
            events = list(feed)
        return [{k: v for k, v in self.event_json(e).items() if k != "body"} for e in reversed(events)]

    # ---- sending ----
    def message(self, tid, ev, url=None, footer=True):
        """An email's subject and text; url: the dashboard's address as the subscriber opens it."""
        team = (self.acc.team(tid) or {}).get("name") or "your team"
        label = EVENTS.get(ev.kind, (ev.kind,))[0]
        text = ev.body + (f"\n\n{url}/#{ev.tab}" if url else "")
        if footer:
            text += (f"\n\n-- \nYou get this because you asked for “{label}” by email in {team}."
                     + (f" Change that on the dashboard: {url}/#account" if url else " Change that on the dashboard's account page."))
        return f"{ev.title} · {team}", text

    def deliver(self, tid, ev, mails, pushes):
        ttl, urgency = URGENT.get(ev.kind, (3600, "normal"))
        if mails and self.mailer:
            try:
                self.mailer.send([(s["email"], *self.message(tid, ev, s["url"])) for s in mails])
            except (OSError, smtplib.SMTPException) as e:
                self.log(f"notify: email for {ev.kind} not sent: {e!r}")
        for p in pushes:
            msg = {"title": ev.title[:120], "body": ev.short[:300], "tag": f"{tid}:{ev.car}:{ev.kind}", "url": f"/#{ev.tab}"}
            try:
                code = self.pusher.send(p, msg, ttl, urgency)
            except (OSError, ValueError) as e:
                self.log(f"notify: push for {ev.kind} not sent: {e!r}")
                continue
            if code in (404, 410):          # the browser unsubscribed, or the subscription expired
                self.acc.push_gone(p["id"])
            elif code >= 300:
                self.log(f"notify: push service answered {code} for {ev.kind} ({urlparse(p['endpoint']).hostname})")
            else:
                self.acc.push_used(p["id"])

    def test(self, tid, user, channel):
        """Send a test notification to this user now; None when it went out, else what went wrong."""
        prof = self.acc.profile(user["id"])
        ev = Event("test", "test", "", "Test from teamdash", f"Hello {user['name']}, this is how notifications look.",
                   "This is how notifications look.", tab="account", t=time.time())
        if channel == "email":
            if not self.mailer:
                return "This hub has no mail account: email is off."
            if not prof["email"]:
                return "Enter your email address first."
            try:
                self.mailer.send([(prof["email"], *self.message(tid, ev, prof["url"], footer=False))])
            except smtplib.SMTPAuthenticationError:
                return "The mail server refused the hub's login: the hub's admin has to check its mail account."
            except (OSError, smtplib.SMTPException) as e:
                return f"Not sent: {e.__class__.__name__}."
            return None
        if not self.pusher:
            return "Web push is off on this hub."
        subs = self.acc.push_subs(user["id"])
        if not subs:
            return "Turn on notifications on a device first."
        bad = []
        for p in subs:
            try:
                code = self.pusher.send(p, {"title": ev.title, "body": ev.short, "tag": "test", "url": "/#account"}, 300, "high")
            except (OSError, ValueError) as e:
                bad.append(f"{p['label']}: {e.__class__.__name__}")
                continue
            if code in (404, 410):
                self.acc.push_gone(p["id"])
                bad.append(f"{p['label']}: it unsubscribed (removed)")
            elif code >= 300:
                bad.append(f"{p['label']}: its push service answered {code}")
        return "; ".join(bad) + "." if bad else None

