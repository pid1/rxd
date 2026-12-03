"""research/signals: the band-plan labels and the features, on synthetic
recordings. Not installed; tested so the research stays runnable."""
import json
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

import _paths  # noqa: E402,F401
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "research", "signals"))
import signals  # noqa: E402


class Labels(unittest.TestCase):
    def test_the_band_plan_names_what_it_can(self):
        L = signals.label
        self.assertEqual(L(7232000, 7234800), "LSB")          # 40 m phone
        self.assertEqual(L(14250200, 14252800), "USB")        # 20 m phone
        self.assertEqual(L(7025100, 7025300), "CW")
        self.assertEqual(L(27021000, 27029000, 27025000), "AM")   # CB 6
        self.assertEqual(L(9995000, 10005000, 10000000), "AM")    # WWV
        self.assertEqual(L(9645000, 9655000, 9650000), "AM")      # 31 m broadcast, on the raster
        self.assertIsNone(L(9645000, 9655000, 9652300))           # off it
        self.assertIsNone(L(7074500, 7076000))                    # FT8: a mode of its own
        self.assertIsNone(L(7288000, 7292000))                    # 40 m's AM window
        self.assertIsNone(L(27395000, 27397800, 27395000))        # CB 38: SSB lives there
        self.assertEqual(L(1006000, 1014000, 1010000), "AM")      # medium wave, on its 10 kHz raster
        self.assertIsNone(L(1001000, 1009000, 1005000))           # medium wave, between channels
        self.assertIsNone(L(7200000, 7212000))                    # too wide for SSB


class Features(unittest.TestCase):
    def recording(self, add):
        start, n, frames = 7100000.0, 512, 200
        hz = 240000 / n
        rng = np.random.default_rng(3)
        db = -100 + rng.normal(0, 1, (frames, n))
        for i in range(frames):
            add(db[i], i, lambda f: int((f - start) / hz))
        sigs = [[i, [{"lo_hz": 7200000 - 4500, "hi_hz": 7200000 + 4500, "kind": "AM"}]]
                for i in range(0, frames, 10)]
        d = tempfile.mkdtemp()
        p = os.path.join(d, "x.npz")
        np.savez_compressed(p, db=np.clip(np.round((db + 140) * 2), 0, 255).astype(np.uint8), db0=-140.0,
                            t=np.arange(frames) / 10.0, start_hz=start, stop_hz=start + 240000,
                            dial_hz=7160000.0, signals=json.dumps(sigs), place="t", mode="AM")
        return p

    def test_am_mirrors_and_ssb_does_not(self):
        def am(row, i, b):
            row[b(7200000)] += 35
            for k in range(1, 9):
                row[b(7200000) + k] += 18 - k
                row[b(7200000) - k] += 18 - k

        def lsb(row, i, b):
            if (i // 12) % 2 == 0:
                for k in range(1, 6):
                    row[b(7200000) - k] += 14 + 2 * k * (i % 3 == 0)
        got = {}
        for name, f in (("am", am), ("lsb", lsb)):
            rows = signals.samples([self.recording(f)])
            self.assertEqual(len(rows), 1, name)
            got[name] = rows[0]
        self.assertGreater(got["am"]["mirror"], 0.8)
        self.assertGreater(got["am"]["carrier_db"], 10)
        self.assertLess(got["am"]["carrier_sd_db"], 2)
        self.assertGreater(got["am"]["duty"], 0.95)
        self.assertLess(got["lsb"]["duty"], 0.7)
        self.assertLess(got["lsb"]["width_hz"], 4000)


class PowerCuts(unittest.TestCase):
    """The receiver and the analysing machine both lose power at random."""

    def test_the_sweep_carries_on_after_a_restart(self):
        import collect
        d = tempfile.mkdtemp()
        self.assertEqual(collect.next_place(d), 0)
        for name in ("20261202T224708Z-75m-phone-lo.npz", "20261202T225011Z-wwv-10.npz",
                     "20261202T225315Z-cb-lo.npz.part"):
            open(os.path.join(d, name), "w").close()
        places = [p for p, _, _ in collect.SWEEP]
        self.assertEqual(collect.next_place(d), places.index("wwv-10") + 1)
        # the medium-wave sweep keeps its own place in the same folder
        self.assertEqual(collect.next_place(d, collect.MW), 0)
        open(os.path.join(d, "20261202T225900Z-mw-770.npz"), "w").close()
        self.assertEqual(collect.next_place(d, collect.MW), 2)
        self.assertEqual(collect.next_place(d), places.index("wwv-10") + 1)

    def test_the_setup_note_is_reread_each_time(self):
        import collect
        d = tempfile.mkdtemp()
        p = os.path.join(d, "setup.txt")
        self.assertEqual(collect.read_setup(p), "")
        with open(p, "w") as fh:
            fh.write("# what is in line\nbroadcast-band filter: out\nantenna: end-fed\n")
        self.assertEqual(collect.read_setup(p), "broadcast-band filter: out antenna: end-fed")

    def test_a_damaged_recording_is_skipped_not_fatal(self):
        good = Features().recording(lambda row, i, b: None)
        bad = os.path.join(os.path.dirname(good), "y.npz")
        with open(good, "rb") as fh, open(bad, "wb") as out:
            out.write(fh.read()[:200])
        with unittest.mock.patch("sys.stderr"):
            signals.samples([bad, good])          # no exception

    def test_results_are_replaced_whole(self):
        import analyse
        d = tempfile.mkdtemp()
        p = os.path.join(d, "r.md")
        with analyse.atomic(p) as fh:
            fh.write("x")
        with open(p) as fh:
            self.assertEqual(fh.read(), "x")
        self.assertEqual(os.listdir(d), ["r.md"])


if __name__ == "__main__":
    unittest.main()
