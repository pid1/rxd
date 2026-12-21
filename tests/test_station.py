"""Tests for the station file (rxd/station.py, docs/station.md) and how rxd
and radio use it: missing, partial and full files, bad values, and the
environment overriding the call and grid.

    python3 -m unittest discover tests
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402  rxd/ and clients/tui/ on sys.path
import station  # noqa: E402
import rxd  # noqa: E402
from test_radio import load_radio  # noqa: E402

FULL = {
    "call": "ka1pid", "grid": "en52LK",
    "sdr": {"serial": "57818712"},
    "upconverter": {"name": "Ham It Up", "hz": 125000000, "below_hz": 30000000, "switch": True},
    "sink": "Built-in Audio",
    "profiles": {"dcara": {"description": "DCARA", "frequency": 146920000, "demod": "FM"}},
}
JS8 = {"frequency": 7078000.0, "offset": "auto", "demod": "USB", "rtl": {"gain": 4}}


class StationEnv(unittest.TestCase):
    """Each test gets its own station file (or none) and no RXD_CALL/RXD_GRID."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rxd-station-")
        self.path = os.path.join(self.dir, "station.json")
        self.saved = {k: os.environ.get(k) for k in ("RXD_STATION", "RXD_CALL", "RXD_GRID")}
        os.environ["RXD_STATION"] = self.path
        os.environ.pop("RXD_CALL", None)
        os.environ.pop("RXD_GRID", None)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        rxd._station.update(key=None, st=None)

    def write(self, doc):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(doc if isinstance(doc, str) else json.dumps(doc))
        # a rewrite within one mtime tick must still be read
        rxd._station.update(key=None, st=None)


class Loading(StationEnv):
    def test_missing_is_the_generic_station(self):
        st = station.load()
        self.assertEqual((st.call, st.grid, st.serial, st.upconverter, st.sink, st.profiles),
                         (None, None, "", None, None, {}))
        self.assertEqual((st.upconverter_hz, st.upconvert_below_hz, st.manual_switch),
                         (0.0, 0.0, False))
        self.assertIsNone(st.source)
        self.assertEqual(st.problems, [])

    def test_full(self):
        self.write(FULL)
        st = station.load()
        self.assertEqual((st.call, st.grid, st.serial, st.sink),
                         ("KA1PID", "EN52lk", "57818712", "Built-in Audio"))
        self.assertEqual(st.upconverter, {"name": "Ham It Up", "hz": 125e6,
                                          "below_hz": 30e6, "switch": True})
        self.assertTrue(st.manual_switch)
        self.assertEqual(st.profiles["dcara"]["frequency"], 146920000.0)
        self.assertEqual(st.problems, [])
        self.assertEqual(st.source, self.path)

    def test_partial(self):
        self.write({"call": "KA1PID", "upconverter": {}})
        st = station.load()
        self.assertEqual((st.call, st.grid, st.serial, st.sink), ("KA1PID", None, "", None))
        # an empty upconverter is the common 125 MHz kind, with a switch
        self.assertEqual(st.upconverter, {"name": "upconverter", "hz": 125e6,
                                          "below_hz": 30e6, "switch": True})
        self.write({"upconverter": {"hz": 120e6, "switch": False, "name": "SpyVerter"}})
        st = station.load()
        self.assertEqual((st.upconverter_hz, st.manual_switch, st.upconverter_name),
                         (120e6, False, "SpyVerter"))
        self.write({"upconverter": None, "sdr": {"serial": 12345}})
        st = station.load()
        self.assertEqual((st.upconverter, st.serial), (None, "12345"))

    def test_bad_values_fall_back_and_say_why(self):
        self.write({"call": 7, "grid": "nowhere", "sdr": {"serial": []},
                    "upconverter": {"hz": "lots", "switch": "yes"}, "sink": 3,
                    "profiles": {"bad name": {}, "nofreq": {"demod": "FM"},
                                 "odd": {"frequency": 1e6, "demod": "CW"}, "ok": {"frequency": 1e6}}})
        st = station.load()
        self.assertEqual((st.call, st.grid, st.serial, st.sink), (None, None, "", None))
        self.assertEqual(st.upconverter_hz, 125e6)   # the bad hz is dropped, not the converter
        self.assertTrue(st.manual_switch)
        self.assertEqual(list(st.profiles), ["ok"])
        self.assertEqual(st.profiles["ok"], {"frequency": 1e6, "description": "ok", "demod": "USB"})
        for word in ("call", "grid", "sdr.serial", "upconverter.hz", "upconverter.switch", "sink",
                     "'bad name'", "nofreq", "odd"):
            self.assertTrue(any(word in p for p in st.problems), (word, st.problems))

    def test_unreadable_is_generic_with_a_problem(self):
        self.write("{not json")
        st = station.load()
        self.assertIsNone(st.call)
        self.assertEqual(st.source, self.path)
        self.assertIn("can't read", st.problems[0])
        self.write("[1, 2]")
        self.assertIn("JSON object", station.load().problems[0])

    def test_environment_wins_for_call_and_grid(self):
        self.write(FULL)
        os.environ["RXD_CALL"], os.environ["RXD_GRID"] = "w1aw", "fn31pr"
        self.assertEqual(station.load().identity(), ("W1AW", "FN31pr"))
        os.environ["RXD_GRID"] = "bad"
        self.assertEqual(station.load().identity(), ("W1AW", None))


class InRxd(StationEnv):
    def test_no_station_never_upconverts(self):
        s = rxd.Settings(dict(JS8))
        self.assertEqual(s.snapshot()["upconverter"], 0.0)
        self.assertEqual(s.serial, "")
        self.assertIsNone(s.sink)
        doc = rxd.station_status()
        self.assertIsNone(doc["upconverter"])
        self.assertIn("no callsign or grid: set call and grid in " + self.path, doc["missing"])

    def test_station_supplies_the_hardware(self):
        self.write(FULL)
        s = rxd.Settings(dict(JS8))
        self.assertEqual(s.snapshot()["upconverter"], 125e6)
        self.assertEqual(s.serial, "57818712")
        self.assertIsNone(s.sink)  # "Built-in Audio" is the default sink
        self.assertEqual(rxd.station_id(), ("KA1PID", "EN52lk"))
        doc = rxd.station_status()
        self.assertNotIn("missing", doc)
        self.assertEqual(doc["upconverter"]["name"], "Ham It Up")
        # the profile's own values win over the station's
        p = dict(JS8, upconverter_hz=120e6, rtl={"serial": "1"}, sink="other")
        s = rxd.Settings(p)
        self.assertEqual((s.snapshot()["upconverter"], s.serial, s.sink), (120e6, "1", "other"))

    def test_station_is_read_again_when_it_changes(self):
        self.write({"call": "KA1PID", "grid": "EN52lk"})
        self.assertEqual(rxd.station_id(), ("KA1PID", "EN52lk"))
        self.write({"call": "W1AW", "grid": "FN31pr"})
        self.assertEqual(rxd.station_id(), ("W1AW", "FN31pr"))


class FakeLib:
    """librtlsdr, as far as opening a dongle goes: .serials are plugged in."""

    class Fn:
        def __init__(self, fn):
            self.fn = fn

        def __call__(self, *a):
            return self.fn(*a)

    def __init__(self, serials, later=()):
        self.serials, self.later, self.opened, self.looks = list(serials), list(later), None, 0

    def count(self):
        self.looks += 1
        if self.looks > 2 and self.later:   # slow to enumerate
            self.serials += self.later
            self.later = []
        return len(self.serials)

    def strings(self, i, _maker, _product, serial):
        serial.value = self.serials[i].encode()
        return 0

    def open(self, _dev, i):
        self.opened = self.serials[i]
        return 0

    def __getattr__(self, name):
        fn = {"rtlsdr_get_device_count": self.count,
              "rtlsdr_get_device_usb_strings": self.strings,
              "rtlsdr_open": self.open}.get(name, lambda *a: 0)
        self.__dict__[name] = FakeLib.Fn(fn)
        return self.__dict__[name]


class Fallback(StationEnv):
    """sdr.fallback_serial: the dongle to use when the usual one is missing."""
    DOC = dict(FULL, sdr={"serial": "57818712", "fallback_serial": "25120901"})

    def setUp(self):
        super().setUp()
        self.addCleanup(rxd.use_fallback, False)

    def open(self, serials, *args, later=()):
        lib = FakeLib(serials, later)
        with unittest.mock.patch.object(rxd.ctypes, "CDLL", lambda _p: lib), \
                unittest.mock.patch.object(rxd.ctypes.util, "find_library", lambda _n: "x"), \
                unittest.mock.patch.object(rxd.RtlSource, "FALLBACK_WAIT_S", 1.0), \
                unittest.mock.patch.object(rxd.time, "sleep", lambda _s: None):
            src = rxd.RtlSource(*args)
        self.assertEqual(lib.opened, src.serial or serials[0])
        return src

    def test_the_station_file(self):
        self.write(self.DOC)
        self.assertEqual(rxd.station().fallback_serial, "25120901")
        self.write(FULL)
        self.assertEqual(rxd.station().fallback_serial, "")
        self.write(dict(FULL, sdr={"serial": "1", "fallback_serial": []}))
        self.assertIn("sdr.fallback_serial must be a string", rxd.station().problems)

    def test_the_usual_dongle_wins_when_it_is_there(self):
        src = self.open(["25120901", "57818712"], "57818712", "25120901")
        self.assertEqual((src.serial, src.fallback), ("57818712", False))
        self.assertIsNone(rxd.sdr_status(src, 7e6)["reason"])

    def test_the_usual_dongle_slow_to_enumerate(self):
        src = self.open(["25120901"], "57818712", "25120901", later=["57818712"])
        self.assertEqual((src.serial, src.fallback), ("57818712", False))

    def test_the_fallback_when_it_is_missing(self):
        src = self.open(["9", "25120901"], "57818712", "25120901")
        self.assertEqual((src.serial, src.wanted, src.fallback), ("25120901", "57818712", True))
        doc = rxd.sdr_status(src, 93.3e6)
        self.assertEqual((doc["serial"], doc["wanted"], doc["fallback"]),
                         ("25120901", "57818712", True))
        self.assertIn("SN 57818712 isn't plugged in", doc["reason"])
        self.assertNotIn("Can't hear", doc["reason"])
        self.assertIn("Can't hear 7.078 MHz", rxd.sdr_status(src, 7.078e6)["reason"])

    def test_neither_or_no_fallback_stops_and_says_which(self):
        with self.assertRaises(SystemExit) as cm:
            self.open(["9"], "57818712", "25120901")
        self.assertIn("57818712 is not plugged in, nor is the fallback, SN 25120901", str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            self.open(["25120901"], "57818712")
        self.assertEqual(str(cm.exception), "rxd: dongle SN 57818712 is not plugged in")

    def test_on_the_fallback_there_is_no_upconverter(self):
        self.write(self.DOC)
        s = rxd.Settings(dict(JS8))
        self.assertEqual(s.snapshot()["upconverter"], 125e6)
        rxd.use_fallback()
        s.apply_profile(dict(JS8, upconverter_hz=120e6))   # the profile's own too
        self.assertEqual(s.snapshot()["upconverter"], 0.0)
        self.assertIsNone(rxd.station_status()["upconverter"])
        self.assertIsNone(rxd.switch_position())
        self.write(dict(self.DOC, grid="EM12"))   # still so when the file changes
        self.assertIsNone(rxd.station().upconverter)


class Streaming(unittest.TestCase):
    """RtlSource's stream against a librtlsdr that streams from its own thread."""

    class Lib(FakeLib):
        def __init__(self):
            super().__init__(["1"])
            self.cancel, self.runs, self.dead = threading.Event(), 0, False

        def __getattr__(self, name):
            fn = {"rtlsdr_read_async": self.run, "rtlsdr_cancel_async": self.stop}.get(name)
            if fn is None:
                return super().__getattr__(name)
            self.__dict__[name] = FakeLib.Fn(fn)
            return self.__dict__[name]

        def run(self, _dev, cb, *_a):
            self.runs += 1
            self.cancel.clear()
            while not self.cancel.wait(0.01) and not self.dead:
                cb(self.buf, len(self.buf), None)
            return -5 if self.dead else 0

        def stop(self, _dev):
            self.cancel.set()
            return 0

    def source(self):
        lib = self.Lib()
        lib.buf = (rxd.ctypes.c_ubyte * 1024)()
        with unittest.mock.patch.object(rxd.ctypes, "CDLL", lambda _p: lib), \
                unittest.mock.patch.object(rxd.ctypes.util, "find_library", lambda _n: "x"):
            src = rxd.RtlSource("1")
        src.dev = 1   # opened
        src.set_rate(1488375)
        self.addCleanup(src.close)
        return src, lib

    def test_a_rate_change_does_not_fail_the_read_waiting(self):
        src, lib = self.source()
        got = []

        def read():
            try:
                got.append(len(src.read_raw(100000)))   # about 2 s of the fake's bytes
            except Exception as e:  # noqa: BLE001
                got.append(e)
        t = threading.Thread(target=read, daemon=True)
        t.start()
        time.sleep(0.2)
        src.set_rate(240000)
        t.join(10)
        self.assertEqual(got, [200000])
        self.assertEqual(lib.runs, 2)

    def test_a_dongle_that_dies_still_fails_the_read(self):
        src, lib = self.source()
        src.read_raw(512)
        lib.dead = True
        with self.assertRaises(IOError):
            src.read_raw(10 ** 6)


class InRadio(StationEnv):
    def radio(self):
        home = tempfile.mkdtemp(dir=self.dir)
        return load_radio(home)

    def test_generic_radio(self):
        r = self.radio()
        p = r.PROFILES["js8"]
        self.assertNotIn("serial", p["rtl"])
        self.assertNotIn("sink", p)
        self.assertFalse(r.upconverting(p))
        self.assertIn("direct", r.summary("js8", p))
        self.assertNotIn("dcara", r.PROFILES)
        self.assertIn("vhf", r.PROFILES)

    def test_radio_reads_the_station_file(self):
        self.write(FULL)
        r = self.radio()
        p = r.PROFILES["js8"]
        self.assertEqual(p["rtl"]["serial"], "57818712")
        self.assertEqual(p["sink"], "Built-in Audio")
        self.assertTrue(r.upconverting(p))
        self.assertFalse(r.upconverting(r.PROFILES["vhf"]))
        self.assertIn("Ham It Up upconvert", r.summary("js8", p))
        d = r.PROFILES["dcara"]
        self.assertEqual((d["frequency"], d["demod"], d["offset"], d["sink"], d["rtl"]["serial"]),
                         (146920000.0, "FM", "auto", "Built-in Audio", "57818712"))

    def test_no_switch_no_flip_message(self):
        self.write(dict(FULL, upconverter={"name": "Auto-switching upconverter", "switch": False}))
        r = self.radio()
        self.assertFalse(r.STATION.manual_switch)
        self.assertIn("Auto-switching upconverter upconvert", r.summary("js8", r.PROFILES["js8"]))

    def test_extensions_on_path(self):
        self.write(FULL)
        r = self.radio()
        bindir = os.path.join(self.dir, "bin")
        os.makedirs(bindir)
        for name, mode in (("radio-mesh", 0o755), ("radio-notexec", 0o644), ("radio-Bad", 0o755)):
            with open(os.path.join(bindir, name), "w") as fh:
                fh.write("#!/bin/sh\n")
            os.chmod(os.path.join(bindir, name), mode)
        old = os.environ["PATH"]
        os.environ["PATH"] = bindir  # only ours: the box has real radio-* commands
        try:
            self.assertEqual(list(r.extensions()), ["mesh"])
            ran = []
            r.os.execv = lambda path, argv: ran.append(argv)
            try:
                r.run_extension("mesh", ["dm", "W1AW", "hi"], focus=False)
                self.assertEqual(ran[-1][1:], ["--no-focus", "dm", "W1AW", "hi"])
                self.assertFalse(r.run_extension("js8", [], True))   # a profile wins
                self.assertFalse(r.run_extension("help", [], True))  # so does a builtin
                self.assertFalse(r.run_extension("nothing", [], True))
            finally:
                r.os.execv = os.execv
            out = io.StringIO()
            saved = sys.argv
            sys.argv = ["radio", "--names"]
            try:
                with contextlib.redirect_stdout(out):
                    r.main()
            finally:
                sys.argv = saved
            self.assertIn("mesh", out.getvalue().split())
        finally:
            os.environ["PATH"] = old


class SwitchPosition(unittest.TestCase):
    """The upconverter switch's confirmed position, kept per boot (station.py)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rxd-switch-")
        self.path = os.path.join(self.dir, "state", "switch.json")
        self.boot_file = os.path.join(self.dir, "boot_id")
        for k, v in (("RXD_SWITCH", self.path), ("RXD_BOOT_ID", self.boot_file)):
            self.addCleanup(os.environ.__setitem__, k, os.environ[k])
            os.environ[k] = v
        self.boot("6f1c2d3e-0000-4000-8000-000000000001")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def boot(self, bid):
        with open(self.boot_file, "w") as fh:
            fh.write(bid + "\n")

    def test_unknown_until_confirmed(self):
        self.assertEqual(station.read_switch(),
                         {"position": "unknown", "confirmed_at": None, "why": "not confirmed yet"})

    def test_confirm_keeps_it_with_the_time_and_the_boot(self):
        got = station.confirm_switch("bypass", now=1794146520.0)
        self.assertEqual(got, {"position": "bypass", "confirmed_at": 1794146520.0, "why": None})
        with open(self.path) as fh:
            doc = json.load(fh)
        self.assertEqual(doc, {"position": "bypass", "confirmed_at": 1794146520.0,
                               "boot_id": "6f1c2d3e-0000-4000-8000-000000000001"})
        self.assertEqual(station.read_switch()["position"], "bypass")   # a restart reads it
        station.confirm_switch("upconvert")
        self.assertEqual(station.read_switch()["position"], "upconvert")
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["switch.json"])  # no tmp left
        with self.assertRaises(ValueError):
            station.confirm_switch("unknown")
        self.assertEqual(station.read_switch()["position"], "upconvert")

    def test_a_new_boot_forgets_it(self):
        station.confirm_switch("upconvert")
        self.boot("6f1c2d3e-0000-4000-8000-000000000002")
        got = station.read_switch()
        self.assertEqual((got["position"], got["confirmed_at"]), ("unknown", None))
        self.assertEqual(got["why"], "the machine has started up since it was confirmed")
        station.confirm_switch("bypass")                                # confirmed again
        self.assertEqual(station.read_switch()["position"], "bypass")

    def test_no_boot_id_keeps_it(self):
        os.remove(self.boot_file)                                        # not Linux
        self.assertIsNone(station.boot_id())
        station.confirm_switch("bypass")
        self.assertEqual(station.read_switch()["position"], "bypass")

    def test_bad_files_are_unknown(self):
        os.makedirs(os.path.dirname(self.path))
        for text in ("not json", "[]", '{"position": "sideways", "confirmed_at": 1}',
                     '{"position": "bypass"}', '{"position": "bypass", "confirmed_at": true}'):
            with open(self.path, "w") as fh:
                fh.write(text)
            got = station.read_switch()
            self.assertEqual(got["position"], "unknown", text)
            self.assertTrue(got["why"], text)

    def test_words(self):
        self.assertEqual((station.side(True), station.side(False)), ("upconvert", "bypass"))
        self.assertEqual([station.side_word(p) for p in ("upconvert", "bypass", "unknown")],
                         ["UPCONVERT", "BYPASS", "not confirmed"])


if __name__ == "__main__":
    unittest.main()
