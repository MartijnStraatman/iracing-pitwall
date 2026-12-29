"""Claude's written advice on the Coach page. Hub side; needs the `anthropic` package and an API key
($ANTHROPIC_API_KEY, or $TEAMDASH_AI_KEY), else it's off and the page has its calculated advice only.

The hub calculates (coach.py), Claude writes: it gets the page's numbers (facts), never the telemetry,
and no names ("you" and "the other driver"). Every number in its text is checked against those facts;
if one isn't there it gets one chance to correct it, and what's left is shown with the report.

Per team <data>/coach/: usage.json (reports per month, against a limit) and per user the last report
for each comparison, reports/<user>/<key>.json, so opening it again costs nothing. A report is only
its user's: it may be about their own lap file (olap.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time

MODEL = "claude-opus-5-6"
EFFORT = "medium"
MAX_TOKENS = 16000             # the thinking counts too; a report is ~1000
TIMEOUT_S = 240.0
MONTHLY = 60                   # reports per team per month ($TEAMDASH_AI_MONTHLY)
ADVICE_V = 1                   # bump when the prompt or the schema changes

SYSTEM = """You are a driving coach for a sim racing team (iRacing GT3 cars). You get measurements of one \
driver's typical lap (from their fastest clean laps), corner by corner, against a reference, and you write \
what this driver should work on.

The reader is the driver: say "you". Call the reference what the data calls it. Write plain, short sentences \
that a driver can act on in the car, in English. Avoid engineering jargon; if you need a term such as trail \
braking, say what the foot does.

Work only from the measurements:
- Every number you write must be in the data, as given (rounding is fine). Don't calculate new numbers: \
differences and totals are already there. Don't put a number on a gain you can't read from the data.
- Times lost are in seconds; below zero means this driver is faster there.
- Name corners only as "corner N", with its place on the lap in metres when that helps. Don't use track \
corner names, and don't add facts about the track, the car or the setup that aren't in the data.
- The measurements show what is different, not why. Where the cause is a guess, say so ("probably").
- A difference where "certain" is false is within the driver's own variation: don't build advice on it.
- If the fuel at the start of the laps is known and differs, say what that does to the comparison, without a number \
for its effect. If it isn't known, leave fuel out.
- Losing time on the way out of a corner often starts with the way in. Look at both halves before choosing what \
to change, and give one change per corner to begin with.

Corners: at most three, the ones that matter most. The plan: two to four steps for the next practice session, in \
order, each with how to notice that it works. Don't repeat the same advice in different words."""

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["headline", "summary", "corners", "strengths", "plan"],
    "properties": {
        "headline": {"type": "string", "description": "The one thing to work on, in one sentence of at most 15 words."},
        "summary": {"type": "string", "description": "Two to four sentences: the pattern behind the time lost."},
        "corners": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["corner", "what", "do"],
            "properties": {"corner": {"type": "integer", "description": "The corner's number in the data."},
                           "what": {"type": "string", "description": "What happens there now, one or two sentences."},
                           "do": {"type": "string", "description": "What to change, one or two sentences."}}}},
        "strengths": {"type": "string", "description": "What this driver does better than the reference, one or two sentences."},
        "plan": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["step", "check"],
            "properties": {"step": {"type": "string", "description": "What to do, one or two sentences."},
                           "check": {"type": "string", "description": "How to notice that it works, one sentence."}}}},
    }}


class AdviceError(Exception):
    """Why there's no report, in words for the page. billed: the request was answered (and paid)."""

    def __init__(self, text, billed=False):
        super().__init__(text)
        self.billed = billed


# ---- what Claude gets ---------------------------------------------------------------------------------
def _clock(s):
    return f"{int(s // 60)}:{s % 60:06.3f}"


def facts(a):
    """coach.analyze's result as what Claude writes from: the same numbers, with words for keys, no
    names, ids or traces."""
    self_ref = a["kind"] == "self"
    other = {"driver": "the other driver", "ghost": "the reference lap", "self": "your own best run through each corner"}[a["kind"]]
    m, r = a["mine"], a["ref"]
    side = lambda s: {k: v for k, v in {
        "braking_starts_at_m": s["brake_d"], "speed_when_braking_starts_kmh": s["brake_v"], "hardest_braking_percent": s["peak"],
        "slowest_speed_kmh": s["apex_v"], "slowest_point_at_m": s["apex_d"], "full_throttle_from_m": s["full_d"],
        "speed_100_m_after_the_slowest_point_kmh": s["exit_v"], "top_speed_before_the_next_corner_kmh": s["top_v"],
        "time_s": s["time"]}.items() if v is not None}
    corners = []
    for c in a["corners"]:
        e = {"corner": c["n"], "slowest_point_at_m": c["apex_d"], "time_lost_s": c["loss"], "of_that_before_the_slowest_point_s": c["entry"],
             "of_that_after_the_slowest_point_s": c["exit"], "certain": c["sure"], "you": side(c["mine"]), "reference": side(c["ref"]),
             "differences": ["you: " + d.replace("the other", "the reference") for d in c["diffs"]]}
        if c["spread"] is not None:
            e["your_time_varies_by_s"] = c["spread"]
        if c["brake_spread"] is not None:
            e["your_braking_point_varies_by_m"] = c["brake_spread"]
        corners.append(e)
    lap = {"your_best_lap": _clock(m["best"]), "your_typical_lap": _clock(m["typical"]), "your_laps": m["laps"],
           "your_best_corners_added_up": _clock(m["ideal"])}
    if not self_ref:
        lap["reference_best_lap"] = _clock(r["best"])
        if r["typical_of"] > 1:
            lap["reference_typical_lap"] = _clock(r["typical"])
    out = {"reference": other, "track_length_m": a["len_m"], "laps": lap, "corners": corners,
           "corners_that_cost_most": a["worst"], "corners_where_you_are_faster": a["better"],
           "grades_a_best_to_e": {g["name"]: g["grade"] for g in a["grades"] if g["grade"]},
           "habits_over_the_whole_lap": [{"what": h["name"], "unit": h["unit"], "you": h["mine"], "reference": h["ref"],
                                          "stands_out": h["bad"], **({"meaning": h["text"]} if h["text"] else {})} for h in a["habits"]]}
    if m["fuel"] is not None and r["fuel"] is not None:
        out["fuel_at_the_start_of_the_laps_l"] = {"you": m["fuel"], "reference": r["fuel"], "difference": round(abs(m["fuel"] - r["fuel"]), 1)}
    return out


def basis(f):
    """A hash of the facts: a report is up to date while these are the same."""
    return hashlib.sha256(json.dumps([ADVICE_V, f], sort_keys=True).encode()).hexdigest()[:16]


# ---- checking the numbers -------------------------------------------------------------------------------
NUM = re.compile(r"(?<![\w.])(?:\d+:\d{2}(?:\.\d+)?|\d+(?:\.\d+)?)(?!\d)")
# how much to practise is Claude's to choose, not a measurement
AMOUNT = re.compile(r"(?<![\w.])\d+(?:\s*(?:-|–|to|or)\s*\d+)?(?:\s+\w+){0,2}?\s+(?:laps?|minutes?|times|runs?|stints?|sessions?|tries|attempts|steps?)\b", re.I)


def _value(tok):
    m, _, s = tok.rpartition(":")
    return (int(m) if m else 0) * 60 + float(s)


def _numbers(x, out):
    if isinstance(x, bool) or x is None:
        return
    if isinstance(x, (int, float)):
        out.append(abs(float(x)))
    elif isinstance(x, str):
        out.extend(_value(t) for t in NUM.findall(x))
    elif isinstance(x, dict):
        for v in x.values():
            _numbers(v, out)
    elif isinstance(x, list):
        for v in x:
            _numbers(v, out)


def _texts(rep):
    yield from (rep["headline"], rep["summary"], rep["strengths"])
    for c in rep["corners"]:
        yield from (c["what"], c["do"])
    for p in rep["plan"]:
        yield from (p["step"], p["check"])


def strange_numbers(rep, f):
    """The numbers in a report's text that aren't in the facts, as written (rounded as written)."""
    known, out = [0.0, 100.0], []              # "0 %", "100 %", and 100 m after a corner (a key's name)
    _numbers(f, known)
    for text in _texts(rep):
        for tok in NUM.findall(AMOUNT.sub(" ", text)):
            dec = len(tok.partition(".")[2])
            v = _value(tok)
            if not any(abs(k - v) <= 0.5 * 10 ** -dec + 1e-6 for k in known) and tok not in out:
                out.append(tok)
    return out


def check(rep, f):
    """The report as shown, or ValueError. Corners that aren't in the data are left out."""
    if not isinstance(rep, dict):
        raise ValueError("not a report")
    text = lambda v: v.strip()[:1500] if isinstance(v, str) else ""
    ns = {c["corner"] for c in f["corners"]}
    out = {"headline": text(rep.get("headline")), "summary": text(rep.get("summary")), "strengths": text(rep.get("strengths")),
           "corners": [{"corner": c["corner"], "what": text(c.get("what")), "do": text(c.get("do"))}
                       for c in rep.get("corners") or [] if isinstance(c, dict) and c.get("corner") in ns][:3],
           "plan": [{"step": text(p.get("step")), "check": text(p.get("check"))}
                    for p in rep.get("plan") or [] if isinstance(p, dict) and p.get("step")][:5]}
    if not out["headline"] or not (out["corners"] or out["plan"]):
        raise ValueError("an empty report")
    return out


# ---- asking Claude ---------------------------------------------------------------------------------------
class Claude:
    """Writes a report from the facts. One request, a second one only to correct numbers."""

    def __init__(self, key, model=MODEL, http_client=None):
        import anthropic                       # only here: a hub without the package runs without advice
        self.anthropic, self.model = anthropic, model
        self.client = anthropic.Anthropic(api_key=key, timeout=TIMEOUT_S, max_retries=2,
                                          **({"http_client": http_client} if http_client else {}))

    @classmethod
    def from_env(cls, env=os.environ):
        key = env.get("TEAMDASH_AI_KEY") or env.get("ANTHROPIC_API_KEY")
        if not key:
            return None
        try:
            return cls(key.strip(), env.get("TEAMDASH_AI_MODEL") or MODEL)
        except ImportError:
            return None

    def _ask(self, messages):
        A = self.anthropic
        try:
            # fallbacks: if a safety filter declines (it shouldn't, here), the API has another model answer
            r = self.client.beta.messages.create(
                model=self.model, max_tokens=MAX_TOKENS, system=SYSTEM, messages=messages,
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": SCHEMA}})
        except (A.AuthenticationError, A.PermissionDeniedError):
            raise AdviceError("Anthropic refused the hub's API key: check the key.") from None
        except A.RateLimitError:
            raise AdviceError("Too many requests to Claude right now: try again in a few minutes.") from None
        except A.APITimeoutError:
            raise AdviceError("Claude took too long to answer: try again.") from None
        except A.APIConnectionError:
            raise AdviceError("The hub can't reach Anthropic's API.") from None
        except A.APIStatusError as e:
            if e.status_code >= 500:
                raise AdviceError("Claude isn't available right now: try again in a few minutes.") from None
            print(f"advice: the API answered {e.status_code}: {e.message}")        # the hub's log, for its admin
            raise AdviceError(f"Anthropic's API refused the request ({e.status_code}): the hub's log says why.") from None
        if r.stop_reason != "end_turn":
            why = {"refusal": "Claude declined to write this.", "max_tokens": "Claude's answer got too long."}
            raise AdviceError(why.get(r.stop_reason, "Claude's answer wasn't usable: try again."), billed=True)
        text = next((b.text for b in reversed(r.content) if b.type == "text"), None)
        try:
            return r, json.loads(text or "")
        except ValueError:
            raise AdviceError("Claude's answer wasn't usable: try again.", billed=True) from None

    def write(self, f):
        """(report, {"model", "in", "out"}): the report as check() gives it, with `unchecked`: the
        numbers in it that aren't measurements."""
        msgs = [{"role": "user", "content": "The measurements:\n" + json.dumps(f, ensure_ascii=False)}]
        r, raw = self._ask(msgs)
        used = {"model": r.model, "in": r.usage.input_tokens, "out": r.usage.output_tokens}
        try:
            rep = check(raw, f)
        except ValueError:
            raise AdviceError("Claude's answer wasn't usable: try again.", billed=True) from None
        odd = strange_numbers(rep, f)
        if odd:
            msgs += [{"role": "assistant", "content": r.content},
                     {"role": "user", "content": "These numbers in your report aren't in the measurements: " + ", ".join(odd)
                      + ". Write the whole report again, with only numbers from the measurements."}]
            try:
                r2, raw2 = self._ask(msgs)
                used["in"] += r2.usage.input_tokens
                used["out"] += r2.usage.output_tokens
                rep2 = check(raw2, f)
                odd2 = strange_numbers(rep2, f)
                if len(odd2) <= len(odd):
                    rep, odd, used["model"] = rep2, odd2, r2.model
            except (AdviceError, ValueError):
                pass                           # the first report stands, with its numbers marked
        rep["unchecked"] = odd
        return rep, used


class Reports:
    """A team's reports: written in a thread each, one at a time per user, kept and counted."""

    def __init__(self, data_dir, writer=None, monthly=MONTHLY):
        self.dir = os.path.join(data_dir, "coach")
        self.writer, self.monthly = writer, monthly
        self.lock = threading.Lock()
        self.jobs = {}                         # user -> {"key", "thread", "error"}

    def _path(self, uid, key):
        return os.path.join(self.dir, "reports", str(int(uid)), key + ".json")

    @staticmethod
    def key(sel):
        return hashlib.sha256("|".join(str(sel[k]).lower() for k in ("track", "car", "driver", "ref")).encode()).hexdigest()[:16]

    @staticmethod
    def _load(path, default):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    @staticmethod
    def _save(path, obj):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(obj, f, separators=(",", ":"))
        os.replace(path + ".tmp", path)

    def _count(self, n=0, tokens=None, now=None):
        """This month's reports, after adding n (self.lock held)."""
        path, month = os.path.join(self.dir, "usage.json"), time.strftime("%Y-%m", time.gmtime(now or time.time()))
        use = self._load(path, {})
        m = use.setdefault(month, {"reports": 0, "in": 0, "out": 0})
        if n or tokens:
            m["reports"] = max(0, m["reports"] + n)
            for k in ("in", "out"):
                m[k] += (tokens or {}).get(k, 0)
            self._save(path, use)
        return m["reports"]

    def status(self, uid, sel, now_basis):
        """What the page shows: {on, left, running, error, report, current}."""
        with self.lock:
            key, job = self.key(sel), self.jobs.get(uid) or {}
            rep = self._load(self._path(uid, key), None)
            mine = job.get("key") == key
            return {"on": self.writer is not None, "left": max(0, self.monthly - self._count()),
                    "running": bool(mine and job.get("thread")), "busy": bool(job.get("thread")),
                    "error": job.get("error") if mine else None, "report": rep, "current": bool(rep and rep.get("basis") == now_basis)}

    def start(self, uid, sel, f):
        """Have a report written. ValueError: off or already writing; OverflowError: the month's are used."""
        if self.writer is None:
            raise ValueError("This hub has no API key for Claude.")
        with self.lock:
            if (self.jobs.get(uid) or {}).get("thread"):
                raise ValueError("Claude is still writing your last one.")
            if self._count() >= self.monthly:
                raise OverflowError(f"The team has used its {self.monthly} reports for this month.")
            self._count(1)                     # now, so two at once can't pass the limit; given back if nothing was paid
            t = threading.Thread(target=self._run, args=(uid, self.key(sel), f), daemon=True)
            self.jobs[uid] = {"key": self.key(sel), "thread": t, "error": None}
        t.start()
        return t

    def _run(self, uid, key, f):
        error, used, back = None, None, 0
        try:
            rep, used = self.writer.write(f)
            rep.update(basis=basis(f), at=time.time(), model=used["model"])
        except AdviceError as e:
            rep, error, back = None, str(e), 0 if e.billed else -1
        except Exception as e:                 # a bug must not leave it "writing" for ever
            print(f"advice: {type(e).__name__}: {e}")
            rep, error, back = None, "Something went wrong while writing: the hub's log says what.", -1
        with self.lock:
            try:
                if rep:
                    self._save(self._path(uid, key), rep)
                self._count(back, used)
            except OSError as e:
                error = f"The report couldn't be saved: {e.strerror}."
            self.jobs[uid] = {"key": key, "thread": None, "error": error}
