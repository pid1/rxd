"""rxd-tui from end to end: the real program in a terminal, on a real rxd with
a synthetic signal (live.py). As in test_e2e_web.py, each class keeps one
receiver and one terminal for all its tests, so everything is used after
other things have been; the last class has the page open beside it.
"""
import os
import signal
import tempfile
import time
import unittest

import _paths
import browser
import live
import rxd_tui as tui
from test_rxd_tui import KEYS, Pty, fake_player


@unittest.skipIf(os.environ.get("RXD_E2E") == "0", "RXD_E2E=0")
class Tui(unittest.TestCase):
    RIG = {"profile": "fm-105.3", "switch": "bypass"}
    SIZE = (40, 110)
    ENV = {}
    longMessage = True

    @classmethod
    def setUpClass(cls):
        cls.rig = live.Live(**cls.RIG)
        cls.addClassCleanup(cls.rig.close)
        cls.start()

    @classmethod
    def start(cls):
        cls.t = t = Pty(cls.rig.url, *cls.SIZE, env=cls.ENV)
        cls.addClassCleanup(lambda: t.proc.poll() is None and os.killpg(t.proc.pid, signal.SIGKILL))
        if not t.wait_for("● RX"):
            raise RuntimeError(t.vt.text())

    def rxd(self, seconds=6.0, **want):
        """Until rxd says want, reading the terminal meanwhile."""
        end = time.monotonic() + seconds
        while True:
            try:
                s = self.rig.status()
                if all(abs(s[k] - v) < 0.06 if isinstance(v, float) and s[k] is not None else s[k] == v
                       for k, v in want.items()):
                    return s
            except (OSError, RuntimeError):
                s = {}
            if time.monotonic() > end:
                self.fail("rxd has %s, not %s\n%s" % ({k: s.get(k) for k in want}, want, self.t.vt.text()))
            self.t.pump(0.1)

    def until(self, fn, seconds=6.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if fn(self.rig.status()):
                    return
            except (OSError, RuntimeError):
                pass
            self.t.pump(0.1)
        self.fail(self.t.vt.text())

    def stays(self, seconds=3.0, **want):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.rxd(0.1, **want)
            self.t.pump(0.2)

    def says(self, text, seconds=10):
        self.assertTrue(self.t.wait_for(text, seconds), "no %r in\n%s" % (text, self.t.vt.text()))

    def shows(self, text, seconds=10):
        """The dial, drawn in large digits, starts with text."""
        g = tui.Glyphs()
        want = [[r.rstrip() for r in tui.big_text(text, k, g)] for k in (1, 2)]
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.t.pump(0.2)
            lines = [ln.strip("\n") for ln in self.t.vt.text().split("\n")]
            for big in want:
                for i in range(len(lines) - len(big) + 1):
                    if all(ln[2:].startswith(b) for ln, b in zip(lines[i:], big)):
                        return
        self.fail("the dial isn't on %s\n%s" % (text, self.t.vt.text()))

    def keys(self, *ks, gap=0.15):
        self.t.keys(*[KEYS.get(k, k.encode()) for k in ks], gap=gap)

    def view(self, n):
        self.keys("esc", n)
        self.says("%s ● " % n)

    def tune(self, text):
        self.keys("f", text, "enter")


class Manual(Tui):
    def setUp(self):
        self.view("3")

    def test_typed_frequencies_in_every_form(self):
        for text, hz in (("7.078", 7078000), ("14074", 14074000), ("7078000", 7078000), ("146.52", 146520000),
                         ("105.3", 105300000), ("7078k", 7078000), ("7.078M", 7078000), ("0.82", 820000)):
            with self.subTest(text):
                self.tune(text)
                self.rxd(freq=hz)

    def test_not_a_frequency_and_a_change_of_mind(self):
        self.tune("7.2")
        self.rxd(freq=7200000)
        self.tune("abc")
        self.keys("f", "105.3", "esc")          # Esc leaves it as it was
        self.keys("f", "105", "\x7f", "\x7f", "\x7f", "7.3", "enter")
        self.rxd(freq=7300000)
        self.keys("f", "105.3", "\x15", "7.2", "enter")    # Ctrl-U clears it
        self.rxd(freq=7200000)

    def test_from_every_mode_and_band_to_fm_and_it_stays(self):
        for text, hz in (("21.2", 21200000), ("0.82", 820000), ("146.52", 146520000)):
            for m in ("USB", "LSB", "AM", "FM", "WFM"):
                with self.subTest("from %s %s" % (text, m)):
                    self.tune(text)
                    self.rxd(freq=hz)
                    self.rig.post("tune", {"mode": m})
                    self.says({"FM": "NFM"}.get(m, m))
                    self.tune("105.3")
                    self.rxd(freq=105300000, mode="WFM")
        self.stays(4, freq=105300000, mode="WFM")
        self.tune("7.2")
        self.rxd(freq=7200000, mode="WFM")      # elsewhere the mode is the person's

    def test_every_mode_in_turn(self):
        self.tune("7.2")
        self.rig.post("tune", {"mode": "USB"})
        self.rxd(mode="USB")
        self.t.pump(1.2)
        for m in ("LSB", "AM", "FM", "WFM", "USB"):
            self.keys("m")
            self.rxd(mode=m, freq=7200000)
            self.t.pump(0.6)

    def test_steps_and_arrows(self):
        self.tune("7.2")
        self.rxd(freq=7200000)
        for _ in range(9):
            self.keys("down", gap=0.05)         # as small as it goes: 10 Hz
        self.keys("right")
        self.rxd(freq=7200010)
        self.keys("left")
        self.rxd(freq=7200000)
        self.keys("up", "up")                   # 1 kHz
        for _ in range(5):
            self.keys("right", gap=0.03)        # quick presses all count
        self.rxd(freq=7205000)
        for _ in range(9):
            self.keys("up", gap=0.05)
        self.keys("right")
        self.rxd(freq=8000000)
        for _ in range(4):
            self.keys("down", gap=0.05)

    def test_levels_and_audio(self):
        self.tune("146.52")
        self.rig.post("tune", {"mode": "FM", "bandwidth": 12500, "gain_db": 16.6, "volume": 0, "audio_auto": True})
        self.rxd(mode="FM", gain_db=16.6)
        self.t.pump(1.2)
        self.keys("]")
        self.until(lambda s: s["bandwidth"] > 12500)
        self.keys("[")
        self.rxd(bandwidth=12500)
        self.keys("G")
        self.rxd(gain_db=37.2)
        self.keys("g")
        self.rxd(gain_db=16.6)
        self.keys("a")
        self.rxd(gain_auto=True)
        self.keys("a")
        self.rxd(gain_auto=False)
        for k, name in (("n", "nr"), ("h", "filter"), ("e", "norm"), ("c", "limit"), ("S", "squelch"), ("A", "auto")):
            with self.subTest(name):
                was = self.rig.status()["audio"][name]
                self.keys(k)
                self.until(lambda s: s["audio"][name] is (not was))
                self.t.pump(1.0)
                self.keys(k)
                self.until(lambda s: s["audio"][name] is was)
                self.t.pump(1.0)
        self.keys("+")
        self.until(lambda s: s["volume"] > 0)
        loud = self.rig.status()["volume"]
        self.keys("+")
        self.until(lambda s: s["volume"] > loud)
        self.keys("-")
        self.until(lambda s: abs(s["volume"] - loud) < 0.01)
        self.keys("v")
        self.rxd(volume=0.0)
        self.keys("v")
        self.until(lambda s: s["volume"] > 0)
        self.keys("v")
        self.rxd(volume=0.0)

    def test_help_and_unknown_keys(self):
        at = self.rig.tuning()
        self.keys("?")
        self.says("Any key closes this")
        self.keys(" ", "z")
        self.says("isn't a key in Manual")
        self.assertEqual(self.rig.tuning(), at)

    def test_tuned_from_somewhere_else(self):
        self.tune("7.2")
        self.rxd(freq=7200000)
        self.rig.post("tune", {"freq": 146520000, "mode": "FM"})
        self.shows("146.52")
        self.tune("105.3")
        self.stays(3, freq=105300000, mode="WFM")

    def test_a_resized_terminal(self):
        for size in ((24, 80), (18, 60), self.SIZE):
            self.t.resize(*size)
            self.says("Manual")
        self.tune("7.2")
        self.rxd(freq=7200000)


class Listen(Tui):
    RIG = dict(Tui.RIG, env={"RXD_NRSC5": _paths.FAKE_NRSC5})

    @classmethod
    def start(cls):
        d = tempfile.mkdtemp(prefix="rxd-e2e-bin-")
        fake_player(d)
        cls.ENV = {"TUI_PATH": d}
        super().start()

    def setUp(self):
        self.view("2")

    def pick(self, desc, flip=None):
        """Go to a station in the list and press Enter; flip: the side it asks for."""
        self.t.keys(*[KEYS["up"]] * 160, gap=0.005)
        for _ in range(160):
            self.t.pump(0.06)
            if any(("▸" in ln) and desc in ln for ln in self.t.vt.text().split("\n")):
                break
            self.keys("down", gap=0.02)
        else:
            self.fail("no %s in the list\n%s" % (desc, self.t.vt.text()))
        self.keys("enter")
        if flip:
            self.says("Flip the Ham It Up to " + flip)
            self.keys("y")

    def test_every_station_to_every_other(self):
        want = {"fm-93.3": ("93.3 FM", 93300000, "WFM", "bypass"), "fm-105.3": ("105.3 FM", 105300000, "WFM", "bypass"),
                "dcara": ("DCARA", 146920000, "FM", "bypass"), "am-820": ("820 AM", 820000, "AM", "upconvert")}
        for name in ("fm-93.3", "dcara", "am-820", "fm-105.3", "am-820", "dcara", "fm-105.3"):
            with self.subTest(name):
                desc, hz, mode, side = want[name]
                self.pick(desc, side.upper() if self.rig.status()["upconverter"]["position"] != side else None)
                self.rxd(25, profile=name, freq=hz, mode=mode)
                self.says("Now on " + desc, 15)

    def test_a_station_tuned_away_from_is_itself_again(self):
        at = self.rig.status()
        if at["profile"] != "fm-105.3":
            self.pick("105.3 FM", "BYPASS" if at["upconverter"]["position"] != "bypass" else None)
            self.rxd(25, profile="fm-105.3")
            self.says("Now on 105.3 FM", 15)
        self.view("3")
        self.tune("21.2")
        self.rig.post("tune", {"mode": "AM"})
        self.rxd(freq=21200000, mode="AM")
        self.view("2")
        self.pick("93.3 FM")
        self.rxd(25, profile="fm-93.3", freq=93300000)
        self.says("Now on 93.3 FM", 15)
        self.pick("105.3 FM")
        self.rxd(25, profile="fm-105.3", freq=105300000, mode="WFM")
        self.says("Now on 105.3 FM", 15)

    def test_saying_no_to_the_switch(self):
        s = self.rig.status()
        away = "820 AM" if s["upconverter"]["position"] == "bypass" else "93.3 FM"
        self.pick(away)
        self.says("Flip the Ham It Up")
        self.keys("n")
        self.says("Not switched")
        self.assertEqual(self.rig.status()["profile"], s["profile"])

    def test_sound_controls(self):
        if self.rig.status()["profile"] != "dcara":
            self.pick("DCARA", "BYPASS" if self.rig.status()["upconverter"]["position"] != "bypass" else None)
            self.rxd(25, profile="dcara")
            self.says("Now on DCARA", 15)
        self.t.pump(1)
        seen = set()
        for _ in range(3):
            self.keys("b", gap=0.9)
            seen.add(self.rig.status()["bandwidth"])
        self.assertEqual(seen, {8000, 12500, 16000})
        seen = set()
        for _ in range(3):
            self.keys("s", gap=0.9)
            s = self.rig.status()
            seen.add("level" if s["squelch"] is not None else "auto" if s["audio"]["squelch"] else "off")
        self.assertEqual(seen, {"level", "auto", "off"})
        while self.rig.status()["squelch"] is None:
            self.keys("s", gap=0.9)
        was = self.rig.status()["squelch"]
        self.keys(".")
        self.until(lambda s: s["squelch"] is not None and s["squelch"] > was)
        self.t.pump(0.6)
        self.keys(",")
        self.until(lambda s: s["squelch"] == was)
        self.keys("a")
        self.t.pump(0.6)
        self.keys("a")
        self.keys("A", gap=1.0)
        self.keys("A")
        self.until(lambda s: s["audio"]["auto"])

    def test_hd_and_listening_here_through_a_switch(self):
        if self.rig.status()["profile"] != "fm-105.3":
            self.pick("105.3 FM", "BYPASS" if self.rig.status()["upconverter"]["position"] != "bypass" else None)
            self.rxd(25, profile="fm-105.3")
            self.says("Now on 105.3 FM", 15)
        self.keys("H")
        self.until(lambda s: s["hd"]["enabled"] is False)
        self.t.pump(1)
        self.keys("H")
        self.until(lambda s: s["hd"]["enabled"] is True)
        self.keys("l")
        self.says("Listening on this machine")
        self.rxd(listeners=1)
        self.keys("]", "[", "M", "M")
        self.view("3")                          # where [ ] is the bandwidth
        self.keys("{", "}")
        self.says("Listening on this machine")
        self.view("2")
        self.pick("93.3 FM")
        self.rxd(25, profile="fm-93.3")
        self.rxd(20, listeners=1)               # it's still listening on the other side
        self.keys("l")
        self.rxd(listeners=0)


class Digital(Tui):
    RIG = {"profile": "wspr", "switch": "upconvert"}

    def test_auto_modes_scan_and_then_a_hand_tune(self):
        self.view("1")
        bands = lambda: self.rig.get("bands")   # noqa: E731
        self.keys("a")
        self.until(lambda s: bands()["config"]["plan"] == "auto", 20)
        self.t.pump(4)
        for mode in ("js8", "wspr"):
            self.t.wait_for("● RX", 20)
            self.view("1")
            self.keys("m")
            self.until(lambda s: bands()["config"]["mode"] == mode and s["decoder"] == mode, 30)
            self.t.pump(2)
        self.keys("s")
        self.until(lambda s: bands()["status"]["phase"] == "scan", 20)
        self.t.pump(3)
        self.t.wait_for("● RX", 20)
        self.view("3")
        self.tune("105.3")
        self.rxd(10, freq=105300000, mode="WFM")
        self.assertEqual(bands()["config"]["plan"], "manual")
        self.stays(5, freq=105300000, mode="WFM")
        self.view("1")
        self.keys("/", "k1abc", "enter")
        self.says("K1ABC")
        self.keys("esc", "pgup", "pgdn", "r")


class Switch(Tui):
    RIG = {"profile": "fm-105.3", "switch": None}

    def test_1_asked_later_then_answered(self):
        self.says("Is the Ham It Up on UPCONVERT or BYPASS?")
        self.keys("esc")
        self.view("3")
        self.tune("93.3")
        self.rxd(freq=93300000)
        for k, pos in (("u", "upconvert"), ("b", "bypass")):
            self.keys("u")
            self.says("UPCONVERT or BYPASS?")
            self.keys(k)
            self.until(lambda s: s["upconverter"]["position"] == pos)

    def test_2_rxd_goes_away_and_comes_back(self):
        self.view("3")
        self.rig.radio("off")
        self.says("reach", 15)
        self.rig.radio("resume", check=True)
        self.says("● RX", 25)
        self.view("3")
        self.tune("105.3")
        self.rxd(freq=105300000, mode="WFM")
        self.stays(3, freq=105300000)

    def test_2a_auto_across_the_switch(self):
        if self.rig.status()["upconverter"]["position"] != "bypass":
            self.keys("u", "b")
            self.until(lambda s: s["upconverter"]["position"] == "bypass")
        plan = lambda: self.rig.get("bands")["config"]["plan"]     # noqa: E731
        self.view("1")
        self.keys("a")
        self.says("to UPCONVERT")
        self.keys("n")
        self.says("the band plan stays Manual")
        self.assertEqual(plan(), "manual")
        self.keys("a")
        self.says("to UPCONVERT")
        self.keys("k")
        self.until(lambda s: plan() == "auto" and s["decoder"] and s["freq"] > 50e6, 30)
        self.says("● RX", 20)
        self.assertEqual(self.rig.status()["upconverter"]["position"], "bypass")

    def test_3_quits_with_the_terminal_as_it_was(self):
        self.t.send(b"q")
        code, before, after = self.t.finish()
        self.assertEqual((code, after), (0, before))


@unittest.skipIf(browser.missing(), browser.missing())
class Together(Tui):
    """rxd-tui and the page at once, on one receiver, taking turns."""

    def test_each_follows_the_other(self):
        with browser.Browser() as chrome:
            p = chrome.page(self.rig.url + "/")
            p.until("document.querySelector('#conn').innerText.includes('Connected')")
            p.click(".tab[data-view=manual]")
            self.view("3")
            for a, b in ((("7.2", 7200000), ("105.3", 105300000)), (("146.52", 146520000), ("93.3", 93300000))):
                self.tune(a[0])
                self.rxd(freq=a[1])
                p.until("document.querySelector('#fM').innerText.startsWith('%s')" % a[0])
                p.type("#fin", b[0])
                self.rxd(freq=b[1], mode="WFM")
                self.shows(b[0])
                self.stays(3, freq=b[1])        # neither puts back what it had
                self.keys("m")                  # WFM's next is USB
                self.rxd(mode="USB")
                p.until("document.querySelector('#modes [data-m=USB]').getAttribute('aria-pressed') === 'true'")
            self.view("2")
            p.click(".tab[data-view=listen]")
            p.click_text("#lPickL button", "93.3 FM")
            self.rxd(25, profile="fm-93.3", freq=93300000)
            self.says("93.3 FM", 20)
            self.says("● RX", 20)
            self.view("3")
            self.tune("105.3")
            self.rxd(freq=105300000)
            p.until("document.querySelector('#hFreq').innerText.startsWith('105.3')", 20)
            self.assertEqual(p.errors, [])


if __name__ == "__main__":
    unittest.main()
