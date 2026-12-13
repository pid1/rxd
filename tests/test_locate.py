"""Tests for the likely area (rxd/locate.py): that it holds the target as
often as it says, over simulated terrain, and its geometry.

    python3 -m unittest discover tests

Run this file itself for the full coverage table and a timing:

    python3 tests/test_locate.py --coverage 40
"""
import math
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402,F401  rxd/ and clients/tui/ on sys.path
import numpy as np  # noqa: E402
import locate  # noqa: E402

# name -> (terrain cell m, correlation m, map cells, step m, leg m before the target counts as near,
#          target's distance, path-loss exponents)
WORLDS = {
    "walk": (10.0, 40.0, 512, 5.0, 45.0, (1000, 2500), (2.4, 3.6)),
    "walk, long hills": (10.0, 120.0, 512, 5.0, 45.0, (1000, 2500), (2.4, 3.6)),
    "drive": (100.0, 200.0, 600, 50.0, 450.0, (10000, 25000), (2.2, 3.6)),
    "drive, long hills": (100.0, 600.0, 600, 50.0, 450.0, (10000, 25000), (2.2, 3.6)),
}


def terrain(rng, n, cell, corr, sd):
    """What hills and houses do to the strength, dB: a random field whose
    neighbours agree over about corr metres."""
    f = np.fft.fftfreq(n, cell)
    k = np.hypot(*np.meshgrid(f, f))
    z = np.fft.ifft2(np.fft.fft2(rng.normal(size=(n, n))) * (1 + (2 * np.pi * k * corr) ** 2)
                     ** -0.75).real
    return z / z.std() * sd


def search(world, seed, sd, legs=(2, 5, 10, 15, 20, 25)):
    """Walk or drive blocks of 40 steps, toward the target two times in three,
    and estimate after some of them: [(error m, km2, held)]."""
    cell, corr, n, step, near, away, exps = WORLDS[world]
    rng = np.random.default_rng(seed)
    field, span = terrain(rng, n, cell, corr, sd), n * cell
    e, th = rng.uniform(*exps), rng.uniform(0, 2 * np.pi)
    fox = np.array([span / 2, span / 2]) + rng.uniform(-span / 10, span / 10, 2)
    pos = fox + rng.uniform(*away) * np.array([np.sin(th), np.cos(th)])
    pos = np.clip(pos, step, span - step)
    ways = [np.array(w, float) for w in ((1, 0), (-1, 0), (0, 1), (0, -1))]
    drift, last, pts, out = np.zeros(2), np.zeros(2), [], []
    for leg in range(1, max(legs) + 1):
        opts = [w for w in ways if not np.array_equal(w, -last)]
        good = [w for w in opts if w @ (fox - pos) > near] or opts
        use = good if rng.random() < 0.67 else opts
        last = use[rng.integers(len(use))]
        for _ in range(40):
            pos = np.clip(pos + last * step, step, span - step)
            drift = 0.95 * drift + rng.normal(0, 0.6, 2)          # the GPS wanders
            d = max(3.0, math.hypot(*(pos - fox)))
            pts.append((*(pos + drift), -20 - 10 * e * math.log10(d) +
                        field[int(pos[1] // cell), int(pos[0] // cell)] + rng.normal(0, 1), 0))
        if leg in legs:
            a = locate.estimate(pts, pos)
            out.append((math.hypot(a["center"][0] - fox[0], a["center"][1] - fox[1]), a["km2"],
                        locate.inside(a["outline"], *fox)))
    return out


def ring_of(fn, n=400):
    t = np.linspace(0, 1, n)
    return np.array([fn(x) for x in t])


def readings(xy, fox, n=3.0, sd=3.0, seed=1):
    d = np.maximum(np.hypot(xy[:, 0] - fox[0], xy[:, 1] - fox[1]), 3)
    noise = np.random.default_rng(seed).normal(0, sd, len(xy))
    return np.column_stack([xy, -20 - 10 * n * np.log10(d) + noise, np.zeros(len(xy))])


class Coverage(unittest.TestCase):
    """The area is the promise: nine times in ten the target is in it."""

    def test_it_holds_the_target(self):
        for world in WORLDS:
            held = [h for seed in range(8) for sd in (4.0, 8.0)
                    for _, _, h in search(world, seed, sd, legs=(5, 10, 18, 25))]
            self.assertGreaterEqual(np.mean(held), 0.9, world)

    def test_it_closes_in(self):
        for world, far, close in (("walk", 100, 0.3), ("drive", 500, 30)):
            km2 = np.array([[k for _, k, _ in search(world, s, 4.0, legs=(5, 25))]
                            for s in range(6)])
            self.assertGreater(np.median(km2[:, 0]), far, world)
            self.assertLess(np.median(km2[:, 1]), close, world)


class Evidence(unittest.TestCase):
    LOOP = ring_of(lambda t: (600 * math.cos(6 * t), 500 * math.sin(6 * t) * (1 + t)))

    def test_too_little_says_nothing(self):
        self.assertIsNone(locate.estimate(np.zeros((0, 4))))
        self.assertIsNone(locate.estimate(readings(self.LOOP[:10], (300, 0))))

    def test_standing_still_changes_nothing(self):
        p = readings(self.LOOP, (900, 300))
        rng = np.random.default_rng(4)
        spot = np.tile(p[-1], (5000, 1))
        spot[:, 2] += rng.normal(0, 0.001, 5000)
        a, b = locate.estimate(p), locate.estimate(np.vstack([p, spot]))
        self.assertLess(abs(math.log(b["km2"] / a["km2"])), 0.15)

    def test_a_far_target_isnt_forced_nearby(self):
        for fox in ((40000.0, 0.0), (0.0, -40000.0)):
            a = locate.estimate(readings(self.LOOP * 2, fox, sd=2.0))
            self.assertTrue(locate.inside(a["outline"], *fox))
            self.assertGreater(a["km2"], 1000)
        # Farther than a walk can tell: the area can leave it out, but mustn't
        # close in on somewhere else.
        a = locate.estimate(readings(self.LOOP * 2, (0.0, -70000.0), sd=2.0))
        self.assertGreater(a["km2"], 5000)

    def test_contradiction_makes_it_grow(self):
        fox = (250.0, 150.0)
        p = readings(self.LOOP, fox, sd=2.0)
        small = locate.estimate(p)["km2"]
        # then the same, 1.8 km on, as if it were there instead
        more = readings(self.LOOP + (1800, 0), (fox[0] + 1800, fox[1]), sd=2.0, seed=2)
        self.assertGreater(locate.estimate(np.vstack([p, more]))["km2"], 3 * small)

    def test_a_straight_line_leaves_both_sides(self):
        line = np.column_stack([np.linspace(0, 3000, 600), np.zeros(600)])
        a = locate.estimate(readings(line, (1500, 250), sd=1.5), (3000, 0))
        self.assertTrue(locate.inside(a["outline"], 1500, 250))
        self.assertTrue(locate.inside(a["outline"], 1500, -250))
        self.assertFalse(locate.inside(a["outline"], 1500, 0))

    def test_clipped_readings_are_at_least_that_strong(self):
        # Past the target, where everything within 120 m overloads at -62.
        line = np.column_stack([np.linspace(0, 1500, 400), 60 * np.sin(np.linspace(0, 9, 400))])
        fox = (1000.0, 40.0)
        p = readings(line, fox, sd=2.0)
        hard = np.hypot(*(p[:, :2] - fox).T) < 120
        cut = p.copy()
        cut[hard, 2], cut[hard, 3] = -82.0, 1
        self.assertGreater(p[hard, 2].min(), -90)
        a = locate.estimate(cut)
        self.assertTrue(locate.inside(a["outline"], *fox))
        self.assertLess(math.hypot(a["center"][0] - fox[0], a["center"][1] - fox[1]), 150)
        # taken at face value, the flat top would say it's less near than it is
        plain = cut.copy()
        plain[:, 3] = 0
        self.assertLess(a["km2"], locate.estimate(plain)["km2"])

    def test_nothing_but_clipped_says_nothing(self):
        p = readings(self.LOOP, (0, 0))
        p[:, 3] = 1
        self.assertIsNone(locate.estimate(p))

    def test_degrees(self):
        p = readings(self.LOOP, (250.0, 150.0), sd=2.0)
        lat, lon = locate.unplane(p[:, 0], p[:, 1], 44.5, -91.25)
        a = locate.answer({"lat0": 44.5, "lon0": -91.25, "here": [44.5, -91.25],
                           "points": np.column_stack([lat, lon, p[:, 2:]]).tolist()})["area"]
        flat, flon = locate.unplane(250.0, 150.0, 44.5, -91.25)
        self.assertTrue(locate.inside(a["outline"], flon, flat))
        cx, cy = locate.plane(*a["center"], 44.5, -91.25)
        same = locate.estimate(p, (0, 0))["center"]
        self.assertLess(math.hypot(cx - same[0], cy - same[1]), 5)
        self.assertTrue(0 <= a["agree"] <= 1)


class Sharpness(unittest.TestCase):
    """A likely spot metres wide and a small chance of somewhere far off, at
    once: neither may blur the other."""

    def test_past_the_door_and_away(self):
        rng = np.random.default_rng(3)
        x = np.arange(-540, 400, 5.0)
        xy = np.column_stack([x, np.full(len(x), 11.0)])
        for keep in range(60, len(x), 12):
            p = readings(xy[:keep], (0.0, 0.0))
            p[:, 2] += rng.normal(0, 4, keep)
            a = locate.estimate(p)
            self.assertGreater(a["km2"], 0.0005)
            for name in ("outline", "core"):
                self.assertTrue(a[name], (keep, name))
            drawn = sum(locate.ring_area(r) for r in a["outline"]) / 1e6
            self.assertGreater(drawn, 0.5 * a["km2"], keep)
            self.assertTrue(locate.inside(a["outline"], 0, 0), keep)

    def test_one_cell_has_a_ring_its_own_size(self):
        z = np.full((9, 9), -50.0)
        z[4, 4] = 3.0
        r, = locate.rings(z, 2.99)
        self.assertTrue(0.3 < locate.ring_area(r) < 1.5)


class Outlines(unittest.TestCase):
    def test_cells_all_alike_have_a_ring_around_them(self):
        z = np.full((9, 9), -50.0)
        z[2:5, 3:7] = 1.0
        r, = locate.rings(z, 1.0)
        self.assertAlmostEqual(locate.ring_area(r), 12, delta=1)

    def test_a_disc_and_a_hole(self):
        y, x = np.mgrid[0:60, 0:60]
        r = np.hypot(x - 30, y - 28)
        disc = locate.rings(20 - r, 0.0)
        self.assertEqual(len(disc), 1)
        self.assertAlmostEqual(locate.ring_area(disc[0]), math.pi * 400, delta=6)
        self.assertEqual(disc[0][0], disc[0][-1])
        rs = locate.rings(5 - abs(r - 12), 0.0)
        areas = sorted(locate.ring_area(q) for q in rs)
        self.assertEqual(len(areas), 2)
        self.assertLess(areas[0], 0)                    # a hole runs clockwise
        self.assertAlmostEqual(sum(areas), math.pi * (17 ** 2 - 7 ** 2), delta=6)
        self.assertFalse(locate.inside(rs, 30, 28))
        self.assertTrue(locate.inside(rs, 42, 28))

    def test_any_shape_closes_and_agrees_with_the_cells(self):
        rng = np.random.default_rng(6)
        for _ in range(30):      # saddles, specks and shapes cut by the edge
            z = rng.normal(size=(12, 15))
            rs = locate.rings(z, 0.0)
            for j in range(12):
                for i in range(15):
                    self.assertEqual(locate.inside(rs, i, j), bool(z[j, i] > 0))
            for r in rs:
                self.assertEqual(r[0], r[-1])

    def test_simplify(self):
        t = np.linspace(0, 2 * np.pi, 500)
        ring = np.column_stack([50 * np.cos(t), 50 * np.sin(t)])
        ring[-1] = ring[0]
        s = locate.simplify(ring, 0.3)
        self.assertLess(len(s), 60)
        self.assertLess(abs(locate.ring_area(s) / locate.ring_area(ring) - 1), 0.01)
        self.assertEqual(s[0].tolist(), s[-1].tolist())


def _run(job):
    return job, search(*job)


def table(seeds):
    from multiprocessing import Pool
    jobs = [(w, s, sd) for w in WORLDS for sd in (4.0, 8.0) for s in range(seeds)]
    with Pool() as pool:
        res = pool.map(_run, jobs, chunksize=2)
    print("%d searches each; after 2, 5, 10, 15, 20 and 25 blocks (200 m walking, 2 km driving):\n"
          "median miss, median 90%% area, how often it held the target" % seeds)
    for w in WORLDS:
        for sd in (4.0, 8.0):
            a = np.array([r for j, r in res if j[0] == w and j[2] == sd], float)
            print("%-18s %d dB  " % (w, sd) + " | ".join(
                "%5.0f m %7.3g km2 %3.0f%%" % (np.median(a[:, i, 0]), np.median(a[:, i, 1]),
                                               100 * a[:, i, 2].mean()) for i in range(6))
                  + "  overall %.0f%%" % (100 * a[:, :, 2].mean()))
    for km, name in ((5, "walk"), (50, "drive")):
        rng = np.random.default_rng(1)
        xy = np.cumsum(np.repeat(rng.choice([-1, 1], (50, 2)) * [1, 1], 20, 0) * km, 0)
        p = readings(xy.astype(float), (km * 100.0, 0.0))
        t = time.perf_counter()
        for _ in range(5):
            locate.estimate(p)
        print("one estimate, %d km %s (%d places): %.2f s" % (
            km, name, len(locate.places(p)), (time.perf_counter() - t) / 5))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--coverage"]:
        table(int((sys.argv[2:] or ["40"])[0]))
    else:
        unittest.main()
