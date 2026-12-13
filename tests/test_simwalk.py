"""Tests for the simulated search (rxd/simwalk.py), and with it the whole
chain: samples and fixes in, through the receiver, the search, its log and the
estimator's own process, to an area that holds the transmitter.

    python3 -m unittest discover tests
"""
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402  rxd/ on sys.path
import find  # noqa: E402
import location  # noqa: E402
import rxd  # noqa: E402
import simwalk  # noqa: E402
from test_rxd import Capture  # noqa: E402

FM = {"frequency": 146520000, "demod": "FM", "demod_settings": {"bandwidth": 12500}}


def inside(rings, lon, lat):
    """Even-odd, as a client fills them."""
    odd = False
    for ring in rings:
        for (x0, y0), (x1, y1) in zip(ring, ring[1:]):
            if (y0 > lat) != (y1 > lat) and lon < x0 + (lat - y0) / (y1 - y0) * (x1 - x0):
                odd = not odd
    return odd


class Parts(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(simwalk.parse("synth:walk"), {"way": "walk"})
        self.assertEqual(simwalk.parse("synth:drive,seed=3,pace=0.5"),
                         {"way": "drive", "seed": 3, "pace": 0.5})
        for bad in ("synth:run", "synth:walk,seed=x", "synth:walk,seed=-1", "synth:walk,pace=",
                    "synth:walk,speed=2", "synth:walk,", "synth:walk,pace=1=2"):
            with self.assertRaises(ValueError, msg=bad):
                simwalk.parse(bad)

    def source(self, **kw):
        s = simwalk.SimWalk(146.52e6, pace=0, **kw)
        s.configure(24000, 0, False)
        s.set_center(146.52e6)
        return s

    def test_it_walks_only_during_a_search_at_a_walk(self):
        s, got = self.source(), []
        s.gps.on_fix = got.append
        for _ in range(100):
            s.read(2400)
        self.assertEqual((s.x, s.y), (0.0, 0.0))
        s.set_brief(True)
        for _ in range(3000):
            s.read(2400)
        self.assertGreater(math.hypot(s.x, s.y), 50)
        self.assertIn(len(got), (309, 310, 311))    # a fix a second
        steps = [find.metres(a.lat, a.lon, b.lat, b.lon) for a, b in zip(got[20:], got[21:])]
        self.assertLess(max(steps), 5)
        self.assertAlmostEqual(s.wall() - got[-1].t, 0, delta=1.2)
        self.assertEqual(location.maidenhead(*s.place()), s.gps.live()[0])

    def test_the_same_seed_is_the_same_walk(self):
        a, b, c = (self.source(seed=k) for k in (1, 1, 2))
        self.assertEqual((a.tx, a.ty), (b.tx, b.ty))
        self.assertNotEqual((a.tx, a.ty), (c.tx, c.ty))

    def test_a_synthetic_grid_is_never_saved(self):
        with tempfile.TemporaryDirectory() as d:
            saved = location.SavedGrid(os.path.join(d, "grid.json"))
            loc = location.Location(lambda: None, saved)
            loc.attach(self.source().gps)
            self.assertEqual(loc.grid()[1], "gps")
            self.assertEqual(loc.status()["gps"]["state"], "fix")
            self.assertEqual(os.listdir(d), [])


class WholeChain(unittest.TestCase):
    def wait(self, cond, secs):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return
            time.sleep(0.02)
        self.fail("timed out")

    def search(self, way, minutes, seed):
        """The status and the source after a search that long, stopped. It
        starts closer than simwalk does, to be over sooner."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        s = rxd.Settings(json.loads(json.dumps(FM)))
        src = simwalk.SimWalk(s.dial, way=way, seed=seed, pace=0)
        src.x, src.y = 0.7 * src.tx, 0.7 * src.ty
        rx = rxd.Receiver(s, src, Capture())
        loc = location.Location(lambda: None, location.SavedGrid(os.path.join(tmp.name, "g")))
        loc.attach(src.gps)
        rx.find = find.Finder(rx, loc, top=os.path.join(tmp.name, "find"))
        rx.start()
        rx.find.start()
        try:
            rx.find.act("start")
            t0 = src.t
            self.wait(lambda: src.t - t0 > minutes * 60 or rx.error, 240)
            self.assertIsNone(rx.error)
            going = rx.find.status()
            rx.find.act("stop")
            self.wait(lambda: rx.find.asked == (rx.find.search.id, rx.find.search.readings, False)
                      and rx.find.estimator.ready(), 60)
            return going, rx.find.status(), src
        finally:
            rx.find.close()
            rx.close()

    def test_the_final_area_holds_the_transmitter(self):
        for way, minutes, seed, size in (("walk", 20, 1, 0.5), ("walk", 20, 2, 0.5),
                                         ("drive", 20, 1, 40.0)):
            with mock.patch.object(simwalk, "NEAR", (400.0, 200.0, 90.0, 30.0)):
                going, st, src = self.search(way, minutes, seed)
            said = json.dumps({k: v for k, v in st.items() if k != "area"})
            self.assertEqual(going["state"], "running")
            self.assertIsNotNone(going["position"], said)
            self.assertIsNotNone(st["area"], said)
            lat, lon = src.place(src.tx, src.ty)
            self.assertTrue(inside(st["area"]["outline"], lon, lat), (way, st["area"]["km2"], said))
            self.assertLess(st["area"]["km2"], size)
            self.assertGreater(st["distance_m"], 1000)
            self.assertEqual(st["problems"], [], said)


class CommandLine(unittest.TestCase):
    def test_rxd_runs_one_over_http(self):
        with tempfile.TemporaryDirectory() as d:
            prof = os.path.join(d, "demo.json")
            with open(prof, "w") as fh:
                json.dump(FM, fh)
            with socket.socket() as k:      # a port nobody is using
                k.bind(("127.0.0.1", 0))
                port = k.getsockname()[1]
            env = dict(os.environ, RXD_FIND=os.path.join(d, "find"), HOME=d)
            with open(os.path.join(d, "log"), "w+") as log:
                p = subprocess.Popen(
                    [sys.executable, os.path.join(_paths.RXD, "rxd.py"), prof, "--iq",
                     "synth:walk,seed=3,pace=0", "--audio", "null", "--http", "127.0.0.1:%d" % port],
                    stdout=log, stderr=subprocess.STDOUT, env=env)
                try:
                    end = time.time() + 30
                    while "simulated walk: the transmitter is at" not in self.text(log):
                        self.assertIsNone(p.poll(), self.text(log))
                        self.assertLess(time.time(), end, self.text(log))
                        time.sleep(0.05)
                    url = "http://127.0.0.1:%d/api/v1/find" % port
                    st = None
                    while st is None or st["position"] is None or st["readings"] < 50:
                        self.assertLess(time.time(), end, (st, self.text(log)))
                        try:
                            with urllib.request.urlopen(url, b'{"action": "start"}' if st is None
                                                        else None, timeout=5) as r:
                                st = json.load(r)
                        except OSError:         # not listening yet
                            pass
                        time.sleep(0.05)
                    self.assertEqual((st["state"], st["hz"]), ("running", 146520000))
                    self.assertEqual(os.listdir(os.path.join(d, "find-synth")).count("current"), 1)
                    self.assertFalse(os.path.exists(os.path.join(d, "find")))
                finally:
                    p.terminate()
                    p.wait(timeout=30)

    @staticmethod
    def text(fh):
        fh.seek(0)
        return fh.read()


if __name__ == "__main__":
    unittest.main()
