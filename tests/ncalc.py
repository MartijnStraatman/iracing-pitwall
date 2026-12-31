"""For test_simhub.py: SimHub's NCalc formulas as far as simhub/build_dash.py uses them, compiled to Python, and a
dashboard's variables and bindings worked out frame by frame. The rules are the ones OpenDash and simhub-dash-editor
found in SimHub 9.12.6: variables in the order of the list, one that reads itself or one further down gets last
frame's value; arithmetic and comparing with null fails; a formula that fails keeps its last value."""
import math
import re

TOKEN = re.compile(r"\s*(?:(\d+\.\d+|\d+)|'([^']*)'|\[([^\]]+)\]|([A-Za-z_]+)|(&&|\|\||<=|>=|[-+*/%()<>=,!]))")
LEVELS = [("||",), ("&&",), ("=",), ("<", ">", "<=", ">="), ("+", "-"), ("*", "/", "%")]


class Failed(Exception):
    """The formula throws in SimHub: a text stays empty or as it was."""


def number(*vals):
    for v in vals:
        if v is None or isinstance(v, (str, bool)):
            raise Failed(f"{v!r} in a sum or a comparison")
    return vals


def op(o, a, b):
    if o == "+" and isinstance(a, str):
        return a + ("" if b is None else show(b))
    if o == "=" and isinstance(a, str) and isinstance(b, str):
        return a == b
    a, b = number(a, b)
    if o in "/%" and b == 0:
        raise Failed("divided by zero")
    return {"+": lambda: a + b, "-": lambda: a - b, "*": lambda: a * b, "/": lambda: a / b, "%": lambda: math.fmod(a, b),
            "=": lambda: a == b, "<": lambda: a < b, ">": lambda: a > b, "<=": lambda: a <= b, ">=": lambda: a >= b}[o]()


def show(v):
    return v if isinstance(v, str) else str(int(v)) if float(v).is_integer() else repr(v)


def fmt(v, pattern):
    if v is None:
        return None
    number(v)
    whole, _, dec = pattern.partition(".")
    s = f"{math.floor(abs(v) * 10 ** len(dec) + 0.5 + 1e-9) / 10 ** len(dec):.{len(dec)}f}"
    s = s.zfill(len(whole) + (len(dec) + 1 if dec else 0))
    return ("-" if v < 0 and float(s) else "") + s


def short_time(t, dec, sign, minutes):
    if t is None:
        return None
    if not isinstance(t, Span):
        raise Failed("toshorttime of a number")
    k = 10 ** dec
    whole, part = divmod(int(t.s * k + 1e-6), k)
    m, s = divmod(whole, 60)
    head = f"{m // 60}:{m % 60:02d}:{s:02d}" if m >= 60 else f"{m}:{s:02d}" if m or minutes else str(s)
    return ("+" if sign else "") + head + f".{part:0{dec}d}"


class Span:
    """A .NET TimeSpan."""
    def __init__(self, s):
        self.s = s


def compile_(text):
    """The formula as a function of (read, call): read("a.b") gives an input or variable, call(name, *args) a function."""
    toks, i = [], 0
    while i < len(text.rstrip()):
        m = TOKEN.match(text, i)
        if not m:
            raise SyntaxError(f"{text[i:i + 30]!r} in {text!r}")
        toks.append(next((k, v) for k, v in zip(("num", "str", "in", "name", "op"), m.groups()) if v is not None))
        i = m.end()
    toks.append(("end", ""))
    at = 0

    def take(want=None):
        nonlocal at
        k, v = toks[at]
        if want is not None and v != want:
            raise SyntaxError(f"{want!r} expected, {v!r} found in {text!r}")
        at += 1
        return k, v

    def level(n):
        nonlocal at
        if n == len(LEVELS):
            return atom()
        a = level(n + 1)
        while toks[at][0] == "op" and toks[at][1] in LEVELS[n]:
            o = take()[1]
            a = (lambda o, a, b: {"||": lambda r, c: bool(a(r, c)) or bool(b(r, c)), "&&": lambda r, c: bool(a(r, c)) and bool(b(r, c))}
                 .get(o) or (lambda r, c: op(o, a(r, c), b(r, c))))(o, a, level(n + 1))
        return a

    def atom():
        k, v = take()
        if k == "num":
            x = float(v) if "." in v else int(v)
            return lambda r, c: x
        if k == "str":
            return lambda r, c: v
        if k == "in":
            return lambda r, c: r(v)
        if (k, v) == ("op", "-"):
            a = atom()
            return lambda r, c: op("-", 0, a(r, c))
        if (k, v) == ("op", "("):
            a = level(0)
            take(")")
            return a
        if k != "name":
            raise SyntaxError(f"{v!r} in {text!r}")
        if v in ("true", "false"):
            return lambda r, c: v == "true"
        take("(")
        args = []
        while toks[at][1] != ")" or toks[at][0] != "op":
            args.append(level(0))
            if toks[at] == ("op", ","):
                take()
        take(")")
        if v == "if" and len(args) == 3:
            return lambda r, c: args[1](r, c) if args[0](r, c) else args[2](r, c)
        if v == "isnull" and len(args) == 2:
            def isnull(r, c):
                x = args[0](r, c)
                return args[1](r, c) if x is None else x
            return isnull
        return lambda r, c: c(v, *(a(r, c) for a in args))

    tree = level(0)
    take("")
    return tree


FUNCTIONS = {("isnull", 1): lambda v: v is None, ("format", 2): fmt,
             ("format", 3): lambda v, pattern, sign: ("+" if sign and v is not None and v >= 0 else "") + (fmt(v, pattern) or ""), ("truncate", 1): lambda v: float(math.trunc(number(v)[0])), ("toshorttime", 4): short_time,
             ("timespantoseconds", 1): lambda v: v.s if isinstance(v, Span) else None}
DRIVER = ("position", "classposition", "carclass", "carnumber", "shortname", "name", "bestlap", "lastlap", "gaptoleader",
          "currentlaphighprecision", "iscarinpitlane")


class Dash:
    """The dashboard: frame(inputs, field) works out the variables, item(name, property) one binding. `field`: the cars
    in the leaderboard's order, each a dict with DRIVER's names, `us` for ours. `failed`: what threw."""

    def __init__(self, doc):
        self.vars = [(v["VariableName"], compile_(v["ValueExpression"]["Expression"])) for v in doc["Variables"]["DashboardVariables"]]
        self.values, self.items, self.failed = {}, {}, []
        for screen in doc["Screens"]:
            self._items(screen["Items"])

    def _items(self, items):
        for x in items:
            for prop, b in x.get("Bindings", {}).items():
                self.items[x["Name"], prop] = compile_(b["Formula"]["Expression"])
            self._items(x.get("Childrens", []))

    def _read(self, name):
        return self.values.get(name[9:].lower()) if name.startswith("variable.") else self.inputs.get(name.split(".", 1)[1])

    def _call(self, name, *args):
        if (name, len(args)) in FUNCTIONS:
            return FUNCTIONS[name, len(args)](*args)
        us = next((i for i, c in enumerate(self.field, 1) if c.get("us")), None)
        if (name, len(args)) == ("getplayerleaderboardposition", 0):
            return us
        if (name, len(args)) == ("getopponentleaderboardposition_playerclassonly", 1):
            ours = [i for i, c in enumerate(self.field, 1) if us and c["carclass"] == self.field[us - 1]["carclass"]]
            return ours[args[0] - 1] if 1 <= args[0] <= len(ours) else None
        if name.startswith("driver") and name[6:] in DRIVER and len(args) == 1:
            return self.field[args[0] - 1].get(name[6:]) if args[0] and 1 <= args[0] <= len(self.field) else None
        raise SyntaxError(f"SimHub has no {name} with {len(args)} arguments")

    def frame(self, inputs, field=()):
        self.inputs, self.field = inputs, field
        for name, f in self.vars:
            try:
                self.values[name.lower()] = f(self._read, self._call)
            except Failed as e:
                self.failed.append((name, str(e)))

    def item(self, name, prop="Text"):
        try:
            return self.items[name, prop](self._read, self._call)
        except Failed as e:
            self.failed.append((f"{name}: {prop}", str(e)))

    def everything(self):
        return {k: self.item(*k) for k in self.items}
