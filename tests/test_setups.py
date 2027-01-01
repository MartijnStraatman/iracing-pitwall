"""The Setup pages (experimental): the setup read from an .ibt (ibtcar.py), what makes two laps' setups the
same, what differs between two (setups.py), and the page's endpoint. Every setup here is made up."""
import json
import os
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


class Differences(unittest.TestCase):
    def changed(self, a, b):
        return [(r["where"], r["what"], r["a"], r["b"]) for r in setups.diff(a, b)["changed"]]

    def test_only_what_differs_in_words_with_both_sides_as_one(self):
        new = change(BASE, RarbSetting="1", LeftRear__Camber="-2.5 deg", RightRear__Camber="-2.5 deg", CornerWeight="3100 N", FuelLevel="20.0 L")
        self.assertEqual(self.changed(BASE, new), [("Rear, both sides", "Camber", "-2.9 deg", "-2.5 deg"), ("Rear", "Rear ARB setting", "3", "1")])
        d = setups.diff(BASE, new)
        self.assertTrue(all(r["what"] == "Corner weight" for r in d["follows"]) and d["follows"])
        self.assertEqual(self.changed(BASE, change(BASE, LeftFront__Camber="-3.0 deg")), [("Left front", "Camber", "-3.8 deg", "-3.0 deg")])
        self.assertEqual((setups.diff(BASE, BASE)["changed"], setups.diff(BASE, new)["same"]), ([], setups.diff(BASE, BASE)["same"] - 2))

    def test_another_cars_names(self):
        words = {(r["where"], r["what"]): r["kind"] for r in setups.options(BLADES)}
        self.assertEqual(words, {("Left front", "Starting pressure"): "set", ("Front brakes", "Front ARB blades"): "set", ("Front brakes", "Center front splitter height"): "follows",
                                 ("Front, both sides", "Ride height"): "follows", ("Front, both sides", "Spring perch offset"): "set", ("Rear", "Rear ARB blades"): "set",
                                 ("Front damper, both sides", "Low speed compression damping"): "set"})

    def test_an_option_only_one_has(self):
        less = {k: v for k, v in BASE.items() if "Preload" not in k}
        self.assertEqual(self.changed(less, BASE), [("Gears differential", "Diff preload", None, "80 Nm")])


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
        self.assertEqual([(r["what"], r["a"], r["b"]) for r in v["diff"]["changed"]], [("Rear ARB setting", "1", "3")])
        self.assertEqual(v["diff"]["wheel"][0], {"what": "Brake bias", "a": [49.0, 49.0], "b": [50.0, 50.0]})
        a, b = v["sel"]["a"], v["sel"]["b"]
        self.assertEqual(self.hub.setup_view(a=b, b=a)["diff"]["changed"][0]["a"], "3")
        self.assertEqual([self.hub.setup_view(a=x, b=y)["sel"][k] for x, y, k in ((a, a, "b"), ("nope", a, "a"), (b, None, "b"))], [b, b, a])
        jim = self.hub.setup_view(driver="jim")
        self.assertEqual((jim["sel"]["driver"], [g["laps"] for g in jim["setups"]], jim["diff"], jim["setups"][0]["label"]), ("Jim", [2], None, "jims name"))
        self.assertTrue(jim["garage"])

    def test_nothing_known(self):
        self.assertEqual((self.hub.setup_view()["sel"], self.hub.setup_view()["setups"]), (None, []))
        self.add(lap(1, None))
        v = self.hub.setup_view()
        self.assertEqual((v["setups"], v["unknown"], v["diff"], v["garage"]), ([], 1, None, None))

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
        self.assertEqual((code, v["setups"][0]["laps"], v["sel"]["driver"]), (200, 2, "Bas"))
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(url + "/api/setup?driver=Bas", headers={"X-Team-Key": "k", "If-None-Match": etag}), timeout=5)
        self.assertEqual(e.exception.code, 304)
        self.assertEqual(call("/api/setup", **{"X-Team-Key": "wrong"})[0], 401)


if __name__ == "__main__":
    unittest.main()
