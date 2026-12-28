"""Tests for the map layers rxd keeps (rxd/maps.py), their API, and the radio
commands. Every "download" comes from a made-up server in this file: nothing
here reaches the network.

    python3 -m unittest discover tests
"""
import contextlib
import gzip
import http.client
import io
import json
import math
import os
import re
import struct
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402,F401  rxd/ on sys.path
import maps  # noqa: E402
import radio  # noqa: E402
import rxd  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0 a picture"
NOW = 1767225600.0          # 2026-01-01
HERE = {"name": "Town", "center": [39.1, -94.58], "km": 2, "layers": ["street"]}


def varint(n):
    out = b""
    while n > 127:
        out, n = out + bytes([n & 127 | 128]), n >> 7
    return out + bytes([n])


def packed(entries):
    """A PMTiles directory of (tile id, run, length, offset)."""
    out, last = varint(len(entries)), 0
    for t, *_ in entries:
        out, last = out + varint(t - last), t
    for k in (1, 2):
        out += b"".join(varint(e[k]) for e in entries)
    return gzip.compress(out + b"".join(varint(e[3] + 1) for e in entries))


def archive(tiles, version="4.1.0", leaves=3):
    """A PMTiles v3 archive of {(z, x, y): bytes}, its directory in leaves."""
    data, entries, at = b"", [], {}
    for i, body in sorted((maps.tile_id(*t), b) for t, b in tiles.items()):
        if body not in at:
            at[body] = len(data)
            data += body
        entries.append((i, 1, len(body), at[body]))
    step = -(-len(entries) // leaves)
    root, under = [], b""
    for k in range(0, len(entries), step):
        leaf = packed(entries[k:k + step])
        root.append((entries[k][0], 0, len(leaf), len(under)))
        under += leaf
    root, meta = packed(root), gzip.compress(json.dumps({"version": version}).encode())
    a = 127 + len(root)
    b = a + len(meta)
    c = b + len(under)
    head = b"PMTiles\x03" + struct.pack("<8Q", 127, len(root), a, len(meta), b, len(under), c,
                                        len(data))
    head += struct.pack("<3Q", 0, 0, 0) + bytes([1, 2, 2, 1, 0, 15])
    return head.ljust(127, b"\0") + root + meta + under + data


class Server:
    """What maps.py's get() would fetch from."""

    def __init__(self, pm=None, day="20260101"):
        self.pm, self.day, self.asked, self.trouble = pm, day, [], None
        self.lock, self.going, self.most = threading.Lock(), 0, 0

    def __call__(self, url, span=None):
        with self.lock:
            self.asked.append((url, span))
            self.going += 1
            self.most = max(self.most, self.going)
        try:
            if self.trouble:
                self.trouble(url)
            if url.startswith("https://build.protomaps.com/"):
                if self.day not in url:
                    raise FileNotFoundError(url)
                return self.pm[span[0]:span[0] + span[1]]
            return JPEG
        finally:
            with self.lock:
                self.going -= 1


def street(doc=HERE, **kw):
    """An archive with a tile of its own for each square of doc but one."""
    bbox = maps.square(*doc["center"], doc["km"])
    every = list(maps.tiles_of(bbox, 5, 15))
    return archive({t: gzip.compress(b"tile %d/%d/%d" % t, mtime=0) for t in every[:-1]}, **kw), every


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = os.path.join(os.path.realpath(tmp.name), "maps")
        self.naps, self.searching = [], False
        self.srv = Server(street()[0])
        self.m = self.make()

    def make(self, **kw):
        m = maps.Maps(self.top, busy=lambda: self.searching, get=self.srv,
                      **{"sleep": self.nap, "today": lambda: NOW, **kw})
        self.addCleanup(self.settle, m)
        return m

    def nap(self, secs):
        self.naps.append(secs)
        time.sleep(0.002)

    def settle(self, m=None):
        m = m or self.m
        end = time.time() + 20
        while m.job and m.job.state in ("running", "paused") and time.time() < end:
            time.sleep(0.005)
        return m.job and m.job.doc()


class Squares(unittest.TestCase):
    def test_tile_ids_are_the_specs(self):
        # from the PMTiles v3 spec's own table
        for t, i in (((0, 0, 0), 0), ((1, 0, 0), 1), ((1, 0, 1), 2), ((1, 1, 1), 3), ((1, 1, 0), 4),
                     ((2, 0, 0), 5), ((12, 3423, 1763), 19078479)):
            self.assertEqual(maps.tile_id(*t), i, t)

    def test_an_area_and_its_tiles(self):
        w, s, e, n = maps.square(39.1, -94.58, 10)
        self.assertAlmostEqual((n - s) * 111.2, 10, 2)
        self.assertTrue(w < -94.58 < e)
        ts = list(maps.tiles_of((w, s, e, n), 7, 12))
        self.assertEqual(len(ts), maps.count_of((w, s, e, n), 7, 12))
        self.assertEqual(len(set(ts)), len(ts))
        self.assertIn((12, *maps.tile_at(39.1, -94.58, 12)), ts)

    def test_bigger_areas_get_less_detail(self):
        self.assertEqual([maps.top_zoom(k, 16) for k in (5, 20, 50, 130)], [16, 15, 14, 13])
        self.assertEqual(maps.top_zoom(5, 15), 15)

    def test_a_rectangle(self):
        w, s, e, n = maps.square(39.1, -94.58, 40, 10)
        self.assertAlmostEqual((n - s) * 111.2, 10, 2)
        self.assertAlmostEqual((e - w) * 111.2 * math.cos(math.radians(39.1)), 40, 2)
        self.assertEqual(maps.square(39.1, -94.58, 10, 10), maps.square(39.1, -94.58, 10))
        # cut down to its middle, never past its own sides
        mw, ms, me, mn = maps.middle((w, s, e, n), 16)
        self.assertEqual((ms, mn), (s, n))
        self.assertAlmostEqual((me - mw) * 111.2 * math.cos(math.radians(39.1)), 16, 1)

    def test_a_large_area_has_its_detail_in_the_middle(self):
        for km, street, raster in ((10, [15], [16]), (40, [14, 15], [14, 15, 16]),
                                   (80, [14, 15], [13, 14, 15, 16]),
                                   (322, [14, 15], [12, 13, 14, 15, 16])):
            box = maps.square(39.1, -94.58, km)
            for layer, want in (("street", street), ("terrain", raster), ("satellite", raster)):
                d = maps.detail_of(box, km, layer)
                self.assertEqual([z for z, _ in d], want, (km, layer))
                self.assertEqual(d[0][1], box)
                for (_, a), (_, b) in zip(d, d[1:]):    # each inside the one before
                    self.assertTrue(a[0] <= b[0] < b[2] <= a[2] and a[1] <= b[1] < b[3] <= a[3])
                ts = list(maps.tiles_in(d))
                self.assertEqual((len(ts), len(set(ts))), (maps.count_in(d),) * 2)

    def test_one_request_for_tiles_side_by_side(self):
        got = maps.batches([(0, 10), (10, 10), (500000, 5), (10, 10)])
        self.assertEqual(got, [((0, 20), [(0, 10), (10, 10)]), ((500000, 5), [(500000, 5)])])


class Preload(Base):
    def test_streets_out_of_a_daily_build(self):
        self.srv = Server(*street()[:1], day="20251230")      # two days old
        self.m = self.make()
        self.m.preload(HERE)
        job = self.settle()
        self.assertEqual((job["state"], job["error"], job["done"]), ("done", None, job["total"]))
        every = [t for t in street()[1] if t[0] >= maps.LOW]
        self.assertEqual(job["total"], len(every))
        for t in every[:-1]:
            self.assertEqual(gzip.decompress(self.m.tile("street", *t)), b"tile %d/%d/%d" % t)
        self.assertIsNone(self.m.tile("street", *every[-1]))    # the archive has none there
        self.assertLess(len(self.srv.asked), 20)                # ranges, joined up
        a, = self.m.status()["areas"]
        self.assertEqual((a["name"], a["layers"], a["complete"]), ("Town", ["street"], True))
        self.assertGreater(a["bytes"], 100)

    def test_pictures_and_a_second_layer_later(self):
        self.m.preload(dict(HERE, layers=["terrain"]))
        self.assertEqual(self.settle()["state"], "done")
        self.assertLessEqual(self.srv.most, maps.WORKERS)
        self.assertTrue(all("basemap.nationalmap.gov" in u for u, _ in self.srv.asked))
        n = len(self.srv.asked)
        self.m.preload(dict(HERE, layers=["terrain", "satellite"]))
        job = self.settle()
        self.assertEqual((job["state"], len(self.srv.asked) - n), ("done", job["total"]))
        again = self.make()                                     # and after a restart
        self.assertEqual(again.status()["areas"][0]["layers"], ["satellite", "terrain"])
        z, (x, y) = 16, maps.tile_at(39.1, -94.58, 16)
        self.assertEqual(again.tile("satellite", z, x, y), JPEG)

    def test_never_openstreetmaps_own_server(self):
        with open(maps.__file__, encoding="utf-8") as fh:
            self.assertNotRegex(fh.read(), r"https?://[a-z.]*openstreetmap")

    def test_retries_with_backoff_then_carries_on_later(self):
        busy = OSError("the map server answered 503")
        busy.code, busy.wait = 503, 7.0
        left = [3]

        def flaky(url):
            if left[0]:
                left[0] -= 1
                raise busy
        self.srv.trouble = flaky
        self.m.preload(HERE)
        self.assertEqual(self.settle()["state"], "done")
        self.assertEqual(self.naps, [7.0, 7.0, 7.0])

        terrain, n = dict(HERE, layers=["terrain"]), [0]

        def dies(url):
            n[0] += 1
            if n[0] > 12:
                raise OSError("no route")
        self.srv.trouble = dies
        self.m.preload(terrain)
        job = self.settle()
        self.assertEqual((job["state"], job["error"]), ("failed", "no route"))
        self.assertFalse(self.make().status()["areas"][0]["complete"])
        had = job["done"]
        self.srv.trouble, self.srv.asked = None, []
        self.m.preload(terrain)
        job = self.settle()
        self.assertEqual(job["state"], "done")
        self.assertEqual(len(self.srv.asked), job["total"] - had)

    def test_a_large_area_from_start_to_finish(self):
        """Its far zooms everywhere, its close ones around the middle, and nothing twice."""
        doc = dict(HERE, km=40, height_km=20, layers=["terrain"])
        self.m.preload(doc)
        job = self.settle()
        self.assertEqual((job["state"], job["done"]), ("done", job["total"]))
        self.assertEqual(len(self.srv.asked), len(set(self.srv.asked)))
        self.assertEqual(len(self.srv.asked), self.m.estimate(doc)["tiles"])
        a, = self.make().status()["areas"]
        zooms = [d["zoom"] for d in a["detail"]["terrain"]]
        self.assertEqual((zooms, a["detail"]["terrain"][0]["bbox"]), ([14, 15, 16], a["bbox"]))
        w, _, _, n = a["bbox"]
        for z, there in ((14, True), (15, False), (16, False)):     # its corner
            self.assertEqual(self.m.tile("terrain", z, *maps.tile_at(n, w, z)) is not None, there, z)
        for z in (14, 15, 16):
            self.assertIsNotNone(self.m.tile("terrain", z, *maps.tile_at(39.1, -94.58, z)))

    def test_200_miles_stays_within_the_limits(self):
        for lat, lon in ((31, -100), (39.1, -94.58), (48.9, -100), (64.8, -150)):
            e = self.m.estimate(dict(HERE, center=[lat, lon], km=321.869, layers=list(maps.LAYERS)))
            pics = e["layers"]["terrain"]["tiles"] + e["layers"]["satellite"]["tiles"]
            self.assertLessEqual(pics, maps.MAX_TILES)
            self.assertLessEqual(e["layers"]["street"]["tiles"], maps.MAX_STREET)
            self.assertLess(e["bytes"], 1e9)
            self.assertGreater(e["seconds"], 60)
        # everything the old limits took is still taken
        for lat in (25, 39, 49, 65, 70):
            self.m.estimate(dict(HERE, center=[lat, -150 if lat > 50 else -100], km=130,
                                 layers=list(maps.LAYERS)))
        with self.assertRaisesRegex(ValueError, "more than"):
            self.m.estimate(dict(HERE, center=[79, 20], km=330))

    def test_stopped_and_kept_then_carried_on_with(self):
        self.srv.trouble = lambda url: time.sleep(0.01)
        doc = dict(HERE, km=4, layers=["terrain"])
        self.m.preload(doc)
        while self.m.job.done < 5:
            time.sleep(0.005)
        with self.assertRaises(ValueError):
            self.m.cancel("yes")
        self.m.cancel(keep=True)
        job = self.settle()
        self.assertEqual((job["state"], job["seconds_left"]), ("cancelled", None))
        self.srv.trouble, had = None, len(self.srv.asked)
        m = self.make()                                         # rxd restarted meanwhile
        a, = m.status()["areas"]
        self.assertFalse(a["complete"])
        # what a client that has only the bbox works out again
        w, s, e, n = a["bbox"]
        lat = (s + n) / 2
        again = {"name": "Town", "center": [round(lat, 6), round((w + e) / 2, 6)],
                 "km": round((e - w) * math.cos(math.radians(lat)) * 111.2, 3),
                 "height_km": round((n - s) * 111.2, 3), "layers": ["terrain"]}
        m.preload(again)
        self.assertEqual(self.settle(m)["state"], "done")
        self.assertEqual(len(self.srv.asked), m.estimate(doc)["tiles"])
        self.assertGreater(len(self.srv.asked), had)
        self.assertTrue(m.status()["areas"][0]["complete"])

    def test_time_left(self):
        j = maps.Job("x", {"street": {"tiles": 100, "seconds": 10}, "terrain": {"tiles": 100, "seconds": 90}})
        self.assertIsNone(j.left())
        j.since -= 20
        j.worked = 10                   # half as fast as thought
        self.assertAlmostEqual(j.left(), 180, delta=2)
        j.set("paused")                 # and a pause isn't time spent
        j.since -= 1000
        self.assertAlmostEqual(j.left(), 180, delta=2)
        j.set("done")
        self.assertIsNone(j.left())

    def test_an_area_from_before(self):
        self.m.preload(HERE)
        self.settle()
        f = os.path.join(self.m.path("Town"), "area.json")
        with open(f) as fh:
            a = json.load(fh)
        del a["layers"]["street"]["detail"], a["height_km"]
        with open(f, "w") as fh:
            json.dump(a, fh)
        b, = self.make().status()["areas"]
        self.assertEqual(b["detail"], {"street": [{"zoom": 15, "bbox": a["bbox"]}]})

    def test_refused_outright_isnt_asked_again(self):
        def no(url):
            e = OSError("the map server answered 403")
            e.code = 403
            raise e
        self.srv.trouble = no
        self.m.preload(HERE)
        self.assertEqual((self.settle()["state"], len(self.srv.asked)), ("failed", 1))

    def test_nothing_is_fetched_during_a_search(self):
        self.searching = True
        with self.assertRaises(maps.Conflict):
            self.m.preload(HERE)
        self.assertEqual(self.srv.asked, [])
        self.searching, hold = False, threading.Event()

        def start_one(url):
            if len(self.srv.asked) == 6:
                self.searching = True
                hold.set()
        self.srv.trouble = start_one
        self.m.preload(dict(HERE, layers=["terrain"]))
        self.assertTrue(hold.wait(10))
        time.sleep(0.1)
        n = len(self.srv.asked)
        self.assertLessEqual(n, 6 + maps.WORKERS)               # those already under way
        time.sleep(0.1)
        self.assertEqual((len(self.srv.asked), self.m.job.state), (n, "paused"))
        self.searching = False
        self.assertEqual(self.settle()["state"], "done")

    def test_cancel_leaves_nothing(self):
        self.srv.trouble = lambda url: time.sleep(0.02)
        self.m.preload(dict(HERE, layers=["terrain"]))
        with self.assertRaises(maps.Conflict):
            self.m.preload(dict(HERE, name="Other"))
        with self.assertRaises(maps.Conflict):
            self.m.delete("Town")
        self.m.cancel()
        self.assertEqual(self.settle()["state"], "cancelled")
        self.assertEqual((self.m.status()["areas"], os.listdir(self.top)), ([], []))
        with self.assertRaises(maps.Conflict):
            self.m.cancel()

    def test_rxd_stopping_keeps_what_there_is(self):
        self.srv.trouble = lambda url: time.sleep(0.01)
        self.m.preload(dict(HERE, layers=["terrain"]))
        while self.m.job.done < 3:
            time.sleep(0.005)
        self.m.close()
        self.assertEqual(self.settle()["state"], "failed")
        self.assertFalse(self.make().status()["areas"][0]["complete"])

    def test_a_tile_that_isnt_one(self):
        self.srv = lambda url, span=None: b"<html>sign in to this hotel's wifi"
        self.m = self.make()
        for layer in ("terrain", "street"):
            self.m.preload(dict(HERE, name=layer, layers=[layer]))
            self.assertEqual(self.settle()["state"], "failed", layer)

    def test_tiles_of_a_new_schema_are_refused(self):
        self.srv = Server(street(version="5.0.0")[0])
        self.m = self.make()
        self.m.preload(HERE)
        self.assertIn("version 5.0.0", self.settle()["error"])

    def test_estimate_fetches_nothing(self):
        e = self.m.estimate(dict(HERE, layers=["street", "satellite"]))
        self.assertEqual(e["tiles"], sum(v["tiles"] for v in e["layers"].values()))
        self.assertGreater(e["bytes"], 100000)
        self.assertEqual((self.srv.asked, self.m.status()["job"], os.path.exists(self.top)),
                         ([], None, False))

    def test_what_is_refused(self):
        for bad in ({"name": ""}, {"name": "a" * 61}, {"name": "a\nb"}, {"name": 5}, {"km": 0.1},
                    {"km": 500}, {"km": True}, {"km": "5"}, {"km": float("nan")}, {"km": 10 ** 400},
                    {"center": [39.1]}, {"center": [91, 0]}, {"center": "39,-94"},
                    {"center": [None, 1]}, {"layers": []}, {"layers": ["default"]},
                    {"layers": ["../x"]}, {"layers": [["street"]]}, {"layers": "street"},
                    {"center": [51.5, -0.1], "layers": ["terrain"]}, {"center": [39, 179.999]},
                    {"km": 331}, {"height_km": 0.1}, {"height_km": 331}, {"height_km": True},
                    {"height_km": None}, {"height_km": "5"}):
            for act in (self.m.estimate, self.m.preload):
                with self.assertRaises(ValueError, msg=bad):
                    act(dict(HERE, **bad))
        self.assertFalse(os.path.exists(self.top))

    def test_room_on_the_disk(self):
        old = maps.shutil.disk_usage
        maps.shutil.disk_usage = lambda p: types.SimpleNamespace(free=200e6)
        self.addCleanup(setattr, maps.shutil, "disk_usage", old)
        with self.assertRaisesRegex(maps.Conflict, "room"):
            self.m.preload(HERE)

    def test_names_are_never_paths(self):
        for name in ("../../etc", "/etc/passwd", "..", "a/b", "été", "Town"):
            self.m.preload(dict(HERE, name=name))
            self.assertEqual(self.settle()["state"], "done", name)
        self.assertEqual(os.listdir(os.path.dirname(self.top)), ["maps"])
        for d in os.listdir(self.top):
            self.assertRegex(d, r"^[0-9a-f]{16}$")
        with self.assertRaisesRegex(maps.Conflict, "somewhere else"):
            self.m.preload(dict(HERE, name="TOWN", km=3))
        self.m.delete("../../etc")
        with self.assertRaises(ValueError):
            self.m.delete("../../etc")
        with self.assertRaises(ValueError):
            self.m.delete(None)
        self.assertEqual(len(self.m.status()["areas"]), 5)

    def test_an_area_file_someone_broke(self):
        self.m.preload(HERE)
        self.settle()
        f = os.path.join(self.m.path("Town"), "area.json")
        for text in ("", "[]", "{}", '{"name": "Elsewhere", "bbox": [1,2,3,4], "layers": {}}'):
            with open(f, "w") as fh:
                fh.write(text)
            self.assertEqual(self.make().status()["areas"], [], text)


LOOK = {"bbox": [-95.0, 38.8, -94.2, 39.4], "zoom": 9}


class Overview(Base):
    """The streets behind the area picker."""

    def setUp(self):
        super().setUp()
        every = maps.tiles_of((-100, 35, -90, 43), 5, 10)
        self.srv = Server(archive({t: gzip.compress(b"tile %d/%d/%d" % t, mtime=0) for t in every}))
        self.m = self.make()

    def test_fetched_once_and_kept(self):
        o = self.m.overview(LOOK)
        want = ["%d/%d/%d" % t for t in maps.tiles_of(LOOK["bbox"], 9, 9)]
        self.assertEqual((o["error"], sorted(o["tiles"])), (None, sorted(want)))
        z, x, y = map(int, want[0].split("/"))
        self.assertEqual(gzip.decompress(self.m.tile("overview", z, x, y)), b"tile " + want[0].encode())
        self.assertIsNone(self.m.tile("street", z, x, y))       # it isn't a layer that's here
        self.assertEqual(self.m.status()["areas"], [])
        self.assertFalse([x for x in self.m.status()["layers"] if x["available"]])
        n = len(self.srv.asked)
        self.assertLessEqual(n, 8)
        self.assertEqual((self.m.overview(LOOK), len(self.srv.asked)), (o, n))
        self.assertEqual(self.make().overview(LOOK), o)         # and after a restart
        self.assertEqual(len(self.srv.asked), n)
        self.m.overview(dict(LOOK, bbox=[-96.0, 38.8, -95.2, 39.4]))
        self.assertLessEqual(len(self.srv.asked), n + 3)        # its directory is remembered
        self.assertLessEqual(self.srv.most, maps.WORKERS)

    def test_where_there_is_nothing(self):
        sea = {"bbox": [-40.0, 30.0, -39.0, 31.0], "zoom": 8}
        self.assertEqual(self.m.overview(sea), {"tiles": [], "error": None})
        n = len(self.srv.asked)
        self.m.overview(sea)
        self.assertEqual(len(self.srv.asked), n)

    def test_without_internet(self):
        self.m.overview(LOOK)

        def down(url):
            raise OSError("can't reach the map server: no route")
        self.srv.trouble = down
        o = self.m.overview(dict(LOOK, bbox=[-95.0, 38.8, -93.0, 39.4]))
        self.assertIn("can't reach", o["error"])
        self.assertTrue(o["tiles"])                             # those from before
        self.assertEqual(self.naps, [])                         # someone is waiting: no retries
        self.srv.trouble = None
        self.assertIsNone(self.m.overview(dict(LOOK, bbox=[-95.0, 38.8, -93.0, 39.4]))["error"])

    def test_never_during_a_search(self):
        self.searching = True
        o = self.m.overview(LOOK)
        self.assertEqual((o["tiles"], self.srv.asked), ([], []))
        self.assertIn("search", o["error"])

    def test_beside_a_download_its_still_four_requests(self):
        self.srv.trouble = lambda url: time.sleep(0.01)
        self.m.preload(dict(HERE, layers=["terrain"]))
        for k in range(4):
            self.m.overview({"bbox": [-99.0 + k, 36.0, -96.0 + k, 40.0], "zoom": 8})
        self.assertEqual(self.settle()["state"], "done")
        self.assertLessEqual(self.srv.most, maps.WORKERS)

    def test_the_oldest_go(self):
        old = maps.OVER_KEEP
        maps.OVER_KEEP = 6
        self.addCleanup(setattr, maps, "OVER_KEEP", old)
        for k in range(4):
            self.m.overview({"bbox": [-99.0 + 2 * k, 38.0, -98.0 + 2 * k, 39.0], "zoom": 9})
        n = sum(len(f) for _, _, f in os.walk(os.path.join(self.top, "overview")))
        self.assertEqual(n, 6)

    def test_what_is_refused(self):
        for bad in ({"bbox": None}, {"bbox": [1, 2, 3]}, {"bbox": [-94, 38, -95, 39]}, {"zoom": 4},
                    {"bbox": ["a", 1, 2, 3]}, {"zoom": 13}, {"zoom": 9.0}, {"zoom": True},
                    {"bbox": [-95, 38, float("nan"), 39]}, {"bbox": [-181, 38, -95, 39]},
                    {"bbox": [-110, 30, -80, 45]}):
            with self.assertRaises(ValueError, msg=bad):
                self.m.overview(dict(LOOK, **bad))
        self.assertEqual(self.srv.asked, [])


class Http(Base):
    def setUp(self):
        super().setUp()
        self.http = rxd.ThreadingHTTPServer(("127.0.0.1", 0), rxd.Api)
        self.root = os.path.join(os.path.dirname(self.top), "default")
        os.makedirs(os.path.join(self.root, "3", "1"))
        with open(os.path.join(self.root, "3", "1", "2.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n old")
        self.http.tile_root = (self.root, [3])
        self.http.maps = self.make(default=lambda: rxd.default_layer(self.http.tile_root))
        self.m = self.http.maps
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def call(self, path, doc=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
        try:        # http.client sends the path as it's given, dots and all
            c.request("GET" if doc is None else "POST", path, headers=headers,
                      body=doc if doc is None or isinstance(doc, bytes) else json.dumps(doc))
            r = c.getresponse()
            return r.status, r.headers, r.read()
        finally:
            c.close()

    def test_the_contract(self):
        code, _, body = self.call("/api/v1/maps")
        doc = json.loads(body)
        self.assertEqual((code, set(doc)), (200, {"layers", "areas", "job"}))
        self.assertEqual([x["id"] for x in doc["layers"]],
                         ["default", "street", "terrain", "satellite"])
        for x in doc["layers"]:
            self.assertEqual(set(x), {"id", "name", "available", "format", "min", "max",
                                      "attribution"})
            self.assertTrue(x["attribution"])
        self.assertEqual([x["available"] for x in doc["layers"]], [True, False, False, False])
        want = dict(HERE, action="preload", layers=["street", "terrain"])
        code, _, body = self.call("/api/v1/maps", dict(want, estimate=True))
        self.assertEqual((code, set(json.loads(body)["estimate"])), (200, {"tiles", "bytes", "seconds", "layers"}))
        code, _, body = self.call("/api/v1/maps", want)
        self.assertEqual((code, json.loads(body)["job"]["name"]), (202, "Town"))
        self.settle()
        doc = json.loads(self.call("/api/v1/maps")[2])
        self.assertEqual(doc["job"]["state"], "done")
        self.assertEqual([x["available"] for x in doc["layers"]], [True, True, True, False])
        self.assertEqual(self.call("/api/v1/maps", {"action": "cancel"})[0], 409)
        code, _, body = self.call("/api/v1/maps", {"action": "delete", "name": "Town"})
        self.assertEqual((code, json.loads(body)["areas"]), (200, []))
        self.assertEqual(self.call("/api/v1/maps", {"action": "delete", "name": "Town"})[0], 400)

    def test_tiles(self):
        self.m.preload(dict(HERE, layers=["street", "terrain"]))
        self.settle()
        asked = len(self.srv.asked)
        t = "%d/%d/%d" % (14, *maps.tile_at(39.1, -94.58, 14))
        code, h, body = self.call("/api/v1/tiles/street/" + t, **{"Accept-Encoding": "gzip, br"})
        self.assertEqual((code, h["Content-Type"], h["Content-Encoding"]),
                         (200, "application/vnd.mapbox-vector-tile", "gzip"))
        for ext in ("", ".mvt"):
            code, h, plain = self.call("/api/v1/tiles/street/" + t + ext)
            self.assertEqual((h["Content-Encoding"], plain), (None, gzip.decompress(body)))
        code, h, body = self.call("/api/v1/tiles/terrain/" + t)
        self.assertEqual((code, h["Content-Type"], body), (200, "image/jpeg", JPEG))
        code, h, body = self.call("/api/v1/tiles/default/3/1/2")
        self.assertEqual((code, h["Content-Type"]), (200, "image/png"))
        # the path that was there before, as it was
        self.assertEqual(self.call("/api/v1/tiles/3/1/2.png")[2], body)
        self.assertTrue(json.loads(self.call("/api/v1/tiles/info.json")[2])["available"])
        for bad in ("satellite/" + t, "street/14/1/1", "street/3/9/9", "street/99/0/0",
                    "nope/3/1/2", "street/../3/1", "default/../../maps", "street/3/1/2/4",
                    "street/3/1/2.exe", "street/%2e%2e/1/2", "street/-1/0/0", "default/3/1/3",
                    "street/3/1"):
            self.assertEqual(self.call("/api/v1/tiles/" + bad)[0], 404, bad)
        self.assertEqual(len(self.srv.asked), asked)    # looking never fetches

    def test_a_look_around(self):
        self.srv.pm = archive({(9, *maps.tile_at(39.1, -94.58, 9)): gzip.compress(b"roads")})
        code, _, body = self.call("/api/v1/maps", dict(LOOK, action="overview"))
        t, = json.loads(body)["overview"]["tiles"]
        code, h, body = self.call("/api/v1/tiles/overview/" + t)
        self.assertEqual((code, h["Content-Type"], body),
                         (200, "application/vnd.mapbox-vector-tile", b"roads"))
        self.assertEqual(self.call("/api/v1/tiles/overview/9/1/1")[0], 404)
        for bad in ({}, dict(LOOK, zoom=3), dict(LOOK, name="x")):
            self.assertEqual(self.call("/api/v1/maps", dict(bad, action="overview"))[0], 400)

    def test_bad_requests(self):
        for bad in (b"{", b"[]", {}, {"action": "x"}, {"action": ["preload"]}, b" " * 70000,
                    {"action": "cancel", "name": "x"}, {"action": "cancel", "keep": 1},
                    {"action": "delete"},
                    {"action": "preload"}, dict(HERE, action="preload", url="http://x"),
                    dict(HERE, action="preload", estimate=1), dict(HERE, action="preload", km=1e9)):
            self.assertEqual(self.call("/api/v1/maps", bad)[0], 400, str(bad)[:40])
        self.assertEqual(self.srv.asked, [])
        self.searching = True
        self.assertEqual(self.call("/api/v1/maps", dict(HERE, action="preload"))[0], 409)
        del self.http.maps
        self.assertEqual(self.call("/api/v1/maps")[0], 503)
        self.assertEqual(self.call("/api/v1/maps", {"action": "cancel"})[0], 503)
        self.assertEqual(self.call("/api/v1/tiles/street/3/1/2")[0], 404)

    # ----------------------------------------------------- radio maps, radio find

    def radio(self, *argv):
        old = radio.RXD_URL, radio.time.sleep
        radio.RXD_URL = "http://127.0.0.1:%d" % self.http.server_port
        out, err = io.StringIO(), io.StringIO()
        try:
            radio.time.sleep = lambda s, nap=old[1]: nap(0.01)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                {"maps": radio.maps_cmd, "find": radio.find_cmd}[argv[0]](list(argv[1:]))
            return 0, out.getvalue()
        except SystemExit as e:
            return e.code, err.getvalue()
        finally:
            radio.RXD_URL, radio.time.sleep = old

    def test_radio_maps(self):
        self.assertIn("No map areas yet", self.radio("maps")[1])
        add = ["maps", "add", "Town", "--center", "39.1,-94.58", "--km", "2", "--layers", "terrain"]
        self.assertRegex(self.radio(*add, "--estimate")[1], r"^Town: \d+ tiles, about \d+ MB\n$")
        self.assertEqual(self.srv.asked, [])
        code, out = self.radio(*add)
        self.assertEqual((code, out.splitlines()[-1]), (0, "downloaded Town"))
        self.assertIn("Town ", self.radio("maps", "list")[1])
        self.assertEqual(self.radio("maps", "remove", "Town"), (0, "removed Town\n"))
        for bad in (["maps", "remove", "Town"], ["maps", "nope"], ["maps", "add", "x"],
                    ["maps", "cancel"], ["maps", "add", "x", "--center", "here", "--km", "2"],
                    ["maps", "add", "x", "--center=-95,400", "--miles", "2"],
                    ["maps", "add", "x", "--center", "-95,400", "--miles", "2"]):
            self.assertTrue(self.radio(*bad)[0], bad)

    def test_radio_find(self):
        doc = {"state": "idle", "hz": 146520000, "mode": "fm"}
        said = []

        class Finder:
            def status(self):
                return doc

            def __getattr__(self, name):
                return lambda *a: said.append(name)

            def export(self, kind):
                return "application/gpx+xml", "find.gpx", "<gpx/>"
        self.http.rx = types.SimpleNamespace(find=Finder())
        self.assertIn("146.5200 MHz fm", self.radio("find")[1])
        doc = dict(doc, state="running", elapsed_s=600, distance_m=1609.344, readings=40,
                   target_on_air=True, signal={"db": -42.1, "trend": "rising", "clipped": False},
                   problems=["no GPS fix"],
                   area={"km2": 5.17998, "vague": False, "distance_m": 100, "bearing_deg": 91})
        out = self.radio("find", "start")[1]
        for s in ("10 min, 1.0 mi covered", "-42.1 dB, rising", "2 square miles",
                  "330 ft to the east", "! no GPS fix"):
            self.assertIn(s, out)
        self.assertTrue(said)
        f = os.path.join(os.path.dirname(self.top), "walk.gpx")
        self.assertEqual(self.radio("find", "export", f)[0], 0)
        with open(f) as fh:
            self.assertEqual(fh.read(), "<gpx/>")
        self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)
        for bad in (["x"], ["export"], ["export", "a.exe"], ["start", "now"]):
            self.assertTrue(self.radio("find", *bad)[0], bad)

    def test_the_words_are_radios_own(self):
        self.assertIn("find", radio.BUILTINS)
        self.assertIn("maps", radio.BUILTINS)
        with open(os.path.join(_paths.ROOT, "completions", "radio")) as fh:
            self.assertTrue(re.search(r"help find maps", fh.read()))


if __name__ == "__main__":
    unittest.main()
