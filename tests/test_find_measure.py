"""Tests for a search's measuring side (rxd/find.py, RtlSource's short
transfers, location.py's precise fix): what is received when, how strong it
is whatever the gain, and that nothing changes while no search is running.

    python3 -m unittest discover tests
"""
import json
import os
import struct
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402,F401  rxd/ and clients/tui/ on sys.path
import numpy as np  # noqa: E402  after _paths: see there
import find  # noqa: E402
import location as L  # noqa: E402
import rxd  # noqa: E402
from test_rxd import Capture  # noqa: E402

FM = {"frequency": 146520000, "demod": "FM", "demod_settings": {"bandwidth": 12500},
      "rtl": {"gain_db": 10.0}}


def feed(clock, rate, seconds, step, start=0, t0=1000.0, ppm=0.0, rng=None, shift=0):
    """Transfers of step samples with jittered, never early, arrivals."""
    n = start
    while n < start + seconds * rate:
        n += step
        true = t0 + n / (rate * (1 + ppm * 1e-6))
        clock.add(n - shift, true + (abs(rng.normal(0, 0.004)) if rng is not None else 0.0))
    return n


class Clock(unittest.TestCase):
    RATE = 240000

    def test_jitter_and_a_crystal_that_is_off(self):
        for ppm in (0, 60, -60):
            c = find.SampleClock(self.RATE)
            n = feed(c, self.RATE, 120, 8192, ppm=ppm, rng=np.random.default_rng(1))
            true = 1000.0 + (n - 5000) / (self.RATE * (1 + ppm * 1e-6))
            self.assertLess(abs(c.time_of(n - 5000) - true), 0.002, ppm)
            self.assertEqual(c.lost, 0)

    def test_it_tells_the_time_from_the_first_transfer(self):
        c = find.SampleClock(self.RATE)
        self.assertIsNone(c.time_of(0))
        c.add(8192, 50.0)
        self.assertAlmostEqual(c.time_of(8192), 50.0)
        self.assertAlmostEqual(c.time_of(0), 50.0 - 8192 / self.RATE)

    def test_samples_lost_in_the_dongle_are_found(self):
        c, rng = find.SampleClock(self.RATE), np.random.default_rng(2)
        n = feed(c, self.RATE, 60, 8192, rng=rng)
        lost = 24000                       # 100 ms never arrived, so the count runs behind
        n = feed(c, self.RATE, 10, 8192, start=n + lost, rng=rng, shift=lost)
        true = 1000.0 + n / self.RATE
        self.assertLess(abs(c.time_of(n - lost) - true), 0.005)
        self.assertLess(abs(c.lost - lost), 0.02 * self.RATE)

    def test_one_slow_spell_is_not_a_loss(self):
        c, rng = find.SampleClock(self.RATE), np.random.default_rng(3)
        n = feed(c, self.RATE, 30, 8192, rng=rng)
        for k in range(30):   # a second of everything 80 ms late
            n += 8192
            c.add(n, 1000.0 + n / self.RATE + 0.080)
        n = feed(c, self.RATE, 10, 8192, start=n, rng=rng)
        self.assertLess(abs(c.time_of(n) - (1000.0 + n / self.RATE)), 0.003)
        self.assertEqual(c.lost, 0)


class FakeLib:
    """librtlsdr, streaming real-time bytes; a ctypes function takes attributes."""

    class Fn:
        def __init__(self, f):
            self.f = f

        def __call__(self, *a):
            return self.f(*a)

    def __init__(self):
        self.rate, self.calls, self.stop = 240000, [], threading.Event()
        for name in ("get_device_usb_strings", "set_tuner_gain_mode", "set_tuner_gain",
                     "set_freq_correction", "set_bias_tee", "set_direct_sampling", "set_agc_mode",
                     "set_center_freq", "get_tuner_gains", "reset_buffer", "read_sync"):
            setattr(self, "rtlsdr_" + name, self.Fn(lambda *a: 0))
        self.rtlsdr_open = self.Fn(self._open)
        self.rtlsdr_close = self.Fn(lambda d: 0)
        self.rtlsdr_get_device_count = self.Fn(lambda: 1)
        self.rtlsdr_set_sample_rate = self.Fn(self._rate)
        self.rtlsdr_read_async = self.Fn(self._read_async)
        self.rtlsdr_cancel_async = self.Fn(lambda d: self.stop.set() or 0)

    def _open(self, ref, i):
        ref._obj.value = 1
        return 0

    def _rate(self, dev, rate):
        self.rate = rate
        return 0

    def _read_async(self, dev, cb, ctx, bufs, length):
        self.calls.append((bufs, length))
        self.stop.clear()
        buf = (rxd.ctypes.c_ubyte * length)(*([128] * length))
        ptr = rxd.ctypes.cast(buf, rxd.ctypes.POINTER(rxd.ctypes.c_ubyte))
        at = time.monotonic()
        while True:
            at += length / 2 / self.rate
            if self.stop.wait(max(0, at - time.monotonic())):
                return 0
            cb(ptr, length, None)


class Dongle(unittest.TestCase):
    def setUp(self):
        self.lib = FakeLib()
        for p in (mock.patch("ctypes.util.find_library", return_value="x"),
                  mock.patch("ctypes.CDLL", return_value=self.lib)):
            p.start()
            self.addCleanup(p.stop)
        self.src = rxd.RtlSource("")
        self.src.configure(240000, 0, False)
        self.addCleanup(self.src.close)

    def test_normal_listening_keeps_its_transfers(self):
        self.src.read(2400)
        self.assertEqual(self.lib.calls, [(15, 262144)])

    def test_a_search_gets_short_ones_at_every_rate(self):
        self.src.set_brief(True)
        self.assertEqual(self.src.transfers(), (30, 16384))
        self.src.set_rate(1200000)
        bufs, length = self.src.transfers()
        self.assertEqual(length % 16384, 0)
        self.assertLess(abs(length / 2 / 1200000 - 0.034), 0.004)
        self.assertGreater(bufs * length / 2 / 1200000, 0.9)

    def test_a_reader_rides_through_the_change(self):
        got, err = [], []

        def reader():
            try:
                while not self.src.dev is None:
                    self.src.read_raw(23808)
                    got.append((time.monotonic(), self.src.read_time()))
            except EOFError:
                pass
            except Exception as e:  # noqa: BLE001
                err.append(e)
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        time.sleep(0.7)
        self.src.set_brief(True)
        time.sleep(1.5)
        k = len(got)
        self.src.set_rate(1200000)   # FM to WFM, likewise
        time.sleep(0.5)
        self.assertGreater(len(got), k)
        self.src.set_brief(False)
        time.sleep(0.6)
        self.src.close()
        t.join(5)
        self.assertEqual(err, [])
        self.assertEqual([c[1] for c in self.lib.calls], [262144, 16384, 81920, 262144])
        # the start of each 99 ms block is known, and was about that long ago
        ages = [now - at for now, at in got[8:k]]
        self.assertGreater(min(ages), 0.08)
        self.assertLess(np.median(ages), 0.16)

    def test_a_stream_that_dies_is_still_an_error(self):
        self.src.read(2400)
        threading.Timer(0.3, self.lib.stop.set).start()   # in the middle of the next read
        with self.assertRaises(IOError):
            self.src.read(240000)


class Gain(unittest.TestCase):
    G = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4,
         28.0, 29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6]

    def run_rule(self, signal, gain, secs=20):
        """Blocks of a signal of this many dBFS at no gain, until it settles."""
        rule, steps = find.FindGain(self.G), []
        for k in range(secs * 10):
            rms = 10 * np.log10(10 ** ((signal + gain) / 10) + 1e-5)
            new = rule.observe(min(rms, -3.0), 0.01 if rms > -6 else 0.0, gain, k / 10)
            if new is not None:
                gain = new
                steps.append(new)
        return gain, rms, steps

    def test_clipping_steps_down_at_once_and_settles(self):
        gain, rms, steps = self.run_rule(-20, 49.6, secs=2)
        self.assertLess(rms, find.FindGain.DOWN)
        self.assertGreater(rms, find.FindGain.UP)
        self.assertLessEqual(len(steps), 6)

    def test_a_weak_band_steps_up_without_hunting(self):
        for signal in np.arange(-95, 0, 2.5):
            gain, rms, steps = self.run_rule(signal, 16.6, 60)
            again = self.run_rule(signal, gain, 60)
            self.assertEqual(again[2], [], signal)         # settled means settled
            self.assertLess(rms, max(find.FindGain.DOWN, signal + 0.1) + 0.2)

    def test_no_gains_no_steps(self):
        self.assertIsNone(find.FindGain([]).observe(0, 1, 0, 0))

    def test_strength_is_free_of_the_gain(self):
        m = find.Meter(self.G, 16.0)
        self.assertEqual(m.gain, 15.7)           # the step the dongle is on
        a = m.block(10.0, 0.1, -30.0, -60.0, -28.0, 0.0)
        m.gain = 7.7
        m.disturbed(10.2)
        self.assertIsNone(m.block(10.1, 0.1, -38.0, -60.0, -36.0, 0.0))   # straddles the step
        b = m.block(10.3, 0.1, -38.0, -60.0, -36.0, 0.0)
        self.assertAlmostEqual(a.db, b.db)
        self.assertAlmostEqual(a.t, 10.05)
        self.assertTrue(a.on)
        self.assertFalse(a.clipped)
        self.assertTrue(m.block(11, 0.1, -3.0, -60.0, -3.0, 0.1).clipped)

    def test_on_air_has_hysteresis(self):
        m = find.Meter([], 0)
        on = [m.block(k, 0.1, -60 + snr, -60, -50, 0).on for k, snr in
              enumerate((5, 7, 5, 3, 5, 6.5))]
        self.assertEqual(on, [False, True, True, False, False, True])


class Noise(unittest.TestCase):
    def test_a_channels_noise_from_the_spectrum(self):
        rng = np.random.default_rng(5)
        for mode, bw, width in (("FM", 12500.0, 12500.0), ("USB", 2800.0, 2800.0),
                                ("WFM", 150000.0, 180000.0), ("AM", 10000.0, 10000.0)):
            c = rxd.Chain(mode, bw, 50, 5)
            s = rxd.Settings(dict(FM, demod=mode, demod_settings={"bandwidth": bw}))
            rx = rxd.Receiver(s, rxd.SynthSource(0), Capture())
            rx.chain, rx.src.center = c, 1e8
            x = (0.02 * (rng.standard_normal(c.rate) + 1j * rng.standard_normal(c.rate))
                 ).astype(np.complex64)
            c(x, c.offset)
            sp = rx.make_spectrum(x, s.snapshot())
            self.assertLess(abs(find.channel_noise(sp["bins"], c.rate, width) - c.level_db),
                            1.5, mode)


class Walker(rxd.SynthSource):
    """A carrier whose strength at the antenna a test sets, through a dongle
    with gain and an 8-bit converter."""

    def __init__(self, rf):
        super().__init__(rf)
        self.rf_db, self.gain, self.brief = -60.0, 0.0, []
        self.t = 0.0            # its own time: samples, not the test's clock

    def wall(self):
        return self.t

    def read_wall(self):
        return self.began

    def gains(self):
        return Gain.G

    def set_gain(self, db):
        self.gain = min(Gain.G, key=lambda g: abs(g - db))

    def set_brief(self, on):
        self.brief.append(on)

    def read(self, n):
        g = 10 ** (self.gain / 20)
        w = 2 * np.pi * (self.tone_rf - self.center) / self.rate
        x = 10 ** (self.rf_db / 20) * np.exp(1j * (self.phase + w * np.arange(n)))
        self.phase = (self.phase + w * n) % (2 * np.pi)
        noise = self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n)
        time.sleep(0.002)
        self.began, self.t = self.t, self.t + n / self.rate
        return rxd.cu8_to_complex(rxd.complex_to_cu8(g * (x + 1e-4 * noise)))


class Readings(unittest.TestCase):
    """The receiver feeding a search, in every mode."""

    def receiver(self, **prof):
        p = json.loads(json.dumps(FM))
        p.update(prof)
        s = rxd.Settings(p)
        mode = s.mode
        src = Walker(s.dial + (1500 if mode == "USB" else -1500 if mode == "LSB" else 0))
        rx = rxd.Receiver(s, src, Capture())
        rx.got = []
        rx.find = mock.Mock(reading=lambda r, snap: rx.got.append(r))
        rx.start()
        self.addCleanup(rx.stop.set)
        return rx

    def wait(self, cond, secs=20):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return
            time.sleep(0.01)
        self.fail("timed out")

    def test_every_mode_reads_the_strength_at_the_antenna(self):
        for mode in rxd.MODES:
            rx = self.receiver(demod=mode, demod_settings={})
            rx.measure(True)
            means = []
            for db in (-45.0, -25.0, -65.0):
                rx.src.rf_db = db
                time.sleep(0.1)
                n = len(rx.got)
                self.wait(lambda: len(rx.got) > n + 130)
                tail = [r for r in rx.got[-40:] if r.on and not r.clipped]
                self.assertGreater(len(tail), 30, (mode, db))
                means.append(np.mean([r.db for r in tail]))
            self.assertLess(np.abs(np.array(means) - (-45, -25, -65)).max(), 1.5, (mode, means))
            rx.stop.set()

    def test_gain_is_put_back_and_nothing_is_read_when_off(self):
        rx = self.receiver(rtl={"gain_db": 10.0, "gain_auto": False})
        self.wait(lambda: rx.blocks > 5)
        self.assertEqual((rx.src.brief, rx.got), ([], []))
        rx.measure(True)
        rx.src.rf_db = -8.0
        self.wait(lambda: rx.s.snapshot()["gain_db"] < 5)
        self.assertFalse(rx.status()["gain_auto"])
        n = len(rx.got)
        self.wait(lambda: len(rx.got) > n + 10)
        self.assertFalse(rx.got[-1].clipped)
        rx.measure(False)
        self.assertEqual(rx.s.snapshot()["gain_db"], 10.0)
        self.wait(lambda: rx.src.gain == 8.7)
        self.assertEqual(rx.src.brief, [True, False])
        n = len(rx.got)
        b = rx.blocks
        self.wait(lambda: rx.blocks > b + 10)
        self.assertLessEqual(len(rx.got), n + 1)

    def test_right_beside_it_even_no_gain_clips(self):
        rx = self.receiver()
        rx.measure(True)
        rx.src.rf_db = 3.0
        self.wait(lambda: len(rx.got) > 60 and rx.s.snapshot()["gain_db"] == 0)
        n = len(rx.got)
        self.wait(lambda: len(rx.got) > n + 5)
        self.assertTrue(all(r.clipped for r in rx.got[-5:]))


HERE = (44.5, -91.25)
EPOCH = 1793967600.0     # 2026-11-06 12:20:00 UTC


def sol(lat, lon, t, ve=0.0, vn=0.0, sacc=0.3, sv=10, pacc=3.0):
    """A NAV-SOL frame for time t, moving at (ve, vn) m/s."""
    x, y, z = L.geodetic_to_ecef(lat, lon, 50)
    la, lo = np.radians(lat), np.radians(lon)
    v = (-np.sin(lo) * ve - np.sin(la) * np.cos(lo) * vn,
         np.cos(lo) * ve - np.sin(la) * np.sin(lo) * vn, np.cos(la) * vn)
    g = t - L.GPS_EPOCH + L.LEAP_S
    week, tow = int(g // 604800), g % 604800
    return L.ubx_frame(1, 6, struct.pack(
        "<IihBBiiiIiiiIHBBI", int(round(tow * 1000)), 0, week, 3, 0x0D,
        *(int(round(c * 100)) for c in (x, y, z)), int(pacc * 100),
        *(int(round(c * 100)) for c in v), int(sacc * 100), 150, 0, sv, 0))


class PreciseFix(unittest.TestCase):
    def setUp(self):
        self.now = EPOCH + 0.12
        self.gps = L.GpsLocation("x:1", clock=lambda: self.now, wall=lambda: self.now)
        self.loc = L.Location(lambda: None, mock.Mock(doc=None, problem=None), self.gps)
        self.fixes = []

    def test_only_during_a_search(self):
        self.gps.feed(sol(*HERE, EPOCH))
        self.assertEqual(self.fixes, [])
        self.assertTrue(self.loc.watch(self.fixes.append))
        self.gps.feed(sol(*HERE, EPOCH, ve=1.0, vn=1.0))
        self.loc.watch(None)
        self.gps.feed(sol(*HERE, EPOCH))
        self.assertEqual(len(self.fixes), 1)
        f = self.fixes[0]
        self.assertAlmostEqual(f.lat, HERE[0], 6)
        self.assertAlmostEqual(f.lon, HERE[1], 6)
        self.assertAlmostEqual(f.t, EPOCH, 3)        # the fix's own time, not its arrival
        self.assertAlmostEqual(f.speed, 2 ** 0.5, 1)
        self.assertAlmostEqual(f.course, 45, 0)
        self.assertAlmostEqual(f.speed_acc, 0.3)
        self.assertNotIn(str(HERE[0]), json.dumps(self.loc.status()))

    def test_a_week_number_rolled_over_falls_back_to_the_arrival(self):
        self.loc.watch(self.fixes.append)
        self.gps.feed(sol(*HERE, EPOCH - 1024 * 604800))
        self.assertAlmostEqual(self.fixes[0].t, self.now, 3)

    def test_a_bad_fix_never_reaches_it(self):
        self.loc.watch(self.fixes.append)
        self.gps.feed(sol(*HERE, EPOCH, sv=3))
        self.gps.feed(sol(*HERE, EPOCH, pacc=400))
        self.gps.feed(sol(30.0, 120.0, EPOCH))
        self.assertEqual(self.fixes, [])

    def test_tpv(self):
        self.loc.watch(self.fixes.append)
        self.gps.feed(b'{"class":"SKY","uSat":9}\n')
        self.gps.feed(json.dumps({
            "class": "TPV", "mode": 3, "lat": 44.5123, "lon": -91.25, "eph": 4.0, "speed": 1.5,
            "track": 270.0, "eps": 0.4, "time": "2026-11-06T12:20:00.000Z"}).encode() + b"\n")
        f = self.fixes[0]
        self.assertEqual((f.t, f.speed, f.course, f.speed_acc, f.acc), (EPOCH, 1.5, 270.0, 0.4, 4.0))

    def test_no_gps(self):
        self.assertFalse(L.Location(lambda: None, mock.Mock(doc=None)).watch(print))

    def test_times(self):
        self.assertAlmostEqual(L.tow_time((EPOCH - L.GPS_EPOCH + 18) % 604800, EPOCH + 0.2), EPOCH, 5)
        self.assertEqual(L.iso_time("nonsense", 5.0), 5.0)
        self.assertEqual(L.iso_time("2026-11-06T12:20:00.500Z", EPOCH + 1), EPOCH + 0.5)


if __name__ == "__main__":
    unittest.main()
