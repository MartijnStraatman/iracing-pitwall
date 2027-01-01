"""The Setups page (experimental): the setup read from an .ibt (ibtcar.py), what makes two laps' setups the
same, the sheet of one setup or of two (setups.py), and the page's endpoint. Every setup here is made up."""
import json
import os
import random
import re
import sys
import tempfile
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import ibt                                                    # noqa: E402
import ibtcar                                                 # noqa: E402
import ibtfile                                                # noqa: E402
import setups                                                 # noqa: E402
from hub import Hub                                           # noqa: E402
from test_laps import make_lap, start_server                  # noqa: E402

BASE = ibtcar.setup("CarSetup:\n" + ibtfile.GARAGE)
# another car's names: spring perches, blades, a damper per corner
BLADES = {"TiresAero/LeftFront/StartingPressure": "159 kPa", "Chassis/FrontBrakes/ArbBlades": "D2-D2", "Chassis/FrontBrakes/CenterFrontSplitterHeight": "50.0 mm",
          "Chassis/LeftFront/RideHeight": "57.9 mm", "Chassis/LeftFront/SpringPerchOffset": "29.00 mm", "Chassis/RightFront/RideHeight": "57.9 mm",
          "Chassis/RightFront/SpringPerchOffset": "29.00 mm", "Chassis/Rear/ArbBlades": "D3-D3", "Chassis/Rear/FuelLevel": "100.0 L",
          "Dampers/LeftFrontDamper/LsCompDamping": "6 clicks", "Dampers/RightFrontDamper/LsCompDamping": "6 clicks"}


def change(values, **new):
    """The setup with other values; keys by their end, "/" written as "__"."""
    out = dict(values)
    for k, v in new.items():
        hit = [x for x in out if x.endswith(k.replace("__", "/"))]
        assert hit, k
        out.update({x: v for x in hit})
    return out


def lap(n, values=BASE, driver="Bas", time=None, name="base", start=1797500000, bias=50.0, fuel=60.0, **kw):
    x = make_lap(lap=n, driver=driver, t_start=100.0 * n)
    if time:
        x["ch"]["t"] = [t * time / x["lap_time"] for t in x["ch"]["t"]]
        x["lap_time"] = time
    x["start"] = start
    if values:
        x["rig"] = {"v": 1, "setup": values, "name": name, "modified": False, "dc": {"bias": bias, "abs": 4, "tc": 5}, "air": 19.0, "track_temp": 27.0, "fuel": fuel}
    return {**x, **kw}


class Reading(unittest.TestCase):
    def read(self, yaml_text=None, **kw):
        rows, _ = ibtfile.drive(**kw)
        with tempfile.TemporaryDirectory() as d:
            p = ibtfile.write(os.path.join(d, "a.ibt"), rows, yaml_text=yaml_text)
            return ibtcar.add(p, ibt.read(p)[1])

    def test_the_garage_the_name_and_the_wheel(self):
        laps = self.read(laps=4, bias={3: 48.25})
        self.assertEqual([x["rig"]["dc"] for x in laps], [{"bias": b, "abs": 4.0, "tc": 5.0} for b in (50.0, 48.25, 50.0, 50.0)])
        rig = laps[0]["rig"]
        self.assertEqual((rig["name"], rig["modified"], rig["air"], rig["track_temp"]), ("practice_base", False, 19.0, 27.0))
        self.assertEqual(rig["setup"]["Chassis/LeftFront/Camber"], "-3.8 deg")
        self.assertEqual(rig["setup"]["TiresAero/TireType/TireType"], "Dry")
        self.assertEqual(rig["setup"]["Chassis/InCarAdjustments/AbsSetting"], "4 (ABS)")
        self.assertEqual(len(rig["setup"]), len(re.findall(r"^ +[^:]+: \S", ibtfile.GARAGE, re.M)))       # every value, none twice
        self.assertGreater(laps[0]["rig"]["fuel"], laps[-1]["rig"]["fuel"])
        self.assertEqual(laps[0]["car"], "Ferrari 296 GT3")                        # the car's name stays
        setups.validate(rig)

    def test_what_a_file_may_lack(self):
        self.assertNotIn("rig", self.read(ibtfile.yaml(garage=""), laps=1)[0])
        rig = self.read(ibtfile.yaml(setup="", modified=1), laps=1)[0]["rig"]
        self.assertEqual((rig["name"], rig["modified"]), (None, True))

    def test_the_hub_takes_as_much_as_the_agent_sends(self):
        big = "CarSetup:\n" + "".join(f" Section{i}:\n  Option: {'x' * 99}\n" for i in range(300))
        values = ibtcar.setup(big)
        self.assertEqual(len(values), setups.MAX_VALUES)
        setups.validate({"v": ibtcar.RIG_V, "setup": values, "name": "n" * ibtcar.MAX_TEXT, "dc": {}})
        self.assertLessEqual(ibtcar.RIG_V, setups.RIG_V)


class FromAnAgent(unittest.TestCase):
    def test_what_the_hub_doesn_t_know_goes_the_setup_stays(self):
        """The agents of v0.7.0 and v0.7.1 also sent how the car drove (the Handling page, since gone), as version 2."""
        rig = {**lap(1)["rig"], "v": 2}
        sent = {**rig, "wet": True, "geo": [50.0, 1.1], "ch": {"st": [1.0], "yr": [2.0], "sl": [0.1]}, "heights": {"front": 40.0}, "abs_share": 5.0, "tyres": {}}
        self.assertEqual(setups.validate(sent), setups.validate(rig))
        self.assertEqual([setups.validate({**sent, "v": v})["v"] for v in (1, 2, 3, setups.RIG_V)], [1, 2, setups.KNOWN_V, setups.KNOWN_V])
        self.assertGreaterEqual(setups.KNOWN_V, 2)                                # less: those agents would send it again every hour
        with self.assertRaises(ValueError):
            setups.validate({**sent, "v": setups.RIG_V + 1})


class SameSetup(unittest.TestCase):
    def test_what_is_not_an_option_doesn_t_make_another_setup(self):
        for k, v in {"FuelLevel": "20.0 L", "LastHotPressure": "175 kPa", "LastTempsOMI": "70C, 75C, 80C", "TreadRemaining": "90%, 91%, 92%",
                     "CornerWeight": "3000 N", "CrossWeight": "50.1%", "FWtdist": "45.3%", "UpdateCount": "9", "NightLedStripColor": "Red",
                     "DashDisplayPage": "Race 2", "FrontSplitterHeight": "50.0 mm", "BrakePressureBias": "52.0%", "AbsSetting": "1 (ABS)",
                     "TcSetting": "1 (TC)", "FrontRhAtSpeed": "40 mm"}.items():
            self.assertEqual(setups.setup_id(change(BASE, **{k: v})), setups.setup_id(BASE), k)
        self.assertEqual(setups.setup_id(dict(reversed(BASE.items()))), setups.setup_id(BASE))

    def test_every_option_does(self):
        for k in ("RarbSetting", "__Rear__WingSetting", "LeftFront__Camber", "RightRear__ToeIn", "StartingPressure", "DiffPreload", "TireType__TireType",
                  "RearDampers__LowSpeedCompressionDamping", "LeftRear__RideHeight"):
            self.assertNotEqual(setups.setup_id(change(BASE, **{k: "other"})), setups.setup_id(BASE), k)

    def test_ride_height_follows_from_the_perches_where_a_car_has_them(self):
        self.assertEqual(setups.setup_id(change(BLADES, RideHeight="57.1 mm")), setups.setup_id(BLADES))
        self.assertNotEqual(setups.setup_id(change(BLADES, SpringPerchOffset="28.00 mm")), setups.setup_id(BLADES))


def lines(tabs, differ=False):
    """The sheet as [(tab, group, what, unit, front, rear)] or, for an option of the whole car, [(..., value)]; a value is {"a": ..., "b": ...},
    of one setup just its text. differ: only the lines that differ."""
    flat = lambda c: c["a"] if list(c) == ["a"] else c
    return [(t["name"], g["name"], r["what"], r["unit"], *(flat(r[k]) for k in ("front", "rear", "only") if k in r))
            for t in tabs for g in t["groups"] for r in g["rows"] if r["differs"] or not differ]


class Sheet(unittest.TestCase):
    FOLLOW = setups.FOLLOW

    def test_a_garage_as_iracing_lays_it_out(self):
        self.assertEqual(lines(setups.sheet(BASE)), [
            ("Tyres and aero", None, "Starting pressure", "kPa", "161", None),
            ("Tyres and aero", None, "Tyre type", None, "Dry"),
            ("Chassis", None, "ARB setting", None, "4", "3"), ("Chassis", None, "Ride height", "mm", "51.0", "68.0"), ("Chassis", None, "Spring rate", "N/mm", "240", "310"),
            ("Chassis", None, "Camber", "deg", "-3.8", "-2.9"), ("Chassis", None, "Toe-in", "mm", "-1.0", "+1.0"),
            ("Chassis", "Rear", "Wing setting", "degrees", "9.0"), ("Chassis", "Gears and differential", "Diff preload", "Nm", "80"),
            ("Chassis", self.FOLLOW, "Front splitter height", "mm", "50.5"), ("Chassis", self.FOLLOW, "Corner weight", "N", "3200", "3900"),
            ("Chassis", self.FOLLOW, "Weight on the front", "%", "45.0"), ("Chassis", self.FOLLOW, "Cross weight", "%", "50.0"),
            ("Dampers", None, "Low speed compression damping", "clicks", "7", "9")])
        self.assertEqual([(g["name"], g["follows"]) for t in setups.sheet(BASE) for g in t["groups"] if g["follows"]], [(self.FOLLOW, True)])

    def test_what_differs_with_both_sides_as_one(self):
        new = change(BASE, RarbSetting="1", LeftRear__Camber="-2.5 deg", RightRear__Camber="-2.5 deg", CornerWeight="3100 N", FuelLevel="20.0 L")
        same = lambda x: {"a": x, "b": x}
        self.assertEqual(lines(setups.sheet(BASE, new), differ=True), [
            ("Chassis", None, "ARB setting", None, same("4"), {"a": "3", "b": "1"}), ("Chassis", None, "Camber", "deg", same("-3.8"), {"a": "-2.9", "b": "-2.5"}),
            ("Chassis", self.FOLLOW, "Corner weight", "N", {"a": "3200", "b": "3100"}, {"a": "3900", "b": "3100"})])
        self.assertEqual(len(lines(setups.sheet(BASE, new))), len(lines(setups.sheet(BASE))))              # the others are there too
        self.assertEqual(lines(setups.sheet(BASE, BASE), differ=True), [])

    def test_one_side_only(self):
        self.assertEqual(lines(setups.sheet(BASE, change(BASE, LeftFront__Camber="-3.0 deg")), differ=True),
                         [("Chassis", None, "Camber", "deg", {"a": "-3.8", "b": ["-3.0", "-3.8"]}, {"a": "-2.9", "b": "-2.9"})])

    def test_another_cars_names(self):
        self.assertEqual(lines(setups.sheet(BLADES)), [
            ("Tyres and aero", None, "Starting pressure", "kPa", ["159", None], None), ("Chassis", None, "ARB blades", None, "D2-D2", "D3-D3"),
            ("Chassis", None, "Spring perch offset", "mm", "29.00", None), ("Chassis", self.FOLLOW, "Center front splitter height", "mm", "50.0"),
            ("Chassis", self.FOLLOW, "Ride height", "mm", "57.9", None), ("Dampers", None, "Low speed compression damping", "clicks", "6", None)])

    def test_an_option_only_one_has(self):
        less = {k: v for k, v in BASE.items() if "Preload" not in k}
        for x, y, want in ((less, BASE, {"a": None, "b": "80"}), (BASE, less, {"a": "80", "b": None})):
            self.assertEqual(lines(setups.sheet(x, y), differ=True), [("Chassis", "Gears and differential", "Diff preload", "Nm", want)])

    def test_values_as_iracing_writes_them(self):
        for text, want, unit in (("-4.0 deg", "-4.0", "deg"), ("57.0% front", "57.0", "% front"), ("3 (ABS)", "3", None), ("D4-D4", "D4-D4", None), ("18/20", "18/20", None),
                                 ("4.0 mm 42.5 mm", "4.0 mm 42.5 mm", None), ("Low friction", "Low friction", None), ("", "", None)):
            self.assertEqual(lines(setups.sheet({"Chassis/Rear/Thing": text})), [("Chassis", "Rear", "Thing", unit, want)])
        self.assertEqual(lines(setups.sheet({"Chassis/Front/Bar": "3 clicks", "Chassis/Rear/Bar": "0.5 Turns"})), [("Chassis", None, "Bar", None, "3 clicks", "0.5 Turns")])

    def test_nothing_falls_off_the_sheet(self):
        """Whatever names a car has: every value is on it, once, for both setups."""
        rnd = random.Random(7)
        boxes = ["LeftFront", "RightFront", "LeftRear", "RightRear", "Front", "Rear", "FrontBrakes", "RearBrakes", "LeftFrontDamper", "RightFrontDamper", "FrontDampers", "General", ""]
        leaves = ["Camber", "ToeIn", "RearToeIn", "FrontToeIn", "ArbSetting", "RarbSetting", "FarbSetting", "FrontArbSetting", "RideHeight", "CornerWeight", "CrossWeight", "SpringPerchOffset",
                  "AbsSetting", "Tc2Setting", "BrakePressureBias", "Frontal", "Rearing"]
        seen = lambda x: [v for y in x for v in seen(y)] if isinstance(x, (list, tuple)) else [x]
        for _ in range(300):
            paths = ["/".join(x for x in (tab, box, leaf) if x) for tab in ("", "Chassis", "Dampers") for box in boxes for leaf in leaves]
            a, b = ({k: f"{w}{i}" for i, k in enumerate(rnd.sample(paths, 60))} for w in "ab")
            last = setups.wheel({"wheel": dict.fromkeys(setups.WHEEL)}, a, {"wheel": dict.fromkeys(setups.WHEEL)}, b)
            rows = [r for t in setups.sheet(a, b) + ([last] if last else []) for g in t["groups"] for r in g["rows"]]
            for w, values in (("a", a), ("b", b)):
                self.assertEqual(sorted(v for r in rows for k in ("front", "rear", "only") if k in r for v in seen(r[k][w]) if v is not None), sorted(values.values()))

    def test_what_was_on_the_wheel(self):
        on = lambda **k: {"wheel": {**dict.fromkeys(setups.WHEEL), **k}}
        more = {**BASE, "Chassis/InCarAdjustments/Tc2Setting": "3 (TC)"}
        t = setups.wheel(on(bias=[49.0, 49.5], abs=[4, 4], tc=[3, 5]), more)
        self.assertEqual(lines([t]), [("On the wheel, as driven", None, "Brake bias", "%", "49.0–49.5"), ("On the wheel, as driven", None, "ABS", None, "4"),
                                      ("On the wheel, as driven", None, "Traction control", None, "3–5"), ("On the wheel, as driven", None, "TC 2 setting", None, "3")])
        self.assertEqual([r.get("garage") for r in t["groups"][0]["rows"]], [None, None, None, True])               # the last one isn't in the telemetry
        t = setups.wheel(on(bias=[52.25, 52.25], abs=[4, 4]), BASE, on(bias=[50, 50.25], abs=[4, 4]), BASE)
        self.assertEqual(lines([t], differ=True), [("On the wheel, as driven", None, "Brake bias", "%", {"a": "52.25", "b": "50.00–50.25"})])
        self.assertEqual(lines([setups.wheel(on(), BASE)])[0][2:], ("Brake bias", "%", "50.0"))                     # a file without them: the garage's
        self.assertIsNone(setups.wheel(on(), BLADES))


class Page(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub("k", self.tmp.name)
        self.addCleanup(self.hub.close)

    def add(self, *laps):
        for x in laps:
            self.hub.laps.add(x)

    def test_the_setups_driven_here(self):
        soft = change(BASE, RarbSetting="1")
        self.add(*[lap(n, time=40 + n / 10) for n in range(1, 4)], lap(4, time=50.0),                # one slow lap doesn't count for the typical
                 *[lap(n, driver="Jim", time=41.0, name="jims name", start=1797500100, fuel=30.0) for n in (1, 2)],      # the same garage
                 *[lap(n, soft, time=39.9, start=1797600000, bias=49.0) for n in (5, 6)],
                 lap(7, None), lap(8, soft, off_s=3.0), lap(9, soft, incidents=2))
        v = self.hub.setup_view()
        self.assertEqual([(g["label"], g["laps"], [(d["name"], d["laps"], d["typical"]) for d in g["drivers"]]) for g in v["setups"]],
                         [("base (2)", 2, [("Bas", 2, 39.9)]), ("base", 6, [("Bas", 4, 40.2), ("Jim", 2, 41.0)])])
        self.assertEqual((v["unknown"], v["setups"][1]["names"], v["setups"][1]["fuel"]), (1, ["base", "jims name"], [30.0, 60.0]))
        self.assertEqual((v["sel"]["a"], v["sel"]["b"]), tuple(g["id"] for g in v["setups"]))                # the last two
        self.assertEqual([x[2:] for x in lines(v["sheet"], differ=True)], [("ARB setting", None, {"a": "4", "b": "4"}, {"a": "1", "b": "3"}), ("Brake bias", "%", {"a": "49.0", "b": "50.0"})])
        a, b = v["sel"]["a"], v["sel"]["b"]
        self.assertEqual(lines(self.hub.setup_view(a=b, b=a)["sheet"], differ=True)[0][-1], {"a": "3", "b": "1"})
        self.assertEqual([self.hub.setup_view(a=x, b=y)["sel"][k] for x, y, k in ((a, a, "b"), ("nope", a, "a"), (b, None, "b"))], [b, b, a])
        jim = self.hub.setup_view(driver="jim")
        self.assertEqual((jim["sel"]["driver"], [g["laps"] for g in jim["setups"]], jim["sel"]["b"], jim["setups"][0]["label"]), ("Jim", [2], None, "jims name"))
        self.assertEqual(lines(jim["sheet"])[2], ("Chassis", None, "ARB setting", None, "4", "3"))

    def test_one_of_them_alone(self):
        self.add(lap(1), lap(2, change(BASE, RarbSetting="1"), start=1797600000))
        new, old = (g["id"] for g in self.hub.setup_view()["setups"])
        for a, want in ((None, new), (old, old)):
            v = self.hub.setup_view(a=a, b="none")
            self.assertEqual((v["sel"]["a"], v["sel"]["b"], lines(v["sheet"], differ=True)), (want, None, []))
        self.assertEqual(lines(v["sheet"])[2][-2:], ("4", "3"))

    def test_a_lap_deleted_just_now(self):
        """The index still had it: the other setup is shown alone, and never an error."""
        self.add(lap(1), lap(2, change(BASE, RarbSetting="1"), start=1797600000))
        get, gone = self.hub.laps.get, {}
        self.hub.laps.get = lambda i: None if i in gone else get(i)
        v = self.hub.setup_view()
        by = {s["setup_id"]: s["id"] for s in self.hub.laps.list()}
        gone[by[v["sel"]["b"]]] = 1
        w = self.hub.setup_view()
        self.assertEqual((w["sel"]["a"], w["sel"]["b"], lines(w["sheet"])[2][-1]), (v["sel"]["a"], None, "1"))
        gone[by[v["sel"]["a"]]] = 1
        self.assertIsNone(self.hub.setup_view()["sheet"])

    def test_nothing_known(self):
        self.assertEqual((self.hub.setup_view()["sel"], self.hub.setup_view()["setups"]), (None, []))
        self.add(lap(1, None))
        v = self.hub.setup_view()
        self.assertEqual((v["setups"], v["unknown"], v["sheet"]), ([], 1, None))

    def test_over_http(self):
        srv, url = start_server(self.hub)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def call(path, body=None, **headers):
            req = urllib.request.Request(url + path, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"X-Team-Key": "k", "Content-Type": "application/json", **headers})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read() or b"null"), r.headers.get("ETag")
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"null"), None
        self.assertEqual(call("/api/laps", {"lap": lap(1)})[1].get("rig"), True)
        bare = lap(2, None)
        code, answer, _ = call("/api/laps", {"lap": bare})
        self.assertEqual((code, "rig" in answer), (200, False))
        old = call("/api/laps/" + answer["id"])[2]
        meta, rig = {k: v for k, v in bare.items() if k != "ch"}, lap(2)["rig"]
        self.assertEqual(call("/api/laps/rig", {"lap": meta, "rig": rig})[:2], (200, {"id": answer["id"], "new": True, "rig_v": 1}))
        self.assertNotEqual(call("/api/laps/" + answer["id"])[2], old)                  # a browser that has it asks again
        self.assertEqual(call("/api/laps/rig", {"lap": {**meta, "lap": 99}, "rig": rig})[:2], (404, {"error": "no such lap", "no_lap": True}))
        for bad in ({}, {"lap": meta}, {"lap": meta, "rig": {"v": 1}}, {"lap": {"driver": "Bas"}, "rig": rig}, {"lap": 5, "rig": rig}):
            self.assertEqual(call("/api/laps/rig", bad)[0], 400, bad)
        self.assertEqual(call("/api/laps/rig", {"lap": meta, "rig": rig}, **{"X-Team-Key": "wrong"})[0], 401)
        code, v, etag = call("/api/setup?track=testring%20full&car=ferrari296gt3&driver=Bas")
        self.assertEqual((code, v["setups"][0]["laps"], v["sel"]["driver"], v["sheet"][0]["name"]), (200, 2, "Bas", "Tyres and aero"))
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(url + "/api/setup?driver=Bas", headers={"X-Team-Key": "k", "If-None-Match": etag}), timeout=5)
        self.assertEqual(e.exception.code, 304)
        self.assertEqual(call("/api/setup", **{"X-Team-Key": "wrong"})[0], 401)


if __name__ == "__main__":
    unittest.main()
