"""Tests for the browser UI (clients/web/index.html): the upconverter switch
(the question asked while its position is unknown, the confirmation before a
profile on the other side, and the readout, in words with a symbol; where
node is installed, the readout's words run as the page runs them), and the
themes, Settings and the page's self-containment; and Find (its words, rings,
compass and vector tiles, run with node, against tests/find_mock.py).

    python3 -m unittest discover tests
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402
import find_mock  # noqa: E402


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


class Tuning(unittest.TestCase):
    def test_a_typed_broadcast_frequency_is_wfm(self):
        html = page()
        self.assertIn("tuneTo(f, typedMode(f));", html)
        self.assertIn("b.textContent = modeWord(m)", html)
        self.assertIn("WFM is broadcast FM radio.", html)
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        fn = re.search(r"^function typedMode.*$", html, re.M)[0]
        hz = [87.4e6, 87.5e6, 105.3e6, 108e6, 108.1e6, 5.99e6, 146.52e6]
        out = subprocess.run([node, "-e", fn + "console.log(JSON.stringify(%s.map(typedMode)))" % json.dumps(hz)],
                             capture_output=True, text=True, check=True, timeout=30).stdout
        self.assertEqual(json.loads(out), [None, "WFM", "WFM", "WFM", None, None, None])


class Fallback(unittest.TestCase):
    def test_the_fallback_dongle_is_said(self):
        html = page()
        self.assertIn('<div id="fallback" class="banner" role="status" hidden></div>', html)
        self.assertIn('"▲ " + (s.sdr.reason ||', html)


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


class Find(unittest.TestCase):
    """Where a transmitter is: the words and numbers the page puts on it, the
    map tiles it decodes, and that it only ever shows what rxd says."""

    def run_js(self, expr, *parts):
        node = shutil.which("node")
        if not node:
            self.skipTest("node isn't installed")
        html = page()
        code = [re.search(r"\nfunction trim\(x, d\) .*", html)[0]]
        for part in parts or ("words",):
            m = re.search(r"// find:%s begin\n(.*?)// find:%s end" % (part, part), html, re.S)
            self.assertIsNotNone(m, part)
            code.append(m[1])
        out = subprocess.run([node, "-e", "\n".join(code) + "\nconsole.log(JSON.stringify(" + expr + "));"],
                             capture_output=True, text=True, timeout=20, check=True)
        return json.loads(out.stdout)

    def test_distances_are_feet_then_miles(self):
        self.assertEqual(self.run_js("[0, 12, 27, 96, 245, 296, 303, 304.8, 1609, 15900, 80467].map(fDist)"),
                         ["0 ft", "40 ft", "90 ft", "300 ft", "800 ft", "950 ft", "0.2 mi", "0.2 mi", "1.0 mi", "9.9 mi", "50 mi"])

    def test_areas_are_acres_then_square_miles(self):
        self.assertEqual(self.run_js("[0.0001, 0.00405, 0.012, 0.073, 0.6, 2.589, 4.681, 1630].map(fAreaWords)"),
                         ["under 0.1 acre", "1 acre", "3 acres", "18 acres", "150 acres", "1.0 sq mi", "1.8 sq mi", "629 sq mi"])

    def test_directions_are_relative_only_with_a_heading(self):
        self.assertEqual(self.run_js("[fWay(135, null), fWay(359, null), fWay(340, 20), fWay(20, 340), fWay(5, 355),"
                                     " fWay(190, 10), fWay(280, 10), fWay(140, 10), fWay(0, 0)]"),
                         ["south-east", "north", "ahead, left", "ahead, right", "ahead", "behind you",
                          "to your left", "behind, right", "ahead"])
        # a turn goes the short way round north
        self.assertEqual(self.run_js("[fTurn(350, 10), fTurn(10, 350), fTurn(0, 180), fTurn(720, 5)]"), [20, -20, -180, 5])

    def test_rings_never_crowd(self):
        for k in (3, 0.4, 0.1, 0.02, 0.001, 0.0001):
            radii = [r[0] * k for r in self.run_js("fRings(%r, 700)" % k)]
            self.assertTrue(radii, k)
            self.assertLessEqual(max(radii), 700)
            self.assertTrue(all(b - a >= 48 for a, b in zip(radii, radii[1:])), (k, radii))
        self.assertEqual([r[1] for r in self.run_js("fRings(0.12, 700)")], ["1,000 ft", "½ mi", "1 mi"])

    def test_a_vague_area_doesnt_zoom_the_walk_away(self):
        fit = re.search(r"\nfunction fFit\(rot\) \{.*?\n\}\n", page(), re.S)[0]
        got = self.run_js("(() => {const F = {w: 390, h: 560, low: 0, me: [0, 0], pts: [[0, 0], [500, 0]], doc: {area: {}},"
                          " area: {pts: [[-20000, 0], [20000, 0], [0, 20000], [0, -20000]]}};"
                          " const fAnchor = () => [195, 358];" + fit +
                          " const out = []; for (const v of [true, false]) { F.doc.area.vague = v; out.push(173 / fFit(0)); }"
                          " return out;})()")
        self.assertAlmostEqual(got[0], 1000)        # metres to the side: twice the walk
        self.assertGreaterEqual(got[1], 20000)      # the whole area

    def test_alleys_and_car_parks_are_drawn_apart_from_streets(self):
        # real downtown tiles are full of them; as wide as streets they hide the blocks
        self.assertIn('d === "service" || f.tags.service ? "svc" : "minor"', page())

    def test_the_likeliest_part_stands_out(self):
        # several times stronger than the rest of the area, and with an edge of its own
        html = page()
        rest, core = [[float(x) for x in re.search(r"globalAlpha = vague \? ([\d.]+) : ([\d.]+); g\.fill\(F\.area\.%s" % k, html).groups()]
                      for k in ("outline", "core")]
        for a, b in zip(rest, core):
            self.assertGreater(b, 3 * a)
        self.assertIn("solid.stroke(F.area.core, 2, F_CORE)", html)

    def test_the_switch_question_leaves_the_map_alone(self):
        ask = re.search(r"\nfunction renderAsk\(\) \{.*?\n\}\n", page(), re.S)[0]
        self.assertIn('view === "find" && (F.pre || (!!F.doc && F.doc.state !== "idle"))', ask)
        self.assertIn('conn === "ok" && !map', ask)

    def test_compass_only_when_it_is_absolute(self):
        got = self.run_js("[fCompassDeg({absolute: false, alpha: 270, beta: 20, gamma: 0}, 0),"
                          " fCompassDeg({absolute: true, alpha: null, beta: null, gamma: null}, 0),"
                          " fCompassDeg({absolute: true, alpha: 270, beta: 20, gamma: 0}, 0),"
                          " fCompassDeg({absolute: true, alpha: 270, beta: 90, gamma: 0}, 0),"
                          " fCompassDeg({absolute: true, alpha: 10, beta: 0, gamma: 0}, 90),"
                          " fCompassDeg({webkitCompassHeading: 350, webkitCompassAccuracy: 10}, 20),"
                          " fCompassDeg({webkitCompassHeading: 350, webkitCompassAccuracy: -1}, 0)]")
        self.assertEqual([x if x is None else round(x) for x in got], [None, None, 90, 90, 80, 10, None])
        html = page()
        use = re.search(r"\nfunction fCompassUse\(\) \{.*?\n\}", html, re.S)[0]
        self.assertIn("F.hdg === null", use)       # only while the uConsole has no heading
        can = re.search(r"\nfunction fCompassCan\(\) .*", html)[0]
        self.assertIn("fPhone && window.isSecureContext === true", can)
        # asked for only from its button
        self.assertEqual(html.count("DeviceOrientationEvent.requestPermission()"), 1)
        self.assertIn('["Use this phone\'s compass", fCompassAsk]', html)

    def test_only_start_stop_and_the_like_are_sent(self):
        html = page()
        self.assertEqual(sorted(set(re.findall(r'fAct\("(\w+)"\)', html))), ["discard", "resume", "start", "stop"])
        self.assertEqual(re.findall(r'API \+ "/find", (\{.*?\})', html), ["{action: action}"])
        self.assertNotIn("geolocation", html)

    def test_nothing_from_rxd_or_a_tile_becomes_html(self):
        html = page()
        code = html[html.index("- Find: where a transmitter is"):html.index("-------- start\n")]
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(sink, code)

    def test_the_arrows_never_tune_in_find(self):
        self.assertRegex(page(), r'if \(view === "find"\) return;.*\n\s*if \(e\.altKey[^\n]*\$\("ctl"\)\.disabled')

    def test_the_view_and_its_buttons(self):
        html = page()
        self.assertIn('["find", "Find"]];', html)
        self.assertRegex(html, r'id="findCard" data-v="listen manual">\s*<button[^>]*id="fGo">Find the transmitter')
        self.assertRegex(html, r'<section id="find" data-v="find"')
        # nothing polls while the page is hidden or another view shows
        self.assertIn('function fShown() { return view === "find" && !document.hidden; }', html)
        self.assertRegex(html, r"async function fPoll\(\) \{\n  clearTimeout\(F\.timer\);\n  if \(!fShown\(\)")

    def test_a_finished_download_isnt_still_running(self):
        # rxd keeps the last job listed: its state says whether it's under way
        self.assertIn('function fJobLive(j) { return !!j && (j.state === "running" || j.state === "paused"); }', page())

    def test_an_rxd_that_stops_answering_hasnt_lost_its_fix(self):
        fix = re.search(r"\nfunction fHasFix\(\) .*", page())[0]
        self.assertIn("F.saidAt - F.fixAt", fix)
        self.assertNotIn("now()", fix)

    TILE = ("(function (b) { try { const t = mvtDecode(Uint8Array.from(b));"
            " return Object.keys(t).map(n => [n, t[n].extent, t[n].features.map(f => [f.type, Object.assign({}, f.tags), f.parts])]); }"
            " catch (e) { return e.message; } })(%s)")

    def test_vector_tiles(self):
        tile = find_mock.mvt({"roads": [(2, [[(0, 0), (4096, 100), (-20, 7)], [(5, 5), (6, 6)]], {"kind": "path", "name": "Été"})],
                              "water": [(3, [[(1, 1), (9, 1), (9, 9), (1, 1)]], {"kind": "lake"}), (1, [[(7, 8)]], {"kind": "lake"})]})
        self.assertEqual(self.run_js(self.TILE % json.dumps(list(tile)), "mvt"), [
            ["roads", 4096, [[2, {"kind": "path", "name": "Été"}, [[0, 0, 4096, 100, -20, 7], [5, 5, 6, 6]]]]],
            ["water", 4096, [[3, {"kind": "lake"}, [[1, 1, 9, 1, 9, 9, 1, 1]]], [1, {"kind": "lake"}, [[7, 8]]]]]])
        self.assertEqual(self.run_js(self.TILE % "[]", "mvt"), [])

    def test_broken_vector_tiles_throw_and_never_hang(self):
        tile = list(find_mock.mvt({"roads": [(2, [[(0, 0), (4096, 100), (-20, 7)]], {"kind": "path"})]}))
        # cut short anywhere, every byte broken in turn, and a count of commands far past the end
        got = self.run_js("(function (t) { const D = b => { try { mvtDecode(Uint8Array.from(b)); return ''; } catch (e) { return e.message; } };"
                          " const s = new Set();"
                          " for (let i = 0; i < t.length; i++) { s.add(D(t.slice(0, i))); for (const v of [0, 127, 128, 255]) { const c = t.slice(); c[i] = v; s.add(D(c)); } }"
                          " return [...s].sort(); })(%s)" % json.dumps(tile), "mvt")
        self.assertEqual(got, ["", "bad tile"])
        bomb = find_mock.field(3, find_mock.field(2, find_mock.field(4, b"\xfa\xff\xff\xff\x0f\x02\x02")))
        self.assertEqual(self.run_js(self.TILE % json.dumps(list(bomb)), "mvt"), "bad tile")


class FindMock(unittest.TestCase):
    """tests/find_mock.py answers as docs/API.md says rxd does, so the page is
    worked on against the real shapes."""

    def setUp(self):
        self.srv = find_mock.serve(at=1500)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def call(self, path, body=None):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.srv.server_port, path),
                                     None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_a_search_from_start_to_discard(self):
        code, d = self.call("/api/v1/find")
        self.assertEqual((code, d["state"]), (200, "running"))
        self.assertEqual(sorted(d), sorted(
            "state id hz mode started elapsed_s distance_m readings seq target_on_air position heading signal area problems resumable".split()))
        self.assertEqual(sorted(d["area"]), sorted(
            "km2 previous_km2 confidence outline core center distance_m bearing_deg vague".split()))
        t = self.call("/api/v1/find/track?after=%d" % (d["seq"] - 3))[1]
        self.assertEqual((t["id"], [p[0] for p in t["points"]][:3]), (d["id"], [d["seq"] - 2, d["seq"] - 1, d["seq"]]))
        self.assertEqual(self.call("/api/v1/find", {"action": "start"})[0], 409)
        d = self.call("/api/v1/find", {"action": "stop"})[1]
        # stopped: the GPS isn't read, and the area stays
        self.assertEqual((d["state"], d["position"], d["signal"], d["resumable"]), ("stopped", None, None, True))
        self.assertIsNotNone(d["area"])
        d = self.call("/api/v1/find", {"action": "discard"})[1]
        self.assertEqual((d["state"], d["id"], d["area"]), ("idle", None, None))

    def test_the_states_to_look_at(self):
        self.call("/mock?still=1&air=0&fix=0")
        d = self.call("/api/v1/find")[1]
        self.assertEqual((d["heading"], d["target_on_air"], d["position"]), (None, False, None))
        self.call("/mock?legacy=1")
        self.assertEqual(self.call("/api/v1/find")[0], 404)
        self.assertEqual(self.call("/api/v1/status")[0], 200)

    def test_maps(self):
        self.assertEqual([x["id"] for x in self.call("/api/v1/maps")[1]["layers"]], ["default", "street", "terrain", "satellite"])
        body = {"action": "preload", "name": "Away", "center": [42.4, -71.3], "km": 3.2, "layers": ["terrain"]}
        self.assertEqual(sorted(self.call("/api/v1/maps", dict(body, estimate=True))[1]["estimate"]), ["bytes", "layers", "tiles"])
        self.assertEqual(self.call("/api/v1/maps", body)[0], 409)   # not during a search
        self.call("/api/v1/find", {"action": "stop"})
        code, d = self.call("/api/v1/maps", body)
        self.assertEqual((code, d["job"]["name"], d["job"]["state"]), (202, "Away", "running"))
        # it stays listed once it ends
        self.assertEqual(self.call("/api/v1/maps", {"action": "cancel"})[1]["job"]["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
