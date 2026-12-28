"""The web UI from end to end: a real Chrome clicking the real page, served by
a real rxd on a synthetic signal (live.py, browser.py). Each class keeps one
receiver and one page for all its tests, so every feature is used after others
have been, not only from a fresh start, and the transition tests go from each
state to each other. What's checked is rxd's own status as well as the page.

Skipped without Chrome, unless RXD_E2E=1 says it has to be there (CI).
"""
import json
import os
import tempfile
import time
import unittest

import _paths
import browser
import live
import map_mock
from test_rxd_tui import js8_lines, wspr_lines

# Ahead of the page's own script: what fetch() answers can be replaced, held
# up or refused, by path. hook[path] is {status, doc}, {delay} or {fail}.
HOOK = """
window.hook = {}; window.sent = [];
{ const real = window.fetch;
  window.fetch = async (url, init) => {
    const u = new URL(url, location.href), path = u.pathname.replace('/api/v1/', ''), post = !!(init && init.body);
    if (post) window.sent.push([path, JSON.parse(init.body)]);
    const h = window.hook[(post ? 'POST ' : '') + path];
    if (!h) return real(url, init);
    if (h.delay) await new Promise((ok, no) => { setTimeout(ok, h.delay);
      if (init && init.signal) init.signal.addEventListener('abort', () => no(new DOMException('aborted', 'AbortError'))); });
    if (h.fail) throw new TypeError('Failed to fetch');
    if (h.merge) { const r = await real(url, init), d = await r.json(); for (const k in h.merge) d[k] = Object.assign({}, d[k], h.merge[k]); return new Response(JSON.stringify(d), {status: r.status}); }
    if (h.doc === undefined) return real(url, init);
    let d = h.doc; const after = +u.searchParams.get('after');
    if (d.lines) d = Object.assign({}, d, {lines: d.lines.filter(l => l.seq > after)});
    return new Response(JSON.stringify(d), {status: h.status || 200, headers: {'Content-Type': 'application/json'}});
  }; }
"""
CANVAS = "(c => { const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data; let h = 0; " \
         "for (let i = 0; i < d.length; i += 41) h = (h * 31 + d[i]) | 0; return h; })(document.getElementById('%s'))"


@unittest.skipIf(browser.missing(), browser.missing())
class Web(unittest.TestCase):
    RIG = {"profile": "fm-105.3", "switch": "bypass"}
    PAGE = {}
    longMessage = True

    @classmethod
    def setUpClass(cls):
        cls.rig = live.Live(**cls.RIG)
        cls.addClassCleanup(cls.rig.close)
        cls.chrome = browser.Browser()
        cls.addClassCleanup(cls.chrome.close)
        cls.p = cls.chrome.page(cls.rig.url + "/", before=HOOK, **cls.PAGE)
        cls.p.until("document.querySelector('#conn').innerText.includes('Connected')")

    def setUp(self):
        self.p.js("window.hook = {}; window.sent = []; 0")
        self.p.errors.clear()
        self.p.js("document.querySelector('#swConf').hidden || document.querySelector('#swConfNo').click(); 0")

    def tearDown(self):
        self.p.js("window.hook = {}; 0")
        self.assertEqual(self.p.errors, [])     # nothing threw, whatever was clicked

    # what rxd says, once it says it
    def rxd(self, seconds=6.0, **want):
        def ok():
            s = self.rig.status()
            return all(abs(s[k] - v) < 0.06 if isinstance(v, float) and s[k] is not None else s[k] == v
                       for k, v in want.items())
        if not self.rig.wait(ok, seconds):
            s = self.rig.status()
            self.fail("rxd has %s, not %s" % ({k: s.get(k) for k in want}, want))

    def stays(self, seconds=3.0, **want):
        """want holds, on rxd and on the page's dial, past the page's own hold times."""
        if "freq" in want:
            self.shows(want["freq"])
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.rxd(0.1, **want)
            if "freq" in want:
                self.assertEqual(self.dial(), want["freq"])
            time.sleep(0.2)

    def dial(self):
        """The dial as the page shows it, in Hz."""
        t = (self.p.text("#fM") or "") + (self.p.text("#fH") or "")
        whole, _, frac = "".join(t.split()).partition(".")
        return int(whole) * 1000000 + int(frac.ljust(6, "0"))

    def shows(self, hz, seconds=3):
        """The page has caught up with rxd, which another client may have tuned."""
        self.assertTrue(self.rig.wait(lambda: self.dial() == hz, seconds), self.dial())
        time.sleep(0.6)

    def station(self, name, desc, flip=None):
        """Pick a station; flip is what the switch question is answered with."""
        if self.rig.status()["profile"] == name:
            return
        self.p.click_text("#lPickL button", desc)
        if flip:
            self.says("#swConfT", "Flip the Ham It Up to " + flip)
            self.p.click("#swConfOk")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["profile"] == name, 25), self.rig.log()[-800:])
        self.p.until("document.querySelector('#sw').hidden && document.querySelector('#conn').innerText.includes('Connected')", 25)

    def view(self, v):
        self.p.click(".tab[data-view=%s]" % v)
        self.p.until("document.querySelector('.tab[data-view=%s]').getAttribute('aria-current') === 'page'" % v)

    def tune(self, text):
        self.p.type("#fin", text)

    def mode(self, m):
        self.p.click("#modes [data-m=%s]" % m)

    def says(self, sel, text, seconds=10):
        try:
            self.p.until("(document.querySelector(%s) || {innerText: ''}).innerText.toLowerCase().includes(%s)"
                         % (json.dumps(sel), json.dumps(text.lower())), seconds)
        except AssertionError as e:
            raise AssertionError("%s\n%s says %r; audio %s; rxd %s" % (
                e, sel, self.p.text(sel), self.p.js("window.rxdAudio ? [rxdAudio.playing, rxdAudio.retry, rxdAudio.err,"
                " rxdAudio.ctx && rxdAudio.ctx.state] : null"), self.rig.tuning())) from None

    def sent(self, path="tune"):
        return [b for p, b in self.p.js("window.sent") if p == path]


class Manual(Web):
    def setUp(self):
        super().setUp()
        self.view("manual")

    def test_typed_frequencies_in_every_form(self):
        for text, hz in (("7.078", 7078000), ("14074", 14074000), ("7078000", 7078000), ("146.52", 146520000),
                         ("105.3", 105300000), ("7078k", 7078000), ("7.078M", 7078000), ("0.82", 820000),
                         ("162.55 MHz", 162550000), ("1700", 1700000000)):
            with self.subTest(text):
                self.tune(text)
                if text == "1700":     # MHz or kHz: whichever, the dial and rxd agree
                    time.sleep(0.8)
                    self.assertEqual(self.dial(), self.rig.status()["freq"])
                    continue
                self.rxd(freq=hz)
                self.assertEqual(self.dial(), hz)

    def test_what_isnt_a_frequency_changes_nothing(self):
        self.tune("7.2")
        self.rxd(freq=7200000)
        for text, why in (("", "Type a frequency first"), ("abc", "Not a frequency"), ("5000000000", "Out of range"),
                          ("0.05", "Out of range")):
            with self.subTest(text):
                self.tune(text)
                self.says("#msg", why)
                self.stays(0.5, freq=7200000)

    def test_from_every_mode_and_band_to_every_other_and_it_stays(self):
        """Typed 105.3 from anywhere is 105.3, on broadcast FM, and doesn't snap back."""
        places = [("21.2", 21200000), ("0.82", 820000), ("146.52", 146520000), ("7.2", 7200000)]
        for text, hz in places:
            for m in ("USB", "LSB", "AM", "FM", "WFM"):
                with self.subTest("from %s %s" % (text, m)):
                    self.tune(text)
                    self.rxd(freq=hz)
                    self.p.js("document.querySelector('#modes [data-m=%s]').click()" % m)
                    self.rxd(mode=m)
                    self.tune("105.3")
                    self.rxd(freq=105300000, mode="WFM")
                    self.assertTrue(self.p.pressed("#modes [data-m=WFM]"))
                    self.stays(0.6, freq=105300000, mode="WFM")
        self.stays(4, freq=105300000, mode="WFM")
        for text, hz in places + [("93.3", 93300000)]:      # and back out again
            self.tune(text)
            self.rxd(freq=hz)
        self.stays(3, freq=93300000, mode="WFM")

    def test_every_mode_to_every_other(self):
        modes = ["USB", "LSB", "AM", "FM", "WFM"]
        self.tune("7.2")
        for a in modes:
            for b in modes:
                if a != b:
                    self.p.js("document.querySelector('#modes [data-m=%s]').click()" % a)
                    self.mode(b)
                    self.rxd(mode=b, freq=7200000)
                    self.assertTrue(self.p.pressed("#modes [data-m=%s]" % b))
        self.assertEqual(self.p.text("#modes [data-m=FM]"), "NFM")      # never plain "FM"

    def test_steps_buttons_and_arrow_keys(self):
        self.tune("7.2")
        self.rxd(freq=7200000)
        at = 7200000
        for step in (10, 100, 1000, 5000, 12500, 100000, 1000000):
            with self.subTest(step):
                self.p.click('#steps [data-s="%d"]' % step)
                self.p.click("#up")
                at = (at // step + 1) * step
                self.rxd(freq=at)
                self.p.click("#dn")
                at -= step
                self.rxd(freq=at)
        self.p.js("document.activeElement.blur()")
        self.p.key("ArrowDown")                 # 1 MHz -> 100 kHz
        self.assertTrue(self.p.pressed('#steps [data-s="100000"]'))
        self.p.key("ArrowRight")
        self.rxd(freq=at + 100000)
        self.p.key("ArrowLeft")
        self.rxd(freq=at)
        self.p.key("ArrowUp")
        self.assertTrue(self.p.pressed('#steps [data-s="1000000"]'))
        self.p.click("#fin")                    # arrows in the box edit it, not the radio
        self.p.key("ArrowRight")
        self.stays(0.5, freq=at)
        for _ in range(12):                     # quick presses all count
            self.p.js("document.querySelector('#up').click()")
        self.rxd(freq=at + 12000000)
        self.p.click('#steps [data-s="1000"]')

    def test_wheel_over_the_dial(self):
        self.tune("7.2")
        self.rxd(freq=7200000)
        self.p.click('#steps [data-s="1000"]')
        self.p.wheel("#freq", dy=-120)
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["freq"] != 7200000, 5))
        time.sleep(0.7)
        self.assertEqual(self.dial(), self.rig.status()["freq"])

    def test_levels(self):
        self.tune("7.2")
        self.mode("AM")
        self.rxd(mode="AM")
        self.p.slide("#bw", 8000)
        self.rxd(bandwidth=8000)
        self.says("#bwV", "8 kHz")
        self.p.slide("#gain", 2)
        self.rxd(gain_db=16.6, gain_auto=False)
        self.assertTrue(self.p.pressed("#gAutoOff"))
        self.p.click("#gAutoOn")
        self.rxd(gain_auto=True)
        self.p.click("#gAutoOff")
        self.rxd(gain_auto=False)
        self.p.slide("#vol", 500)
        self.rxd(volume=1.0)
        self.says("#volV", "100 %")
        self.mode("USB")                        # each mode has a bandwidth of its own
        self.rxd(mode="USB")
        self.assertLessEqual(self.rig.status()["bandwidth"], 4000)
        self.rxd(volume=1.0, gain_db=16.6)      # and leaves the rest alone
        self.p.slide("#vol", 0)
        self.rxd(volume=0.0)

    def test_audio_clean_up(self):
        self.tune("146.52")
        self.mode("FM")
        self.rxd(mode="FM")
        self.p.until("!document.querySelector('#audioCard').hidden")
        time.sleep(1)
        if not self.rig.status()["audio"]["auto"]:
            self.p.click("#auGrid [data-k=auto]")
        for k in ("nr", "filter", "norm", "limit", "squelch"):
            with self.subTest(k):
                was = self.rig.status()["audio"][k]
                self.p.click("#auGrid [data-k=%s]" % k)
                self.assertTrue(self.rig.wait(lambda: self.rig.status()["audio"][k] == (not was), 5))
                self.p.click("#auGrid [data-k=%s]" % k)
                self.assertTrue(self.rig.wait(lambda: self.rig.status()["audio"][k] == was, 5))
        self.p.click("#auGrid [data-k=auto]")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["audio"]["auto"] is False, 5))
        self.p.until("document.querySelector('#auGrid [data-k=nr]').disabled")
        self.p.click("#auGrid [data-k=auto]")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["audio"]["auto"] is True, 5))
        self.mode("AM")                         # squelch is for NFM only
        self.p.until("document.querySelector('#auGrid [data-k=squelch]').hidden")

    def test_spectrum_tap_zoom_browse_and_back(self):
        self.tune("7.2")
        self.mode("AM")
        self.rxd(freq=7200000, mode="AM")
        if self.p.pressed("#hlTog"):
            self.p.click("#hlTog")
        self.p.until("document.querySelector('#zoomV').innerText.includes('kHz')")
        time.sleep(0.8)
        self.p.click("#spec", fx=0.75)
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["freq"] > 7205000, 5))
        self.p.click("#wf", fx=0.2)
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["freq"] < 7150000, 5))
        self.shows(self.rig.status()["freq"])
        full = self.p.text("#zoomV")
        self.p.click("#zoomIn")
        self.p.until("document.querySelector('#zoomV').innerText !== %s" % json.dumps(full))
        self.p.click("#zoomOut")
        self.p.until("document.querySelector('#zoomV').innerText === %s" % json.dumps(full))
        at = self.rig.status()["freq"]
        for _ in range(4):                      # browse sideways: the radio stays put
            self.p.wheel("#spec", dx=250)
        self.p.until("!document.querySelector('#backTune').hidden")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["view_hz"], 6), self.sent()[-4:])
        self.assertEqual(self.rig.status()["freq"], at)
        self.p.click("#backTune")
        self.rxd(view_hz=None)
        self.p.until("document.querySelector('#backTune').hidden")
        self.p.wheel("#spec", dy=-200, fx=0.5)  # and zooms about the pointer
        self.p.until("document.querySelector('#zoomV').innerText !== %s" % json.dumps(full))
        self.p.js("document.querySelector('#zoomOut').click()")
        self.p.click("#hlTog")

    def test_browsed_away_then_typed_shows_the_new_frequency(self):
        self.tune("7.2")
        self.mode("AM")
        self.rxd(freq=7200000, mode="AM")
        time.sleep(0.8)
        for _ in range(4):
            self.p.wheel("#spec", dx=250)
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["view_hz"], 6))
        self.tune("105.3")
        self.rxd(freq=105300000, mode="WFM", view_hz=None)
        self.p.until("document.querySelector('#backTune').hidden")
        s = self.rig.wait(lambda: (lambda x: x if x["start_hz"] < 105.3e6 < x["stop_hz"] else None)
                          (self.rig.get("spectrum")), 6)
        self.assertTrue(s, "the spectrum is still where it was browsed to")
        self.stays(2.5, freq=105300000)

    def test_a_highlighted_signal_tunes_and_undo_goes_back(self):
        self.tune("7.2")
        self.mode("AM")
        self.rxd(freq=7200000, mode="AM")
        time.sleep(1)
        sp = self.rig.get("spectrum")
        lo, hi = sp["start_hz"], sp["stop_hz"]
        sig = {"kind": "AM", "freq": 7230000, "mode": "AM", "bandwidth": 6000, "lo_hz": 7227000, "hi_hz": 7233000,
               "low_hz": 7227000, "high_hz": 7233000, "center_hz": 7230000, "bandwidth_hz": 6000,
               "on": True, "snr_db": 30, "tune": {"freq": 7230000, "mode": "AM", "bandwidth": 6000}}
        self.p.js("window.hook.spectrum = {doc: %s}; 0" % json.dumps(dict(sp, signals=[sig], seq=sp["seq"] + 100000)))
        time.sleep(0.8)
        self.p.click("#spec", fx=(7230000 - lo) / (hi - lo))
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["freq"] != 7200000, 5))
        if self.p.shown("#snapUndo"):
            self.assertEqual(self.dial(), 7230000)
            self.p.click("#snapUndo")
            self.rxd(freq=7200000, mode="AM")
        else:
            self.fail("the tap didn't take the highlighted signal")

    def test_waterfall_contrast(self):
        self.p.slide("#wfFloor", 8)
        self.says("#wfFloorV", "8 dB")
        self.p.slide("#wfSpan", 60)
        self.says("#wfSpanV", "60 dB")
        self.assertFalse(self.p.pressed("#wfAuto"))
        self.p.click("#wfAuto")
        self.says("#wfFloorV", "Auto")
        self.assertTrue(self.p.pressed("#wfAuto"))

    def test_the_spectrum_and_waterfall_keep_drawing(self):
        for c in ("spec", "wf"):
            a = self.p.js(CANVAS % c)
            self.p.until("%s !== %d" % (CANVAS % c, a))

    def test_receiver_facts(self):
        self.says("#sRx", "eceiving")
        self.says("#sCpu", "%")
        self.p.until("document.querySelector('#sDrop').innerText !== '—'")

    def test_a_profile_from_the_list(self):
        self.tune("21.2")
        self.p.js("document.querySelectorAll('#aPickL details').forEach(d => d.open = true)")
        self.p.click_text("#aPickL button", "93.3")
        self.rxd(25, profile="fm-93.3", freq=93300000, mode="WFM")
        self.p.until("document.querySelector('#conn').innerText.includes('Connected')", 20)
        self.tune("105.3")                      # tuning works on from there
        self.rxd(freq=105300000)
        self.stays(3, freq=105300000, profile="fm-93.3")

    def test_refused_and_unreachable_tunes_say_so(self):
        self.tune("7.2")
        self.rxd(freq=7200000)
        self.p.js("window.hook['POST tune'] = {status: 400, doc: {error: 'no such thing'}}; 0")
        self.tune("105.3")
        self.says("#msg", "no such thing")
        self.p.until("document.querySelector('#fM').innerText.startsWith('7.2')")
        self.p.js("window.hook['POST tune'] = {fail: true}; 0")
        self.tune("105.3")
        self.says("#msg", "✕")
        self.p.js("window.hook = {}; 0")
        self.tune("105.3")                      # and the next one works
        self.rxd(freq=105300000, mode="WFM")
        self.p.until("document.querySelector('#msg').hidden || !document.querySelector('#msg').innerText.includes('✕')")

    def test_a_slow_answer_doesnt_snap_the_dial_back(self):
        self.tune("7.2")
        self.rxd(freq=7200000)
        time.sleep(2.2)
        self.p.js("window.hook['POST tune'] = {delay: 3000}; 0")
        self.tune("105.3")
        end = time.monotonic() + 5
        while time.monotonic() < end:
            self.assertEqual(self.dial(), 105300000)
            time.sleep(0.1)
        self.rxd(freq=105300000, mode="WFM")

    def test_tuned_from_somewhere_else(self):
        """Another phone or rxd-tui tunes: the page follows, and can tune on."""
        self.tune("7.2")
        self.rxd(freq=7200000)
        time.sleep(1)
        self.rig.post("tune", {"freq": 146520000, "mode": "FM"})
        self.p.until("document.querySelector('#fM').innerText.startsWith('146.52')")
        self.p.until("document.querySelector('#modes [data-m=FM]').getAttribute('aria-pressed') === 'true'")
        self.tune("105.3")
        self.stays(3, freq=105300000)


class Settings(Web):
    def test_appearance_and_colours_last_a_reload(self):
        p = self.p
        p.click("#setBtn")
        self.assertTrue(p.shown("#setDlg"))
        for t in ("dark", "light", "auto", "dark"):
            p.click("#appear [data-t=%s]" % t)
            self.assertEqual(p.js("document.documentElement.dataset.theme"), t)
        maps = p.js("[...document.querySelectorAll('#wfMaps button')].map(b => b.dataset.m)")
        self.assertGreaterEqual(len(maps), 2)
        for m in maps[::-1] + maps:
            p.click("#wfMaps [data-m=%s]" % m)
            self.assertTrue(p.pressed("#wfMaps [data-m=%s]" % m))
        p.key("Escape")
        self.assertFalse(p.shown("#setDlg"))
        p.reload()
        self.assertEqual(p.js("document.documentElement.dataset.theme"), "dark")
        p.click("#setBtn")
        self.assertTrue(p.pressed("#wfMaps [data-m=%s]" % maps[-1]))
        self.says("#ver", self.rig.status()["version"])
        p.click("#setX")
        self.assertFalse(p.shown("#setDlg"))

    def test_the_view_the_step_and_manual_last_a_reload(self):
        p = self.p
        self.view("manual")
        p.click('#steps [data-s="100"]')
        p.reload()
        p.until("!!document.querySelector('.tab[data-view=manual][aria-current=page]')")
        self.assertTrue(p.pressed('#steps [data-s="100"]'))
        p.click('#steps [data-s="1000"]')
        self.view("listen")

    def test_every_view_to_every_other(self):
        views = ("digital", "listen", "manual", "find")
        at = self.rig.tuning()
        for a in views:
            for b in views:
                self.view(a)
                self.view(b)
                self.assertTrue(self.p.shown({"digital": "#jPick", "listen": "#lPick", "manual": "#ctl",
                                              "find": "#find"}[b]), "%s to %s" % (a, b))
        self.assertEqual(self.rig.tuning(), at)     # looking around tunes nothing
        self.view("listen")

    def test_the_page_asks_only_this_rxd(self):
        for _, url, _ in self.p.requests:
            self.assertTrue(url.startswith((self.rig.url, "data:", "blob:")), url)


class Listen(Web):
    RIG = dict(Web.RIG, env={"RXD_NRSC5": _paths.FAKE_NRSC5})

    def setUp(self):
        super().setUp()
        self.view("listen")

    def test_every_station_to_every_other(self):
        want = {"fm-93.3": ("93.3 FM", 93300000, "WFM", "BYPASS"), "fm-105.3": ("105.3 FM", 105300000, "WFM", "BYPASS"),
                "dcara": ("DCARA", 146920000, "FM", "BYPASS"), "am-820": ("820 AM", 820000, "AM", "UPCONVERT")}
        for name in ("fm-93.3", "dcara", "am-820", "fm-105.3", "am-820", "dcara", "fm-105.3", "fm-93.3"):
            with self.subTest(name):
                desc, hz, mode, side = want[name]
                sw = self.rig.status()["upconverter"]["position"]
                self.station(name, desc, side if sw != side.lower() else None)
                self.rxd(freq=hz, mode=mode)
                self.says("#hTitle", desc)

    def test_a_station_tuned_away_from_is_itself_when_picked_again(self):
        """105.3 FM left on 21.2 MHz is 105.3 FM when it's picked, whichever way."""
        for again in ("same", "other"):
            with self.subTest(again):
                sw = self.rig.status()["upconverter"]["position"]
                self.station("fm-105.3", "105.3 FM", None if sw == "bypass" else "BYPASS")
                self.view("manual")
                self.shows(105300000)
                self.tune("21.2")
                self.mode("AM")
                self.rxd(freq=21200000, mode="AM")
                self.view("listen")
                if again == "other":
                    self.station("fm-93.3", "93.3 FM")
                    self.station("fm-105.3", "105.3 FM")
                else:
                    self.assertEqual(self.rig.post("profile", {"name": "fm-105.3"})[0], 200)
                self.rxd(freq=105300000, mode="WFM")
                self.view("manual")
                self.stays(2.5, freq=105300000, mode="WFM")

    def test_cancelling_the_switch_question_changes_nothing(self):
        sw = self.rig.status()["upconverter"]["position"]
        self.station("fm-105.3", "105.3 FM", None if sw == "bypass" else "BYPASS")
        for how in ("#swConfNo", "Escape"):
            self.p.click_text("#lPickL button", "820 AM")
            self.p.until("!document.querySelector('#swConf').hidden")
            self.p.click(how) if how[0] == "#" else self.p.key(how)
            self.assertTrue(self.p.js("document.querySelector('#swConf').hidden"))
        self.assertEqual(self.rig.status()["profile"], "fm-105.3")

    def test_bandwidth_and_squelch(self):
        sw = self.rig.status()["upconverter"]["position"]
        self.station("dcara", "DCARA", None if sw == "bypass" else "BYPASS")
        for i, hz in enumerate((8000, 12500, 16000)):
            self.p.click('#bwP [data-i="%d"]' % i)
            self.rxd(bandwidth=hz)
        self.p.click("#sqOn")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["squelch"] is not None, 5))
        self.p.slide("#sq", -55)
        self.rxd(squelch=-55.0)
        self.p.click("#sqAuto")
        self.rxd(squelch=None)
        self.assertTrue(self.rig.status()["audio"]["squelch"])
        self.p.click("#sqOff")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["audio"]["squelch"] is False, 5))
        self.p.click("#auOff")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["audio"]["auto"] is False, 5))
        self.p.click("#auOn")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["audio"]["auto"] is True, 5))
        self.station("fm-105.3", "105.3 FM")
        self.assertFalse(self.p.shown("#sqSl"))     # NFM's only
        for i, hz in enumerate((100000, 150000, 200000)):
            self.p.click('#bwP [data-i="%d"]' % i)
            self.rxd(bandwidth=hz)
        self.p.click('#bwP [data-i="1"]')

    def test_hd_radio(self):
        sw = self.rig.status()["upconverter"]["position"]
        self.station("fm-105.3", "105.3 FM", None if sw == "bypass" else "BYPASS")
        self.p.until("!document.querySelector('#hd').hidden && !document.querySelector('#hdOn').hidden")
        self.p.js("""window.hook.status = {merge: {hd: {state: 'digital', reason: '', title: 'A Song', artist: 'A Band',
            station: 'WXYZ', programs: [{program: 0, type: 'Rock'}, {program: 1, type: 'Jazz'}].map(p =>
            Object.assign(p, {name: 'HD' + (p.program + 1)}))}}}; 0""")
        self.says("#hdSt", "digital")
        self.says("#hdNow", "A Song — A Band · WXYZ")
        self.p.click('#hdProg [data-p="1"]')
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["hd"]["program"] == 1, 5))
        self.p.click('#hdProg [data-p="0"]')
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["hd"]["program"] == 0, 5))
        self.p.js("window.hook = {}; 0")
        self.p.click("#hdOn")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["hd"]["enabled"] is False, 5))
        self.says("#hdSt", "HD off")
        self.p.click("#hdOn")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["hd"]["enabled"] is True, 5))

    def test_sound_here_plays_on_through_modes_stations_and_views(self):
        p = self.p
        sw = self.rig.status()["upconverter"]["position"]
        self.station("fm-105.3", "105.3 FM", None if sw == "bypass" else "BYPASS")
        p.click("#listen")
        self.says("#aState", "● Listening", 15)
        self.rxd(listeners=1)
        for v in ("manual", "listen"):
            self.view(v)
            self.says("#aState", "● Listening")
        for v in ("digital", "find"):           # nothing there to stop it with, so it stops
            self.view(v)
            self.rxd(listeners=0)
            self.view("listen")
            self.says("#aState", "Not listening")
            p.click("#listen")
            self.says("#aState", "● Listening", 15)
        p.slide("#pvol", 40)
        self.says("#pvolV", "40 %")
        self.view("manual")
        self.tune("7.2")                        # WFM to AM: another audio rate
        self.mode("AM")
        self.rxd(mode="AM")
        self.says("#aState", "● Listening", 15)
        self.tune("105.3")
        self.rxd(mode="WFM")
        self.says("#aState", "● Listening", 15)
        self.view("listen")
        self.station("fm-93.3", "93.3 FM")      # rxd stops and another starts
        n = p.js("window.rxdAudio.bytes")
        self.says("#aState", "● Listening", 20)
        p.until("window.rxdAudio.bytes > %d" % (n + 20000), 20)
        p.click("#listen")
        self.says("#aState", "Not listening")
        self.rxd(listeners=0)

    def test_the_speaker_mutes_and_comes_back_as_loud(self):
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["volume"] == 0, 3))
        self.p.click("#mute")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["volume"] > 0, 5))
        v = self.rig.status()["volume"]
        self.p.click("#mute")
        self.rxd(volume=0.0)
        self.p.click("#mute")
        self.rxd(volume=float(v))
        self.p.click("#mute")
        self.rxd(volume=0.0)


class Digital(Web):
    RIG = {"profile": "wspr", "switch": "upconvert", "station": dict(
        json.load(open(_paths.STATION, encoding="utf-8")), call="KA1PID", grid="FN42")}

    def setUp(self):
        super().setUp()
        self.view("digital")

    def bands(self):
        return self.rig.get("bands")["config"]

    def conf(self, **want):
        self.assertTrue(self.rig.wait(lambda: all(self.bands()[k] == v for k, v in want.items()), 8),
                        "%s, not %s" % (self.bands(), want))

    def settled(self):
        self.p.until("document.querySelector('#sw').hidden && document.querySelector('#conn').innerText"
                     ".includes('Connected') && !document.querySelector('#jPickL button:disabled')", 30)

    def test_bands_by_hand_in_both_modes(self):
        for mode, band, name in (("JS8", "40 m", "js8"), ("WSPR", "20 m", "wspr-20m"), ("WSPR", "40 m", "wspr"),
                                 ("JS8", "20 m", "js8-20m"), ("WSPR", "40 m", "wspr")):
            with self.subTest(name):
                self.settled()
                if self.rig.status()["profile"] == name:    # on now: a label, not a button
                    self.p.until("!document.querySelector('%s').hidden" % ("#js8" if mode == "JS8" else "#wspr"))
                    continue
                self.p.click_text("#jPickL .row2 button", mode)
                self.p.click_text("#jPickL .bgrid button", band)
                self.assertTrue(self.rig.wait(lambda: self.rig.status()["profile"] == name, 25))
                self.settled()
                self.conf(plan="manual")
                self.p.until("!document.querySelector('%s').hidden" % ("#js8" if mode == "JS8" else "#wspr"))

    def test_band_plan_settings(self):
        self.settled()
        self.p.click("#bpMore")
        self.p.click("#bpDwUp")
        self.conf(dwell_min=8)
        self.p.until("!document.querySelector('#bpDwDn').disabled")
        self.p.click("#bpDwDn")
        self.conf(dwell_min=6)
        for m in (15, 30, 120, 60):
            self.p.until("!document.querySelector('#bpEvery [data-m=\"%d\"]').disabled" % m)
            self.p.click('#bpEvery [data-m="%d"]' % m)
            self.conf(every_min=m)
        self.p.click_text("#bpBands button", "2190 m")
        self.assertTrue(self.rig.wait(lambda: "2190m" not in (self.bands()["bands"] or ["2190m"]), 5))
        self.p.click("#bpDef")
        self.assertTrue(self.rig.wait(lambda: self.bands()["bands"] is None or "2190m" in self.bands()["bands"], 5))
        self.p.click("#bpMore")
        self.assertFalse(self.p.shown("#bpSet"))

    def test_auto_then_a_hand_tune_stays_where_it_was_put(self):
        """The band plan mustn't take the radio back from someone who tuned it."""
        self.settled()
        self.p.click("#bpAuto")
        self.conf(plan="auto")
        time.sleep(1.5)
        self.p.until("document.querySelector('#sw').hidden", 30)
        self.rig.wait(lambda: self.rig.status()["running"], 20)
        self.settled()
        self.view("manual")
        self.tune("105.3")
        self.rxd(freq=105300000, mode="WFM")
        self.conf(plan="manual")
        self.stays(5, freq=105300000, mode="WFM")
        self.view("digital")
        self.says("#bpWhy", "Manual")
        name = self.rig.status()["profile"]     # and the band it left is still that band
        self.rig.post("profile", {"name": "js8" if name != "js8" else "wspr", "switch": "upconvert"})
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["profile"] != name, 25))
        row = next(p for p in self.rig.get("profiles")["profiles"] if p["name"] == name)
        self.assertLess(row["freq"], 60e6)
        self.assertTrue(row["band"])

    def test_scan_and_what_auto_listens_for(self):
        self.settled()
        self.p.click("#bpAuto")
        self.conf(plan="auto")
        for sel, mode in (("#bpJs8", "js8"), ("#bpWspr", "wspr")):
            self.p.until("!document.querySelector('%s').disabled && document.querySelector('#sw').hidden" % sel, 30)
            self.p.click(sel)
            self.conf(mode=mode)
            self.assertTrue(self.rig.wait(lambda: self.rig.status()["decoder"] == mode, 30))
            self.settled()
        self.p.click("#bpMore")
        self.p.until("!document.querySelector('#bpScan').disabled", 20)
        self.p.click("#bpScan")
        self.assertTrue(self.rig.wait(lambda: self.rig.get("bands")["status"]["phase"] == "scan", 15))
        self.p.click("#bpMore")
        self.p.until("!document.querySelector('#bpMan').disabled && document.querySelector('#sw').hidden", 30)
        self.p.click("#bpMan")
        self.conf(plan="manual")

    def test_reporting_to_wsprnet(self):
        self.settled()
        if self.rig.status()["decoder"] != "wspr":
            self.rig.post("profile", {"name": "wspr"})
            self.assertTrue(self.rig.wait(lambda: self.rig.status()["profile"] == "wspr", 25))
        self.p.until("!document.querySelector('#wRepSl').hidden", 20)
        for sel, on in (("#wRepOff", False), ("#wRepOn", True), ("#wRepOff", False)):
            self.p.until("!document.querySelector('%s').disabled" % sel)
            self.p.click(sel)
            self.assertTrue(self.rig.wait(lambda: self.rig.status()["wspr"]["report"]["enabled"] is on, 5))

    def test_decodes_filter_and_map(self):
        p = self.p
        stations = {"me": {"grid": "FN42", "lat": 42.5, "lon": -71}, "hours": 24.0, "decoder": "wspr",
                    "no_grid": {"js8": 1, "wspr": 0},
                    "stations": [{"call": "K1ABC", "grid": "FN31", "lat": 41.5, "lon": -73, "mode": "WSPR", "decoder": "wspr",
                                  "snr": -18, "time": "2026-11-06T12:12:00Z", "last": "2026-11-06T12:12:00Z",
                                  "km": 190, "count": 3, "freq": 7040000}]}
        for prof, box, filt, clear, doc in (
                ("wspr", "#wList", "#wFilter", "#wClear", wspr_lines()), ("js8", "#jList", "#jFilter", "#jClear", js8_lines())):
            with self.subTest(prof):
                self.settled()
                p.js("window.hook = {js8: {doc: %s}, wspr: {doc: %s}, stations: {doc: %s}}; 0" % (
                    json.dumps({"seq": 30, "lines": js8_lines()}), json.dumps({"seq": 12, "lines": wspr_lines()}),
                    json.dumps(stations)))
                other = "js8" if prof == "wspr" else "wspr"
                self.rig.post("profile", {"name": other})       # a fresh list, by way of the other
                self.assertTrue(self.rig.wait(lambda: self.rig.status()["profile"] == other, 25))
                self.rig.post("profile", {"name": prof})
                self.assertTrue(self.rig.wait(lambda: self.rig.status()["profile"] == prof, 25))
                p.until("document.querySelectorAll('%s li').length === %d" % (box, len(doc)), 25)
                shown = "[...document.querySelectorAll('%s li')].filter(e => !e.hidden).length" % box
                p.type(filt, "k1abc", enter=False)
                n = sum("K1ABC" in json.dumps(x) for x in doc)
                p.until("%s === %d" % (shown, n))
                p.click(clear)
                p.until("%s === %d" % (shown, len(doc)))
        if not p.shown("#mapBody"):
            p.click("#mapTog")
        p.until("!document.querySelector('#mapBody').hidden")
        for b in ("#mIn", "#mIn", "#mOut", "#mFit", "#mPath", "#mPath"):
            a = p.js(CANVAS % "mCan")
            p.click(b)
            p.until("%s !== %d" % (CANVAS % "mCan", a)) if b in ("#mIn", "#mOut") else None
        p.drag("#mapV", 60, 20)
        p.click("#mapTog")
        self.assertFalse(p.shown("#mapBody"))


class Switch(Web):
    RIG = {"profile": "fm-105.3", "switch": None}

    def test_1_asked_once_and_answered(self):
        self.p.until("!document.querySelector('#swAsk').hidden")
        self.view("manual")
        self.tune("93.3")                       # not knowing doesn't stop anyone tuning
        self.rxd(freq=93300000)
        self.p.click("#swAskBy")
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["upconverter"]["position"] == "bypass", 5))
        self.p.until("document.querySelector('#swAsk').hidden")

    def test_2_change_and_cancel(self):
        self.p.click("#hiuC")
        self.p.click("#swAskX")
        self.assertEqual(self.rig.status()["upconverter"]["position"], "bypass")
        for sel, pos in (("#swAskUp", "upconvert"), ("#swAskBy", "bypass")):
            self.p.click("#hiuC")
            self.p.click(sel)
            self.assertTrue(self.rig.wait(lambda: self.rig.status()["upconverter"]["position"] == pos, 5))

    def test_3_tuning_across_the_switch_says_which_way_it_has_to_be(self):
        self.view("manual")
        self.tune("7.2")
        self.rxd(freq=7200000)
        self.p.until("!document.querySelector('#hiu').hidden")
        self.says("#hiu", "UPCONVERT")
        self.tune("105.3")
        self.rxd(freq=105300000)
        self.p.until("document.querySelector('#hiu').hidden")

    def test_4_rxd_goes_away_and_comes_back(self):
        self.view("manual")
        self.rig.radio("off")
        self.p.until("!document.querySelector('#down').hidden", 15)
        self.p.until("document.querySelector('#ctl').disabled")
        self.rig.radio("resume", check=True)
        self.p.until("document.querySelector('#down').hidden && !document.querySelector('#ctl').disabled", 20)
        self.tune("105.3")
        self.rxd(freq=105300000, mode="WFM")
        self.stays(3, freq=105300000)

    def test_5_switched_from_a_terminal(self):
        self.rig.radio("fm-93.3", check=True)
        self.says("#hTitle", "93.3", 15)
        self.view("manual")
        self.tune("105.3")
        self.stays(3, freq=105300000)


class SwitchTrouble(Web):
    """What's said when a switch of station or band can't just happen."""
    RIG = {"profile": "fm-105.3", "switch": "bypass"}

    def test_1_a_switch_that_never_finishes(self):
        self.view("listen")
        self.p.js("window.hook = {'POST profile': {status: 202, doc: {switching: 'fm-93.3'}}}; 0")
        self.p.click_text("#lPickL button", "93.3 FM")
        self.p.until("!document.querySelector('#sw').hidden")
        self.says("#swErrT", "did not finish. rxd is still on fm-105.3", 32)
        self.p.click("#swErrOk")
        self.p.until("document.querySelector('#swErr').hidden")
        self.p.js("window.hook = {}; 0")        # and the next one works
        self.station("fm-93.3", "93.3 FM", None)

    def test_2_auto_across_the_switch(self):
        self.view("digital")
        self.p.click("#jAuto")
        self.says("#swConfT", "Flip the Ham It Up to UPCONVERT")
        self.p.click("#swConfNo")
        self.assertEqual(self.rig.get("bands")["config"]["plan"], "manual")
        self.p.click("#jAuto")
        self.says("#swConfStay", "Keep it on BYPASS")
        self.p.click("#swConfStay")
        self.assertTrue(self.rig.wait(lambda: self.rig.get("bands")["config"]["plan"] == "auto", 8))
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["decoder"] and self.rig.status()["freq"] > 50e6, 30))
        self.assertEqual(self.rig.status()["upconverter"]["position"], "bypass")

    def test_3_an_rxd_that_doesnt_track_the_switch(self):
        """Before 0.5.0 it only said which way the switch should be."""
        self.p.until("document.querySelector('#sw').hidden", 30)
        self.rig.post("bands", {"plan": "manual"})
        time.sleep(3)                           # a band the plan was already on its way to
        self.p.until("document.querySelector('#sw').hidden && document.querySelector('#conn').innerText.includes('Connected')", 30)
        self.view("listen")
        self.p.js("window.hook = {status: {merge: {upconverter: {position: null}}},"
                  " 'POST profile': {status: 202, doc: {switching: 'am-820'}}}; 0")
        time.sleep(1.5)
        self.p.click_text("#lPickL button", "820 AM")
        self.rig.post("profile", {"name": "am-820", "switch": "upconvert"})
        self.says("#flipT", "Flip the Ham It Up to UPCONVERT", 25)
        self.p.click("#flipOk")
        self.p.until("document.querySelector('#flip').hidden")


class FirstStart(Web):
    RIG = {"profile": "fm-105.3", "switch": "bypass", "plan": None}

    def test_a_station_keeps_the_radio(self):
        """A new install started on 105.3 FM isn't taken off to WSPR by the band plan."""
        end = time.monotonic() + 8
        while time.monotonic() < end:
            self.assertEqual(self.rig.tuning(), ("fm-105.3", 105300000, "WFM"))
            time.sleep(0.3)
        self.assertEqual(self.rig.get("bands")["config"]["plan"], "manual")


class Find(Web):
    RIG = {"profile": "dcara", "switch": "bypass", "env": {"LIVE_IQ": "synth:walk,seed=3,pace=10"}}

    @classmethod
    def setUpClass(cls):
        cls.RIG = dict(cls.RIG, env=dict(cls.RIG["env"], RXD_TILES=map_mock.world(
            cls.enterClassContext(tempfile.TemporaryDirectory()))))
        super().setUpClass()

    def state(self, s):
        self.assertTrue(self.rig.wait(lambda: self.rig.get("find")["state"] == s, 10), self.rig.get("find"))

    def test_a_search_from_start_to_discard(self):
        p = self.p
        self.view("listen")
        p.click("#fGo")
        self.assertTrue(p.shown("#find"))
        p.click("#fStart")
        self.state("running")
        p.until("document.querySelector('#fPill').innerText.includes('arget')", 15)
        self.assertTrue(self.rig.wait(lambda: self.rig.get("find")["readings"] > 0, 30))
        p.until("document.querySelector('#fWalk').innerText !== '—'")
        p.click("#fIn")
        p.click("#fOut")
        p.drag("#fCan", 90, 40)
        p.until("!document.querySelector('#fFollow').hidden")
        p.click("#fFollow")
        p.until("document.querySelector('#fFollow').hidden")
        p.js("document.querySelector('#fCan').focus()")
        for k in ("ArrowLeft", "ArrowUp", "+", "-"):
            p.key(k)
        self.assertEqual(self.rig.status()["freq"], 146920000)  # the arrows pan the map only
        p.key("f")
        self.view("manual")                     # it goes on while another view is up
        self.state("running")
        self.view("find")
        p.click("#fStop")
        self.state("stopped")
        for a in ("#fGeo", "#fGpx"):
            self.assertEqual(p.js("fetch(document.querySelector('%s').href).then(r => r.status)" % a), 200)
        p.click("#fResume")
        self.state("running")
        p.click("#fStop")
        self.state("stopped")
        p.click("#fDiscard")
        p.click("#fSureNo")
        self.state("stopped")
        p.click("#fDiscard")
        p.click("#fSureYes")
        self.state("idle")
        self.view("manual")                     # and the radio is the user's again
        self.tune("105.3")
        self.stays(3, freq=105300000, mode="WFM")
        self.view("find")

    def test_the_map_before_any_is_preloaded(self):
        """Opened on a bare grid with nothing said, past where the world map
        stops (2026-12-28)."""
        p = self.p                              # its credit is up only while some of it is drawn
        drawn = "!document.querySelector('#fAttr').hidden && document.querySelector('#fAttr').innerText.includes('OpenStreetMap')"
        if self.rig.get("find")["state"] != "idle":
            self.rig.post("find", {"action": "discard"})
        for before in ("digital", "listen", "manual"):
            with self.subTest(before):
                p.reload()
                p.until("document.querySelector('#conn').innerText.includes('Connected')", 20)
                self.view(before)
                self.view("find")
                p.until(drawn, 10)
                self.assertNotIn("distance grid", p.text("#fNotes"))
        for _ in range(8):
            p.click("#fIn")
        self.says("#fNotes", "No detailed map here, so this is a distance grid")
        for _ in range(8):
            p.click("#fOut")
        p.until("!document.querySelector('#fNotes').innerText.includes('distance grid') && " + drawn)
        for _ in range(8):
            p.click("#fIn")
        p.click_text("#fNotes button", "Preload maps")
        self.says("#fDist", "Preload maps")
        p.click("#fPreX")
        self.view("listen")                     # and away and back, it's as it was left
        self.view("find")
        self.assertEqual(p.errors, [])


class Preload(Web):
    """Preload maps, with real downloads from a map server on this machine."""
    RIG = {"profile": "dcara", "switch": "bypass"}
    # what's at the middle of the map: a place in no one's back yard
    GRID = "EM29"

    @classmethod
    def setUpClass(cls):
        cls.srv = map_mock.MapServer()
        cls.addClassCleanup(cls.srv.close)
        with open(_paths.STATION, encoding="utf-8") as fh:
            station = dict(json.load(fh), grid=cls.GRID, call="KA1PID")
        cls.RIG = dict(cls.RIG, station=station, env=dict(
            cls.srv.env, RXD_TILES=map_mock.world(cls.enterClassContext(tempfile.TemporaryDirectory())),
            LIVE_IQ="synth:walk,seed=3,pace=10"))
        super().setUpClass()

    def setUp(self):
        super().setUp()
        self.srv.status, self.srv.delay = None, 0
        if (self.rig.get("maps")["job"] or {}).get("state") in ("running", "paused"):
            self.rig.post("maps", {"action": "cancel"})
            self.job("cancelled")
        for a in self.rig.get("maps")["areas"]:
            self.rig.post("maps", {"action": "delete", "name": a["name"]})
        if self.rig.get("find")["state"] == "running":
            self.rig.post("find", {"action": "stop"})
        if self.rig.get("find")["state"] != "idle":
            self.rig.post("find", {"action": "discard"})
        self.fresh()

    def fresh(self):
        self.p.reload()
        self.p.until("document.querySelector('#conn').innerText.includes('Connected')", 20)
        self.view("find")

    def open(self):
        self.p.click("#fPreGo")
        self.says("#fDist", "Preload maps")
        self.says("#fEst", "About")

    def job(self, state, seconds=30):
        ok = self.rig.wait(lambda: (self.rig.get("maps")["job"] or {}).get("state") == state, seconds)
        self.assertTrue(ok, self.rig.get("maps")["job"])

    def box(self):
        """The area as rxd is asked about it, once it has settled: (middle, miles wide, miles tall)."""
        self.says("#fEst", "About")
        b = self.sent("maps")
        b = [d for d in b if d.get("estimate")][-1]
        return b["center"], b["km"] / 1.609344, b["height_km"] / 1.609344

    def sized(self, w, h, within=0.06):
        _, a, b = self.box()
        self.assertAlmostEqual(a, w, delta=within * w)
        self.assertAlmostEqual(b, h, delta=within * h)

    def spot(self, x, y):
        """Where on the map, as parts of it, a point of the box is: 0, 0 is its
        top left corner and 1, 1 its bottom right."""
        return self.p.js("(() => { const m = document.querySelector('#fCan').getBoundingClientRect(),"
                         " b = document.querySelector('#fBox').getBoundingClientRect(); return ["
                         "(b.left - m.left + b.width * %g) / m.width, (b.top - m.top + b.height * %g) / m.height,"
                         " b.width, b.height]; })()" % (x, y))

    def pull(self, x, y, dx, dy):
        """Drag a point of the box by dx and dy of its own width and height."""
        time.sleep(0.25)        # the map draws where it is
        fx, fy, w, h = self.spot(x, y)
        self.p.drag("#fCan", dx * w, dy * h, fx=fx, fy=fy)

    def test_every_size(self):
        p = self.p
        self.open()
        self.sized(50, 50)
        middle = self.box()[0]
        sizes = {}
        for mi in (25, 50, 100, 200):
            p.click('#fSizes [data-mi="%d"]' % mi)
            self.sized(mi, mi)
            self.assertEqual(self.box()[0], middle)
            self.assertTrue(p.pressed('#fSizes [data-mi="%d"]' % mi))
            self.assertEqual(p.text("#fKm"), "%d × %d mi" % (mi, mi))
            self.assertRegex(p.text("#fEst"), r"^About \d+ MB, \d+ min$")
            sizes[mi] = int(p.text("#fEst").split()[1])
            _, _, w, h = self.spot(0, 0)        # and it's all on the map, large enough to hold
            self.assertGreater(min(w, h), 180)
            self.assertIn("Every street and trail", p.text("#fPreL [data-l=street]"))
        self.assertEqual(sorted(sizes.values()), list(sizes.values()))
        self.assertIn("Main roads", p.text("#fPreL [data-l=terrain]"))
        self.assertIn("in the middle 20 mi", p.text("#fPreL [data-l=satellite]"))
        self.assertTrue(p.shown("#fCoreS"))

    def test_dragged_and_resized_by_hand(self):
        p = self.p
        self.open()
        (lat, lon), _, _ = self.box()
        self.pull(0.5, 0.5, -0.15, -0.1)             # its middle moves it
        (lat2, lon2), w, h = self.box()
        self.assertAlmostEqual(w, 50, 1)
        self.assertAlmostEqual((lat2 - lat) * 111.2 / 1.609344, 5, delta=0.8)
        self.assertAlmostEqual((lon2 - lon) * 111.2 / 1.609344 * 0.77, -7.5, delta=1)
        self.pull(1, 0.5, 0.2, 0)                   # a side: a rectangle
        self.sized(60, 50)
        self.assertEqual(p.text("#fKm").split()[2], "50")
        self.assertFalse(p.pressed('#fSizes [data-mi="50"]'))
        self.pull(0, 0, 0.25, 0.4)                  # a corner: both
        self.sized(45, 30)
        self.pull(0.5, 1, 0, 0.25)
        self.sized(45, 37.5)
        self.pull(1, 1, -3, -3)                     # as small as it goes, and no inside out
        self.sized(2, 2, 0.02)
        p.click('#fSizes [data-mi="200"]')
        self.pull(0, 0.5, -0.4, 0)                  # and as large
        self.sized(200, 200, 0.01)
        was = self.box()
        n = len(self.sent("maps"))
        fx, fy, _, _ = self.spot(0, 0)
        p.drag("#fCan", 60, 30, fx=fx / 3, fy=fy / 3)   # outside it, the map moves and it stays
        time.sleep(0.8)
        self.assertFalse([b for b in self.sent("maps")[n:] if b.get("estimate")])
        self.assertEqual(self.box(), was)
        p.click('#fSizes [data-mi="25"]')
        self.sized(25, 25)

    def test_with_buttons_and_keys(self):
        p = self.p
        self.open()
        p.click("#fExact summary")
        for sel, want in (("#fWUp", (75, 50)), ("#fHDn", (75, 35)), ("#fHUp", (75, 50)), ("#fWDn", (50, 50))):
            p.click(sel)
            self.sized(*want)
        for _ in range(4):
            p.click("#fWUp") if not p.js("document.querySelector('#fWUp').disabled") else None
        self.assertTrue(p.js("document.querySelector('#fWUp').disabled"))
        self.sized(200, 50)
        p.click('#fSizes [data-mi="50"]')
        was = self.box()[0]
        p.js("document.querySelector('#fBox').focus()")
        p.key("ArrowRight")
        p.key("ArrowUp")
        now = self.box()[0]
        self.assertTrue(now[0] > was[0] and now[1] > was[1], (was, now))
        p.key("ArrowRight", mods=8)
        p.key("ArrowDown", mods=8)
        self.sized(53, 48, 0.01)
        for _ in range(12):                         # it's never lost off the side
            p.key("ArrowLeft")
        x, _, _, _ = self.spot(0.5, 0.5)
        self.assertTrue(0 < x < 1)
        p.js("document.querySelector('#fCan').focus()")
        for _ in range(8):
            p.key("ArrowLeft")
        p.click("#fHere")
        self.assertLess(self.box()[0][1], now[1])
        p.click("#fIn")
        p.click("#fOut")
        self.assertEqual(self.rig.status()["freq"], 146920000)      # none of that tuned

    def test_towns_and_roads_come_only_when_its_opened(self):
        p = self.p
        self.srv.asked.clear()
        self.view("listen")
        self.view("find")
        for _ in range(3):
            p.js("document.querySelector('#fCan').focus()")
            p.key("+")
        time.sleep(1)
        self.assertEqual(self.srv.asked, [])
        self.open()
        p.until("document.querySelector('#fAttr').innerText.includes('Protomaps')", 10)
        self.assertFalse(p.text("#fNotes"))
        self.assertLess(len(self.srv.asked), 12)
        time.sleep(1)
        n = len(self.srv.asked)
        p.click("#fPreX")
        self.open()
        time.sleep(1.5)
        self.assertEqual(len(self.srv.asked), n)    # kept
        self.assertFalse([u for _, u, _ in p.requests if not u.startswith((self.rig.url, "data:", "blob:"))])

    def test_no_internet(self):
        p = self.p
        self.srv.status = 503
        self.open()
        for _ in range(3):                          # to somewhere nobody has looked
            p.js("document.querySelector('#fCan').focus()")
            for _ in range(20):
                p.key("ArrowUp")
        self.says("#fNotes", "Towns and roads are missing here")
        self.sized(50, 50)                          # and it can be picked all the same
        self.srv.status = None
        p.click_text("#fNotes button", "Try again")
        p.until("!document.querySelector('#fNotes').innerText && document.querySelector('#fAttr').innerText.includes('Protomaps')", 10)

    def small(self, name=None, layers=("street", "terrain")):
        """Pick a small area, so a download is quick."""
        self.open()
        self.p.click("#fExact summary")
        for _ in range(5):
            self.p.click("#fWDn")
            self.p.click("#fHDn")
        self.sized(8, 8)
        for k in ("street", "terrain", "satellite"):
            if self.p.pressed("#fPreL [data-l=%s]" % k) != (k in layers):
                self.p.click("#fPreL [data-l=%s]" % k)
        self.says("#fEst", "About")
        if name:
            self.p.type("#fName", name, enter=False)

    def test_downloaded_stopped_resumed_and_deleted(self):
        p = self.p
        self.small("Camp")
        self.srv.delay = 0.03
        p.click("#fDown")
        self.says("#fJobT", "Downloading Camp")
        self.assertFalse(p.shown("#fDown"))
        self.says("#fAreas", "Downloading")
        self.assertNotIn("Delete", p.text("#fAreas"))
        p.click("#fPreX")                           # it goes on while other things are up
        self.says("#fPreGo", "Downloading Camp")
        self.view("listen")
        self.view("find")
        p.click("#fPreGo")
        self.says("#fJobT", "Downloading Camp")
        self.fresh()                                # and after a reload
        p.click("#fPreGo")
        self.says("#fJobT", "Downloading Camp")
        self.assertTrue(self.rig.wait(lambda: self.rig.get("maps")["job"]["done"] > 60, 20))
        p.click("#fJobX")
        self.job("cancelled")
        self.says("#fPreMsg", "Stopped")
        self.says("#fAreas", "Not finished")
        self.assertFalse(self.rig.get("maps")["areas"][0]["complete"])
        self.srv.delay = 0
        n = len(self.srv.asked)
        p.click_text("#fAreas button", "Resume")
        self.job("done")
        self.says("#fPreMsg", "Downloaded Camp")
        self.says("#fAreas", "✓ Camp")
        self.assertNotIn("Resume", p.text("#fAreas"))
        a, = self.rig.get("maps")["areas"]
        self.assertEqual((a["name"], a["layers"], a["complete"]), ("Camp", ["street", "terrain"], True))
        self.assertLess(len(self.srv.asked) - n, self.rig.get("maps")["job"]["total"])
        p.click('#fSizes [data-mi="100"]')
        far = self.spot(0, 0)
        p.click_text("#fAreas button", "Show")      # the map goes there; the box stays its size
        time.sleep(0.4)
        self.assertNotEqual(self.spot(0, 0), far)
        self.sized(100, 100)
        p.click("#fPreX")
        for layer in ("street", "terrain"):         # and Find has them
            self.assertFalse(p.js("document.querySelector('#fLay [data-l=%s]').disabled" % layer))
            p.click("#fLay [data-l=%s]" % layer)
        self.assertTrue(p.js("document.querySelector('#fLay [data-l=satellite]').disabled"))
        p.click("#fPreGo")
        p.click_text("#fAreas button", "Delete")
        p.click_text("#fAreas button", "Keep it")
        self.assertEqual(len(self.rig.get("maps")["areas"]), 1)
        p.click_text("#fAreas button", "Delete")
        p.click_text("#fAreas button", "Delete it")
        self.says("#fPreMsg", "Deleted Camp")
        self.assertEqual(self.rig.get("maps")["areas"], [])

    def test_a_download_that_fails(self):
        p = self.p
        self.small("Camp", ["terrain"])
        p.until("!document.querySelector('#fNotes').innerText")
        self.srv.status = 403
        p.click("#fDown")
        self.says("#fPreMsg", "Camp stopped: the map server answered 403", 15)
        self.assertTrue(p.shown("#fDown"))
        self.fresh()                                # it still says so after a reload
        p.click("#fPreGo")
        self.says("#fPreMsg", "Camp stopped")
        self.srv.status = None
        p.click_text("#fAreas button", "Resume")
        self.job("done")
        self.says("#fAreas", "✓ Camp")
        # a name that's taken by somewhere else: refused, and what was typed stays
        p.click('#fSizes [data-mi="25"]')
        self.says("#fEst", "About")
        p.type("#fName", "Camp", enter=False)
        p.click("#fDown")
        self.says("#fPreMsg", "already an area called Camp")
        self.assertEqual(p.js("document.querySelector('#fName').value"), "Camp")
        p.js("window.hook['POST maps'] = {fail: true}; 0")
        p.click("#fDown")
        self.says("#fPreMsg", "Could not reach rxd")
        p.js("window.hook = {}; 0")

    def test_layers(self):
        p = self.p
        self.open()
        for k in ("street", "terrain", "satellite"):
            p.click("#fPreL [data-l=%s]" % k)
            self.assertFalse(p.pressed("#fPreL [data-l=%s]" % k))
        self.says("#fEst", "Pick a layer")
        self.assertTrue(p.js("document.querySelector('#fDown').disabled"))
        p.click("#fPreL [data-l=satellite]")
        self.says("#fEst", "About")
        self.assertEqual([b for b in self.sent("maps") if b.get("estimate")][-1]["layers"], ["satellite"])

    def test_from_every_other_view_and_left_as_it_was(self):
        p = self.p
        self.open()
        self.pull(1, 1, 0.3, -0.2)
        was = self.box()
        self.assertGreater(was[1], 55)
        for v in ("digital", "listen", "manual"):
            self.view(v)
            self.view("find")
            self.assertFalse(p.shown("#fPre"))
            p.js("window.sent = []; 0")
            self.open()
            self.assertEqual(self.box(), was)
        p.click("#fPreX")
        p.drag("#fCan", 200, 0, fx=0.2, fy=0.3)                 # the map moved by hand: that's where it's wanted
        self.open()
        self.assertLess(self.box()[0][1], was[0][1])
        self.assertAlmostEqual(self.box()[1], was[1], 1)

    def test_during_a_search(self):
        p = self.p
        self.small("Camp", ["terrain"])
        self.srv.delay = 0.05
        p.click("#fDown")
        self.says("#fJobT", "Downloading Camp")
        self.rig.post("find", {"action": "start"})      # from rxd-tui, say
        self.job("paused")
        self.says("#fJobT", "Paused: Camp")
        time.sleep(0.5)
        n = len(self.srv.asked)
        p.js("document.querySelector('#fCan').focus()")
        for _ in range(30):
            p.key("ArrowDown")
        self.says("#fNotes", "a search is running", 15)
        self.assertEqual(len(self.srv.asked), n)
        p.click("#fJobX")
        self.job("cancelled")
        self.says("#fEst", "Stop the search first")
        self.assertTrue(p.js("document.querySelector('#fDown').disabled"))
        p.click("#fStop")
        self.assertTrue(self.rig.wait(lambda: self.rig.get("find")["state"] == "stopped", 10))
        self.srv.delay = 0
        self.says("#fEst", "About")
        # where the search ended is a place to pick from
        if not p.js("document.querySelector('#fExact').open"):
            p.click("#fExact summary")
        if self.rig.get("find")["position"]:
            p.until("!document.querySelector('#fAtMe').hidden")
            p.click("#fAtMe")
            self.assertAlmostEqual(self.box()[0][0], self.rig.get("find")["position"]["lat"], 2)
        p.click_text("#fAreas button", "Resume")
        self.job("done")


class PreloadPhone(Preload):
    """The same with a thumb, on the narrowest phone there is."""
    PAGE = {"width": 360, "height": 640, "touch": True}

    def test_it_fits(self):
        p = self.p
        self.small("Camp", ["terrain"])
        p.click("#fDown")
        self.job("done")
        self.says("#fAreas", "✓ Camp")
        for scheme in ("light", "dark"):
            p.cmd("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": scheme}])
            self.assertLessEqual(p.js("document.documentElement.scrollWidth"), 360)
            little = p.js("[...document.querySelectorAll('#find button, #find summary, #find input')].filter(e =>"
                          " e.offsetParent).map(e => [e.id || e.innerText, e.getBoundingClientRect()]).filter(q =>"
                          " q[1].width < 44 || q[1].height < 44).map(q => q[0])")
            self.assertEqual(little, [])

    def test_two_fingers_zoom_and_leave_the_box(self):
        p = self.p
        self.open()
        was, (fx, fy, w, _) = self.box(), self.spot(0.5, 0.5)
        x, y = p.spot("#fCan", fx, fy)

        def fingers(kind, d):
            p.cmd("Input.dispatchTouchEvent", type=kind, touchPoints=[
                {"x": x - d, "y": y, "id": 1}, {"x": x + d, "y": y, "id": 2}] if d else [])
        fingers("touchStart", 90)
        for d in (80, 70, 60, 50, 45):
            fingers("touchMove", d)
        fingers("touchEnd", 0)
        time.sleep(0.4)
        self.assertLess(self.spot(0.5, 0.5)[2], w * 0.7)
        self.assertEqual(self.box(), was)


class Phone(Web):
    PAGE = {"width": 390, "height": 844, "touch": True}

    def test_the_hotspot_visit(self):
        """As someone who joined the hotspot does it, with a thumb."""
        p = self.p
        self.assertLessEqual(p.js("document.documentElement.scrollWidth"), 390)
        self.view("manual")
        self.tune("21.2")
        self.rxd(freq=21200000)
        self.mode("AM")
        self.rxd(mode="AM")
        self.tune("105.3")
        self.rxd(freq=105300000, mode="WFM")
        self.stays(4, freq=105300000, mode="WFM")
        for m, label in (("AM", "AM"), ("FM", "NFM"), ("WFM", "WFM")):
            self.assertEqual(p.text("#modes [data-m=%s]" % m), label)
            self.mode(m)
            self.rxd(mode=m)
        self.view("listen")
        p.click("#listen")
        self.says("#aState", "● Listening", 15)
        p.click("#listen")
        p.click("#setTab")
        p.click("#setX")
        for v in ("digital", "listen", "manual", "find"):
            self.view(v)
            self.assertLessEqual(p.js("document.documentElement.scrollWidth"), 390, v)

    def test_fingers_on_the_spectrum(self):
        p = self.p
        self.view("manual")
        self.tune("7.2")
        self.mode("AM")
        self.rxd(freq=7200000, mode="AM")
        time.sleep(0.8)
        p.drag("#spec", -120)
        self.p.until("!document.querySelector('#backTune').hidden")
        self.rxd(freq=7200000)                  # a swipe looks; it doesn't tune
        p.click("#backTune")
        p.until("document.querySelector('#backTune').hidden")
        time.sleep(0.8)
        p.click("#spec", fx=0.8)
        self.assertTrue(self.rig.wait(lambda: self.rig.status()["freq"] > 7200000, 5))


if __name__ == "__main__":
    unittest.main()
