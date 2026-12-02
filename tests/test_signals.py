"""The signal finder: which parts of the band have something on them, what
each looks like, and how to tune it. Synthetic power spectra, no radio."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

import _paths  # noqa: E402,F401  rxd/ and clients/tui/ on sys.path
import rxd  # noqa: E402

N = 1024
SPAN = 240000.0


class Band:
    """A 240 kHz band around center, as the finder sees it: noise, plus
    whatever each frame's makers add (linear power, floor about 1)."""

    def __init__(self, center, seed=1):
        self.start, self.stop = center - SPAN / 2, center + SPAN / 2
        self.hz = SPAN / N
        self.rng = np.random.default_rng(seed)
        self.makers = []

    def bin(self, f):
        return int((f - self.start) / self.hz)

    def add(self, f_lo, f_hi, db, on=lambda t: True):
        self.makers.append((self.bin(f_lo), self.bin(f_hi), 10 ** (db / 10), on))

    def frame(self, t):
        p = self.rng.exponential(1.0, N) * 0.25 + 0.75   # averaged noise: steady, near 1
        for lo, hi, g, on in self.makers:
            if on(t):
                p[lo:hi + 1] += g
        return p

    def run(self, seconds=8.0, finder=None):
        finder = finder or rxd.SignalFinder()
        sig = []
        for i in range(int(seconds * 10)):
            sig = finder.feed(self.frame(i), self.start, self.stop, 0.1)
        return sig


def near(signals, f, tol=3000):
    return [s for s in signals if s["lo_hz"] - tol <= f <= s["hi_hz"] + tol]


class Finding(unittest.TestCase):
    def test_an_am_cb_channel(self):
        b = Band(27.1e6)
        ch6 = 27.025e6
        b.add(ch6 - 3000, ch6 + 3000, 12)        # sidebands
        b.add(ch6 - 100, ch6 + 100, 30)          # the carrier
        s = near(b.run(), ch6)
        self.assertEqual(len(s), 1, s)
        self.assertEqual(s[0]["kind"], "AM")
        self.assertEqual(s[0]["tune"]["mode"], "AM")
        self.assertAlmostEqual(s[0]["tune"]["freq"], ch6, delta=400)
        self.assertTrue(5000 <= s[0]["tune"]["bandwidth"] <= 10000)
        self.assertTrue(s[0]["on"])

    def test_nfm(self):
        b = Band(146.5e6)
        b.add(146.52e6 - 5500, 146.52e6 + 5500, 15)
        s = near(b.run(), 146.52e6)
        self.assertEqual([x["kind"] for x in s], ["FM"])
        self.assertAlmostEqual(s[0]["tune"]["freq"], 146.52e6, delta=500)
        self.assertEqual(s[0]["tune"]["bandwidth"], 12500)

    def test_ssb_voice_that_comes_and_goes(self):
        b = Band(7.2e6)
        # LSB below the dial at 7.200: 7.1972 to 7.1998, talking half the time
        b.add(7.1972e6, 7.1998e6, 14, on=lambda t: (t // 7) % 2 == 0)
        s = near(b.run(), 7.1985e6)
        self.assertEqual([x["kind"] for x in s], ["LSB"])
        self.assertAlmostEqual(s[0]["tune"]["freq"], 7.2e6, delta=500)
        self.assertEqual(s[0]["tune"]["mode"], "LSB")
        b2 = Band(14.25e6)
        b2.add(14.2502e6, 14.2528e6, 14, on=lambda t: (t // 7) % 2 == 0)
        s2 = near(b2.run(), 14.2515e6)
        self.assertEqual(s2[0]["kind"], "USB")
        self.assertAlmostEqual(s2[0]["tune"]["freq"], 14.25e6, delta=500)

    def test_keyed_cw_but_not_a_steady_spur(self):
        b = Band(7.03e6)
        b.add(7.0251e6, 7.0252e6, 18, on=lambda t: (t // 3) % 2 == 0)    # keyed
        b.add(7.04e6, 7.04e6, 25)                                            # steady
        s = b.run()
        self.assertEqual([x["kind"] for x in near(s, 7.0251e6, 300)], ["CW"])
        # a steady line is a carrier: a client shows it only on a known channel
        self.assertEqual([x["kind"] for x in near(s, 7.04e6, 300)], ["carrier"])

    def test_a_moment_of_noise_is_not_a_signal(self):
        b = Band(27.1e6)
        b.add(27.1e6 - 3000, 27.1e6 + 3000, 15, on=lambda t: t == 40)
        self.assertEqual(near(b.run(), 27.1e6), [])

    def test_a_digital_window_is_that_mode(self):
        b = Band(7.074e6)
        b.add(7.0745e6, 7.0765e6, 10)
        s = near(b.run(), 7.0755e6)
        self.assertEqual(s[0]["kind"], "FT8")
        self.assertEqual(s[0]["tune"], {"freq": 7074000, "mode": "USB", "bandwidth": 3000})

    def test_the_band_edges_are_the_filter(self):
        b = Band(27.1e6)
        b.add(b.start, b.start + 2000, 20)
        self.assertEqual(b.run(), [])

    def test_two_channels_bridged_by_splatter_keep_their_carriers(self):
        b = Band(27.1e6)
        for ch in (27.065e6, 27.075e6):           # CB 9 and 10, splatter between them
            b.add(ch - 100, ch + 100, 30)
        b.add(27.065e6 - 4000, 27.075e6 + 4000, 10)
        s = near(b.run(), 27.07e6)
        self.assertEqual(len(s), 1, s)
        got = sorted(s[0]["carriers_hz"])
        self.assertEqual(len(got), 2, got)
        self.assertAlmostEqual(got[0], 27.065e6, delta=300)
        self.assertAlmostEqual(got[1], 27.075e6, delta=300)

    def test_the_standard_bandwidth_not_the_width_seen(self):
        b = Band(27.1e6)
        b.add(27.1e6 - 9000, 27.1e6 + 9000, 12)   # splattering 18 kHz wide
        b.add(27.1e6 - 100, 27.1e6 + 100, 30)
        s = near(b.run(), 27.1e6)
        self.assertEqual(s[0]["tune"]["bandwidth"], 10000.0)

    def test_sliding_the_band_keeps_what_was_heard(self):
        f = rxd.SignalFinder()
        b = Band(27.1e6)
        b.add(27.1e6 - 3000, 27.1e6 + 3000, 12)
        b.add(27.1e6 - 100, 27.1e6 + 100, 30)
        b.run(finder=f)
        moved = Band(27.15e6)                     # the band 50 kHz up: the signal is still in it
        moved.add(27.1e6 - 3000, 27.1e6 + 3000, 12)
        moved.add(27.1e6 - 100, 27.1e6 + 100, 30)
        sig = []
        for i in range(5):                        # half a second: not enough to learn it anew
            sig = f.feed(moved.frame(i), moved.start, moved.stop, 0.1)
        self.assertEqual([x["kind"] for x in near(sig, 27.1e6)], ["AM"])

    def test_what_a_signal_is_settles_and_stays(self):
        # 30 s of LSB voice, then 10 s where only a keyed sliver shows: still LSB
        b = Band(7.2e6)
        talk = lambda t: t < 300 and (t // 7) % 2 == 0
        sliver = lambda t: t >= 300 and (t // 3) % 2 == 0
        b.add(7.1972e6, 7.1998e6, 14, on=talk)
        b.add(7.1990e6, 7.1991e6, 18, on=sliver)
        f, seen = rxd.SignalFinder(), []
        for i in range(400):
            sig = f.feed(b.frame(i), b.start, b.stop, 0.1)
            if i >= 300:
                seen += [x["kind"] for x in near(sig, 7.199e6, 1500)]
        self.assertTrue(seen, "nothing seen in the sliver's 10 s")
        self.assertEqual(set(seen), {"LSB"}, seen)
        self.assertEqual(near(sig, 7.199e6, 1500)[0]["tune"]["mode"], "LSB")
        self.assertGreater(near(sig, 7.199e6, 1500)[0]["sure"], 0.5)

    def test_unheard_for_two_minutes_it_is_judged_afresh(self):
        b = Band(7.2e6)
        b.add(7.1972e6, 7.1998e6, 14, on=lambda t: t < 300 and (t // 7) % 2 == 0)
        b.add(7.1990e6, 7.1991e6, 18, on=lambda t: t >= 1800 and (t // 3) % 2 == 0)
        f = rxd.SignalFinder()
        for i in range(2100):                 # LSB 30 s, quiet 150 s, then CW 30 s
            sig = f.feed(b.frame(i), b.start, b.stop, 0.1)
        self.assertEqual([x["kind"] for x in near(sig, 7.199e6, 1500)], ["CW"])

    def test_retuning_starts_over(self):
        f = rxd.SignalFinder()
        b = Band(27.1e6)
        b.add(27.025e6 - 3000, 27.025e6 + 3000, 12)
        b.add(27.025e6 - 100, 27.025e6 + 100, 30)
        self.assertTrue(b.run(finder=f))
        quiet = Band(7.2e6)
        p = quiet.frame(0)
        self.assertEqual(f.feed(p, quiet.start, quiet.stop, 0.1), [])


if __name__ == "__main__":
    unittest.main()
