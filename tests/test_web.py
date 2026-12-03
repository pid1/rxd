"""Tests for the browser UI (clients/web/index.html): the upconverter switch
(the question asked while its position is unknown, the confirmation before a
profile on the other side, and the readout, in words with a symbol; where
node is installed, the readout's words run as the page runs them), and the
themes, Settings and the page's self-containment.

    python3 -m unittest discover tests
"""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402


def page():
    with open(_paths.WEB, encoding="utf-8") as fh:
        return fh.read()


class Switch(unittest.TestCase):
    def test_the_question_and_the_confirmation_are_there(self):
        html = page()
        # asked on every view: outside any data-v section, near the top
        ask = re.search(r'<section id="swAsk"[^>]*>(.*?)</section>', html, re.S)
        self.assertIsNotNone(ask)
        self.assertNotIn("data-v", ask.group(0).split(">", 1)[0])
        self.assertLess(html.index('id="swAsk"'), html.index(' data-v="'))
        self.assertIn('Is the <span class="upName">upconverter</span> on UPCONVERT or BYPASS?', ask[1])
        for bid, word in (("swAskUp", "⇅ UPCONVERT"), ("swAskBy", "→ BYPASS")):
            self.assertRegex(ask[1], r'id="%s">%s<small>' % (bid, word))
        # big targets: .btn is 56 px at least, the answers 72
        self.assertRegex(html, r"\.btn\{min-height:56px")
        self.assertRegex(html, r"\.askbtn\{min-height:72px")
        self.assertIn('role="dialog" aria-modal="true"', html)
        # the profile switch carries the confirmation, and a 409 asks again
        self.assertIn('{name: p.name, switch: confirm}', html)
        self.assertIn("r.status === 409", html)
        self.assertIn('api(API + "/switch", {position: pos})', html)
        # the old "allow the other side" setting is gone from the UI
        self.assertNotIn("bpSideOn", html)


class Themes(unittest.TestCase):
    """Light and Dark (and Automatic), on the Cygnus tokens; no Night (Win's
    call, 2026-11-23)."""
    TOKENS = ("stone", "paper", "ink", "slate", "verdigris", "verdigris-deep", "amber",
              "rule", "rule-soft", "band", "on-ink")

    def blocks(self, html):
        light = re.search(r":root\{([^}]*)\}", html)[1]
        auto = re.search(r"@media \(prefers-color-scheme:dark\)\{:root\[data-theme=auto\]\{([^}]*)\}\}", html)[1]
        dark = re.search(r":root\[data-theme=dark\]\{([^}]*)\}", html)[1]
        return light, auto, dark

    def test_both_themes_define_every_token(self):
        def tokens(block):
            return dict(re.findall(r"--([a-z-]+):([^;]+)", block))
        light, auto, dark = (tokens(b) for b in self.blocks(page()))
        for t in self.TOKENS:
            self.assertIn(t, light)
            self.assertIn(t, dark)
        # Automatic's dark is Dark exactly
        self.assertEqual(auto, dark)
        self.assertEqual((light["stone"], dark["stone"]), ("#e9e7e2", "#14181d"))
        self.assertEqual((light["verdigris"], dark["verdigris"]), ("#1f6f5c", "#4fb39a"))

    def test_no_night_and_a_stored_night_becomes_dark(self):
        html = page()
        self.assertNotIn("data-theme=night", html)
        self.assertNotIn('"night", "Night"', html)
        self.assertNotIn("NIGHT", html)
        self.assertIn('const THEMES = [["auto", "Automatic"], ["light", "Light"], ["dark", "Dark"]];', html)
        self.assertRegex(html, r'if \(t === "night"\) \{ t = "dark"; localStorage\.setItem\("rxd\.theme", t\); \}')

    def test_appearance_is_in_settings(self):
        html = page()
        self.assertNotIn('id="appear0"', html)
        dlg = re.search(r'<div id="setDlg"[^>]*>(.*?)</div></div>', html, re.S)
        self.assertIsNotNone(dlg)
        self.assertIn('role="dialog" aria-modal="true"', dlg[1])
        self.assertIn('id="appear"', dlg[1])
        self.assertIn('if (e.key === "Escape") { closeSettings();', html)

    def test_no_external_requests(self):
        html = page()
        # nothing loads from elsewhere; the outside links are Albireo's credit and
        # callsigns' QRZ pages, followed only when tapped
        self.assertEqual(re.findall(r"""(?:src|href)\s*=\s*["']?(?:https?:)?//""", html),
                         ['href = "https://'])
        self.assertIn('a.href = "https://albireo.cygnusstrategy.com/"', html)
        self.assertIn('const QRZ = "https://www.qrz.com/db/";', html)
        self.assertNotIn("hamqsl", html)
        self.assertEqual(re.findall(r"""\.src\s*=\s*["'](?:https?:)?//""", html), [])
        self.assertEqual(re.findall(r"url\(\s*['\"]?(?:https?:)?//", html), [])
        self.assertNotIn("@import", html)
        # the three fonts are in the page
        for fam in ("Archivo", "Atkinson Hyperlegible Next", "Atkinson Hyperlegible Mono"):
            self.assertRegex(html, r'@font-face\{font-family:"%s";src:url\(data:font/woff2;base64,' % fam)

    def test_no_red(self):
        css = page().split("</style>", 1)[0].lower()
        # errors are ink or amber with ✕ and words; the old palette's reds are gone
        self.assertNotRegex(css, r"#b3261e|#ff6b5e|#ff3b2f|#c2185b")


class Readout(unittest.TestCase):
    """The switch's readout, run as the page runs it (where node is installed)."""

    def run_js(self, expr):
        node = shutil.which("node")
        if not node:
            self.skipTest("node isn't installed")
        html = page()
        m = re.search(r"// switch:words begin\n(.*?)// switch:words end", html, re.S)
        self.assertIsNotNone(m, "the switch's words are missing from index.html")
        helpers = [re.search(r"\nfunction utcDate\(t\) \{.*?\n\}", html, re.S)[0],
                   re.search(r"\nconst p2 = .*?;", html)[0],
                   re.search(r"\nfunction hhmm\(d, secs\) .*", html)[0]]
        env = dict(os.environ, TZ="America/Chicago")
        out = subprocess.run([node, "-e", "\n".join(helpers) + "\n" + m[1] +
                              "\nconsole.log(JSON.stringify(" + expr + "));"],
                             capture_output=True, text=True, timeout=20, check=True, env=env)
        return json.loads(out.stdout)

    def test_readout_in_words_local_24_hour(self):
        got = self.run_js('[swWords({position: "unknown"}),'
                          ' swWords({position: "bypass", ok: true, confirmed_at: "2026-11-06T20:02:00Z"}),'
                          ' swWords({position: "upconvert", ok: false, confirmed_at: "2026-11-06T20:02:00Z"}),'
                          ' sideWord("bypass"), pside({upconvert: true})]')
        self.assertEqual(got[0], "? Not confirmed")
        # 20:02 UTC is 14:02 in Chicago; another day adds the date
        self.assertRegex(got[1], r"^✓ BYPASS \(confirmed (\S+ \d+ )?14:02\)$")
        self.assertRegex(got[2], r"^▲ UPCONVERT \(confirmed (\S+ \d+ )?14:02\)$")
        self.assertEqual(got[3:], ["BYPASS", "upconvert"])


class Audio(unittest.TestCase):
    """Audio on this device is for Listen and Manual; the uConsole speaker
    starts muted and Unmute is always there to turn it up."""

    def test_audio_card_is_listen_and_manual_only(self):
        html = page()
        card = re.search(r'<section [^>]*id="listenCard"[^>]*>', html)[0]
        self.assertIn('data-v="listen manual"', card)
        # nor does the wide layout place it in a Digital column
        digital = re.search(r"\n  digital: \[.*?\]\],", html, re.S)[0]
        self.assertNotIn("listenCard", digital)
        # nothing brings it back on the Digital view, and a stream left
        # playing there is stopped, as no card shows it
        self.assertNotIn('$("listenCard").hidden = false', html)
        self.assertNotIn("body[data-view=digital] #listenCard", html)
        self.assertIn('if (v === "digital" && A.on) stopListen();', html)

    def test_mute_button_unmutes_a_muted_speaker(self):
        html = page()
        render = re.search(r"\nfunction renderMute\(\) \{.*?\n\}", html, re.S)[0]
        # never disabled just because the speaker is at 0: that's Unmute
        self.assertNotIn("volume === 0", render)
        self.assertIn('"Unmute uConsole speaker (muted; to "', render)
        self.assertIn("function muted() { return !!st && !(st.volume > 0); }", html)
        # rxd restarts muted on a switch; the page doesn't carry a mute itself
        finish = re.search(r"\nfunction finishSwitch\(\) \{.*?\n\}", html, re.S)[0]
        self.assertNotIn("volume", finish)
        self.assertIn("The uConsole speaker starts muted", html)



class Script(unittest.TestCase):
    def test_no_function_declared_twice(self):
        # a second top-level function of the same name silently replaces the
        # first everywhere in the page (the map's clampView once did that to
        # browsing's)
        names = re.findall(r"^(?:async )?function (\w+)\(", page(), re.M)
        dup = sorted({n for n in names if names.count(n) > 1})
        self.assertEqual(dup, [])

    def test_browsing_and_zoom_leave_the_radio_alone_till_the_gesture_ends(self):
        html = page()
        for fn in ("onPan", "onZoom", "viewChanged"):
            body = re.search(r"^function %s\(.*?^}" % fn, html, re.M | re.S)
            self.assertIsNotNone(body, fn)
            self.assertNotIn("tune(", body.group(0), fn)
        settle = re.search(r"^function settleView\(.*?^}", html, re.M | re.S).group(0)
        self.assertIn("tune({view:", settle)
        # a stall is time without a new block, not a count of replies
        self.assertIn('now() - blocksAt > 1500) setText($("sRx"), "▲ No samples"', html)

    def test_fingers_browse_zoom_and_tap_without_retuning_on_the_way(self):
        html = page()
        # the page keeps vertical scrolling; sideways and pinches are the plot's
        self.assertIn("#spec,#wf{touch-action:pan-y", html)
        for ev in ("pointerdown", "pointermove", "pointerup", "pointercancel"):
            self.assertIn('c.addEventListener("%s", t' % ev, html)
        for fn in ("tDown", "tMove", "tCoast", "tPinchStart"):
            body = re.search(r"^function %s\(.*?^}" % fn, html, re.M | re.S)
            self.assertIsNotNone(body, fn)
            self.assertNotIn("tune(", body.group(0), fn)
        # a tap tunes with a fingertip's slop; the click that follows it doesn't tune twice
        self.assertIn("tuneAtX(touch.el, e.clientX, FINGER)", html)
        self.assertIn("if (now() - touch.upAt < 700) return;", html)
        # the zoom buttons are labelled for screen readers and big enough to hit
        self.assertIn('id="zoomOut" aria-label="Zoom out"', html)
        self.assertIn('id="zoomIn" aria-label="Zoom in"', html)
        self.assertIn(".zb{min-width:44px;min-height:44px", html)


if __name__ == "__main__":
    unittest.main()
