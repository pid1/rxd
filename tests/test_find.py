"""Tests for a search (rxd/find.py's Finder): joining readings to fixes, the
log on disk, resuming, the track, and /api/v1/find.

    python3 -m unittest discover tests
"""
import json
import math
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402,F401  rxd/ and clients/tui/ on sys.path
import find  # noqa: E402
import location as L  # noqa: E402
import rxd  # noqa: E402

LAT, LON = 44.5, -91.25          # nowhere in particular
NORTH = 1 / find.EARTH_DEG       # degrees per metre
EAST = NORTH / math.cos(math.radians(LAT))
T0 = 1793967600.0                # 2026-11-06 12:20:00 UTC
PROFILE = {"frequency": 146520000, "demod": "FM", "demod_settings": {"bandwidth": 12500}}


class FakeRx:
    """What the Finder asks of a Receiver."""

    def __init__(self, name="vhf"):
        self.t = T0
        self.s = rxd.Settings(json.loads(json.dumps(PROFILE)), name)
        self.measuring = []
        self.bands = None

    def wall(self):
        return self.t

    def measure(self, on):
        self.measuring.append(on)


class FakeLocation:
    def __init__(self):
        self.on_fix = None
        self.state = {"state": "fix", "reason": "GPS fix"}

    def watch(self, f):
        self.on_fix = f
        return True

    def gps_status(self):
        return self.state


class FakeEstimator:
    error = None

    def __init__(self):
        self.asked = []
        self.area = None

    def ready(self):
        return True

    def ask(self, doc, then):
        self.asked.append(doc)
        then({"area": self.area})

    def close(self):
        pass


def area(km2, lat, lon, agree=0.95):
    r = math.sqrt(km2 * 1e6) / 2
    ring = [[lon + a * r * EAST, lat + b * r * NORTH]
            for a, b in ((-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1))]
    return {"km2": km2, "center": [lat, lon], "agree": agree, "outline": [ring], "core": [ring]}


class Walk(unittest.TestCase):
    """A Finder fed ten readings and one fix a second, by hand."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.top = os.path.join(d.name, "find")
        self.rx, self.loc, self.est = FakeRx(), FakeLocation(), FakeEstimator()
        self.f = self.finder()
        self.addCleanup(lambda: self.f.search and self.f.search.close())
        self.x = self.y = 0.0

    def finder(self):
        return find.Finder(self.rx, self.loc, top=self.top, estimator=self.est)

    def go(self, secs, vx=0.0, vy=0.0, db=-60.0, on=True, fixes=True, clipped=False, acc=3.0,
           speed=True, f=None):
        """secs seconds of moving at (vx, vy) m/s."""
        f = f or self.f
        snap = self.rx.s.snapshot()
        for _ in range(int(round(secs * 10))):
            self.rx.t = round(self.rx.t + 0.1, 3)
            self.x += vx / 10
            self.y += vy / 10
            t = self.rx.t
            if fixes and abs(t - round(t)) < 0.01 and self.loc.on_fix:
                v = math.hypot(vx, vy)
                self.loc.on_fix(L.Fix(round(t), LAT + self.y * NORTH, LON + self.x * EAST, acc,
                                      v if speed else None,
                                      math.degrees(math.atan2(vx, vy)) % 360 if speed else None,
                                      0.3 if speed else None))
            f.reading(find.Reading(t - 0.05, db if db is not None else -60.0, on, clipped), snap)
            f.tick()

    def lines(self):
        with open(self.f.search.path, encoding="utf-8") as fh:
            return [json.loads(x) for x in fh if x.strip()]


class Places(Walk):
    def test_idle(self):
        st = self.f.status()
        self.assertEqual((st["state"], st["id"], st["hz"], st["mode"], st["area"], st["problems"]),
                         ("idle", None, 146520000, "FM", None, []))
        self.assertEqual(self.f.track(0), {"id": None, "seq": 0, "points": []})
        for a in ("stop", "discard", "resume"):
            self.assertRaises(find.Conflict, self.f.act, a)
        self.assertRaises(ValueError, self.f.act, "explode")
        self.assertIsNone(self.loc.on_fix)          # no precise fix while nothing runs

    def test_readings_are_placed_between_two_fixes(self):
        self.f.act("start")
        self.go(10, vx=30)      # a car
        pts = self.f.search.points
        self.assertGreater(len(pts), 20)
        for p in pts:
            x = (p.lon - LON) / EAST
            self.assertLess(abs(x - 30 * (p.t - T0)), 0.2)     # where it was heard
            self.assertEqual(p.db, -60.0)
        steps = [b.lon - a.lon for a, b in zip(pts, pts[1:])]
        self.assertLess(max(steps) / EAST, 15)
        st = self.f.status()
        self.assertEqual(st["state"], "running")
        self.assertLess(abs(st["distance_m"] - 30 * 8.5), 30)
        self.assertEqual(st["heading"], {"deg": 90.0, "source": "gps"})
        self.assertEqual(st["position"]["time"], "2026-11-06T12:20:10Z")

    def test_standing_still_adds_no_evidence(self):
        self.f.act("start")
        self.go(60, vy=1.4)
        n, d = len(self.f.search.evidence), self.f.search.distance
        self.assertGreater(n, 8)
        self.go(600)
        self.assertLessEqual(len(self.f.search.evidence), n + 1)
        self.assertLess(self.f.search.distance - d, 12)
        self.assertGreater(self.f.search.readings, 6000)
        self.assertLess(len(self.f.search.points), 120)       # nor fills the track
        self.assertIsNone(self.f.status()["heading"])

    def test_off_the_air_is_kept_out(self):
        self.f.act("start")
        self.go(20, vy=1.4, db=-60)
        self.go(20, vy=1.4, db=-118, on=False)
        st = self.f.status()
        self.assertIs(st["target_on_air"], False)
        self.assertIsNone(st["signal"])
        self.go(20, vy=1.4, db=-60)
        self.assertIs(self.f.status()["target_on_air"], True)
        self.assertTrue(all(abs(r[2] / r[3] + 60) < 1e-6 for r in self.f.search.evidence))
        self.assertIn(None, [p.db for p in self.f.search.points])    # the track shows you were there
        self.assertEqual({p.db for p in self.f.search.points}, {None, -60.0})

    def test_the_first_and_last_block_of_a_transmission_dont_count(self):
        self.f.act("start")
        self.go(3, on=False, db=-118)
        self.go(0.1, db=-75)           # the carrier came up partway through this one
        self.go(3, db=-60)
        self.go(0.1, db=-72)
        self.go(6, on=False, db=-118)
        self.go(12, on=False, db=-118)
        self.assertEqual({p.db for p in self.f.search.points} - {None}, {-60.0})

    def test_no_fix_no_place(self):
        self.f.act("start")
        self.go(5, vy=1.4)
        n = self.f.search.readings
        self.loc.state = {"state": "no fix", "reason": "GPS has no fix"}
        self.go(30, vy=1.4, fixes=False)
        self.assertLess(self.f.search.readings - n, 25)
        st = self.f.status()
        self.assertIsNone(st["position"])
        self.assertIsNone(st["heading"])
        self.assertIn("GPS has no fix", " ".join(st["problems"]))
        self.go(5, vy=1.4)
        self.assertEqual(self.f.status()["problems"], [])
        # nothing was placed in the gap by drawing a line across it
        ts = [p.t for p in self.f.search.points]
        self.assertGreater(max(b - a for a, b in zip(ts, ts[1:])), 25)

    def test_clipped_readings_are_bounds_and_kept_apart(self):
        self.f.act("start")
        self.go(12, vy=1.4, db=-30)
        self.go(12, vy=1.4, db=-10, clipped=True)
        self.assertTrue(self.f.status()["signal"]["clipped"])
        kinds = {r[4]: r[2] / r[3] for r in self.f.search.evidence}
        self.assertAlmostEqual(kinds[0], -30)
        self.assertGreater(kinds[1], -20)

    def test_tuned_away_takes_no_readings(self):
        self.f.act("start")
        self.go(5, vy=1.4)
        n = self.f.search.readings
        self.rx.s.update(freq=162550000)
        self.go(5, vy=1.4)
        self.assertLess(self.f.search.readings - n, 15)
        self.assertIn("162.5500 MHz", " ".join(self.f.status()["problems"]))
        self.f.act("resume")        # and this goes back to it
        self.assertEqual(self.rx.s.snapshot()["dial"], 146520000)

    def test_heading_needs_real_motion(self):
        h = find.Heading()
        fix = lambda t, v, c, acc=0.3: h.fix(L.Fix(t, LAT, LON, 3, v, c, acc))  # noqa: E731
        for t in range(5):
            fix(t, 0.3, t * 80)                   # a stationary receiver's noise
            self.assertIsNone(h.now(t))
        for t in range(5, 10):
            fix(t, 1.4, 358 + 4 * (t % 2))        # walking north, across 360
        self.assertLess(min(h.now(9), 360 - h.now(9)), 3)
        fix(10, 0.6, 0)                           # slower: kept
        self.assertIsNotNone(h.now(10))
        self.assertIsNone(h.now(13))              # never a stale one
        fix(14, 0.2, 0)
        self.assertIsNone(h.now(14))
        for t in range(20, 25):
            fix(t, 0.6, 0)                        # the same pace doesn't start it
        self.assertIsNone(h.now(24))
        for t in range(30, 35):
            fix(t, 1.4, 90, acc=2.0)              # fast enough, course unknown
        self.assertIsNone(h.now(34))

    def test_heading_from_positions_alone(self):
        self.f.act("start")
        self.go(10, vx=-1.5, speed=False)
        self.assertAlmostEqual(self.f.status()["heading"]["deg"], 270, 0)

    def test_trend(self):
        self.f.act("start")
        for k in range(30):
            self.go(1, vy=1.4, db=-70 + k)
        self.assertEqual(self.f.status()["signal"]["trend"], "rising")
        self.go(20, vy=1.4, db=-40)
        self.assertEqual(self.f.status()["signal"]["trend"], "steady")
        for k in range(15):
            self.go(1, vy=1.4, db=-40 - k)
        self.assertEqual(self.f.status()["signal"]["trend"], "falling")

    def test_area(self):
        self.f.act("start")
        lat, lon = LAT + 1000 * NORTH, LON + 1000 * EAST
        self.est.area = area(2.0, lat, lon, agree=0.5)
        self.go(70, vy=1.0)
        a = self.f.status()["area"]
        self.assertTrue(a["vague"])
        self.est.area = area(0.25, lat, lon)
        self.go(5)
        a = self.f.status()["area"]
        self.assertFalse(a["vague"])
        self.assertEqual((a["km2"], a["previous_km2"], a["confidence"]), (0.25, 2.0, 0.9))
        self.assertLess(abs(a["bearing_deg"] - math.degrees(math.atan2(1000, 930))), 1)
        self.assertLess(abs(a["distance_m"] - math.hypot(1000, 930)), 8)
        self.assertEqual(a["outline"][0][0], a["outline"][0][-1])

    def test_band_plan_goes_manual(self):
        self.rx.bands = types.SimpleNamespace(conf={"plan": "auto"}, configure=mock.Mock())
        self.f.act("start")
        self.rx.bands.configure.assert_called_once_with({"plan": "manual"})


class OnDisk(Walk):
    def test_stop_resume_discard(self):
        self.f.act("start")
        self.assertRaises(find.Conflict, self.f.act, "start")
        self.go(20, vy=1.4)
        self.f.act("stop")
        self.assertIsNone(self.loc.on_fix)
        self.assertEqual(self.rx.measuring, [True, False])
        st = self.f.status()
        self.assertEqual((st["state"], st["resumable"]), ("stopped", True))
        self.assertAlmostEqual(st["elapsed_s"], 20, 0)
        self.assertTrue(st["position"] is st["heading"] is st["signal"] is None)
        self.rx.t += 3600
        self.x += 5000                 # driven somewhere with the search stopped
        self.f.act("resume")
        self.go(20, vy=1.4)
        st = self.f.status()
        self.assertAlmostEqual(st["elapsed_s"], 40, 0)
        self.assertLess(st["distance_m"], 60)       # that drive isn't part of it
        path = self.f.search.path
        self.f.act("discard")
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.f.status()["state"], "idle")
        self.assertEqual(self.rx.measuring, [True, False, True, False])
        self.assertEqual(self.finder().status()["state"], "idle")

    def test_private_files(self):
        self.f.act("start")
        self.assertEqual(os.stat(self.f.search.path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.top).st_mode & 0o777, 0o700)

    def test_carries_on_after_a_crash(self):
        self.f.act("start")
        self.go(30, vy=1.4)
        before = self.f.search
        with open(before.path, "a", encoding="utf-8") as fh:
            fh.write('[99,44.5,-91.2')         # the power went in the middle of a line
        self.rx = FakeRx()
        self.rx.t = T0 + 630
        self.rx.s.update(freq=162550000)       # rxd came back on the profile's saved tuning
        again = self.finder()
        self.assertTrue(again.recover())
        self.assertEqual(self.rx.s.snapshot()["dial"], 146520000)
        self.assertEqual(self.rx.measuring, [True])
        self.assertEqual(again.search.points, before.points)
        self.assertEqual(again.search.evidence, before.evidence)
        self.go(10, vy=1.4, f=again)
        self.assertEqual(again.status()["id"], before.id)
        self.assertLess(abs(again.status()["elapsed_s"] - 40), 3)      # not the ten minutes off
        third = self.finder()
        self.assertEqual([p.seq for p in third.search.points],
                         list(range(1, len(again.search.points) + 1)))

    def test_doesnt_hijack_another_profile_or_another_day(self):
        self.f.act("start")
        self.go(10, vy=1.4)
        for name, later in (("js8", 60), ("vhf", 13 * 3600)):
            self.rx = FakeRx(name)
            self.rx.t = T0 + later
            f = self.finder()
            self.assertFalse(f.recover())
            self.assertEqual((f.status()["state"], f.status()["resumable"]), ("stopped", True))
            # and put it back as it was, for the next one
            with open(f.search.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"run": T0}) + "\n")

    def test_rubbish_on_disk(self):
        os.makedirs(self.top)
        for text in ("../../etc/passwd\n", "20261106T122000Z\n", ""):
            with open(os.path.join(self.top, "current"), "w") as fh:
                fh.write(text)
            self.assertEqual(self.finder().status()["state"], "idle")
        with open(os.path.join(self.top, "20261106T122000Z.jsonl"), "w") as fh:
            fh.write('{"v":1}\n')
        with open(os.path.join(self.top, "current"), "w") as fh:
            fh.write("20261106T122000Z")
        self.assertEqual(self.finder().status()["state"], "idle")

    def test_a_full_disk_is_said_and_the_search_goes_on(self):
        self.f.act("start")
        self.f.search.fh.close()
        self.f.search.fh = mock.Mock(write=mock.Mock(side_effect=OSError(28, "No space left")),
                                       fileno=mock.Mock(side_effect=OSError(28, "No space left")))
        self.go(10, vy=1.4)
        self.assertIn("No space left", " ".join(self.f.status()["problems"]))
        self.assertGreater(self.f.search.readings, 50)

    def test_track_catches_up_in_pieces(self):
        self.f.act("start")
        self.go(60, vy=3)
        self.f.TRACK_MAX = 7
        got, after = [], 0
        while True:
            doc = self.f.track(after)
            if not doc["points"]:
                break
            self.assertLessEqual(len(doc["points"]), 7)
            got += doc["points"]
            after = doc["seq"]
        self.assertEqual([p[0] for p in got], list(range(1, self.f.status()["seq"] + 1)))
        self.assertEqual(len(got[0]), 5)
        self.assertEqual(self.f.track(10 ** 9)["points"], [])
        self.assertEqual(self.f.track(-5)["points"][0][0], 1)

    def test_exports(self):
        self.assertRaises(find.Conflict, self.f.export, "gpx")
        self.f.act("start")
        self.est.area = area(0.5, LAT, LON)
        self.go(30, vy=1.4)
        self.go(10, vy=1.4, on=False)
        ctype, name, text = self.f.export("geojson")
        doc = json.loads(text)
        kinds = [x["properties"]["kind"] for x in doc["features"]]
        self.assertEqual(kinds[:4], ["track", "likely area", "likely area", "likely position"])
        self.assertEqual(kinds.count("reading"), len(self.f.search.points))
        self.assertEqual(doc["features"][1]["geometry"]["type"], "MultiPolygon")
        root = ET.fromstring(self.f.export("gpx")[2])
        self.assertEqual(len(root.findall(".//{*}trkpt")), len(self.f.search.points))

    def test_holes_go_in_their_polygon(self):
        sq = lambda x, r, way: [[x + a * r, b * r] for a, b in  # noqa: E731
                                ((-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1))[::way]]
        out = find.polygons([sq(0, 3, 1), sq(10, 3, 1), sq(10, 1, -1)])
        self.assertEqual([len(p) for p in out], [1, 2])


class Http(Walk):
    def setUp(self):
        super().setUp()
        self.http = rxd.ThreadingHTTPServer(("127.0.0.1", 0), rxd.Api)
        self.http.rx = types.SimpleNamespace(find=self.f)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def call(self, path, doc=None):
        data = doc if doc is None or isinstance(doc, bytes) else json.dumps(doc).encode()
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.http.server_port, path), data)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_the_contract(self):
        keys = {"state", "id", "hz", "mode", "started", "elapsed_s", "distance_m", "readings",
                "seq", "target_on_air", "position", "heading", "signal", "area", "problems"}
        code, _, body = self.call("/api/v1/find")
        self.assertEqual(code, 200)
        self.assertLessEqual(keys, set(json.loads(body)))
        self.assertEqual(self.call("/api/v1/find", {"action": "start"})[0], 200)
        self.assertEqual(self.call("/api/v1/find", {"action": "start"})[0], 409)
        self.go(30, vy=1.4)
        doc = json.loads(self.call("/api/v1/find")[2])
        self.assertLessEqual(keys, set(doc))
        track = json.loads(self.call("/api/v1/find/track?after=2")[2])
        self.assertEqual((track["id"], track["seq"], track["points"][0][0]), (doc["id"], doc["seq"], 3))
        code, headers, body = self.call("/api/v1/find/export?format=gpx")
        self.assertEqual((code, headers["Content-Type"]), (200, "application/gpx+xml"))
        self.assertIn('filename="find-%s.gpx"' % doc["id"], headers["Content-Disposition"])
        self.assertEqual(self.call("/api/v1/find", {"action": "stop"})[0], 200)
        self.assertEqual(self.call("/api/v1/find", {"action": "discard"})[0], 200)
        self.assertEqual(self.call("/api/v1/find/export")[0], 409)

    def test_bad_requests_change_nothing(self):
        for bad in (b"{", b"[]", {"action": "x"}, {}, {"action": "start", "path": "/etc"},
                    {"action": ["start"]}, b" " * 70000):
            self.assertEqual(self.call("/api/v1/find", bad)[0], 400, bad[:20] if isinstance(
                bad, bytes) else bad)
        self.assertEqual(self.call("/api/v1/find/track?after=x")[0], 400)
        self.assertEqual(self.call("/api/v1/find/export?format=exe")[0], 400)
        self.assertEqual(self.f.status()["state"], "idle")
        self.http.rx.find = None
        self.assertEqual(self.call("/api/v1/find")[0], 503)
        self.assertEqual(self.call("/api/v1/find", {"action": "start"})[0], 503)


class Worker(unittest.TestCase):
    """The real process."""

    def ask(self, est, doc):
        got = []
        est.ask(doc, got.append)
        end = time.time() + 60
        while est.busy and time.time() < end:
            time.sleep(0.01)
        return got

    def test_it_answers_and_comes_back_after_dying(self):
        est = find.Estimator()
        self.addCleanup(est.close)
        pts = [[LAT + y * NORTH, LON + x * EAST, -30 * math.log10(math.hypot(x - 600, y - 80)), 0]
               for x, y in [(k * 20, 0) for k in range(50)] + [(1000, k * 20) for k in range(50)] +
               [(1000 - k * 20, 1000) for k in range(50)]]
        doc = {"lat0": LAT, "lon0": LON, "here": pts[-1][:2], "points": pts}
        a = self.ask(est, doc)[0]["area"]
        self.assertLess(find.metres(*a["center"], LAT + 80 * NORTH, LON + 600 * EAST), 100)
        self.assertEqual(self.ask(est, {"nonsense": 1}), [])
        self.assertIn("KeyError", est.error)
        est.proc.kill()
        est.proc.wait()
        self.assertEqual(len(self.ask(est, doc)), 1)
        self.assertIsNone(est.error)


if __name__ == "__main__":
    unittest.main()
