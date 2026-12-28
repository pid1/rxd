"""Tests for the `radio` command (rxd/radio.py).

The script is loaded as a module with HOME in a temp dir. systemctl and journalctl are fake shell scripts on PATH that log their
arguments and keep the "running" unit in a state file; a small HTTP server
plays rxd's /api/status for whichever unit that file names. i3 and the
clock check are stubbed on the module.

    python3 -m unittest discover tests
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402  rxd/ and clients/tui/ on sys.path

RADIO_PY = os.path.join(_paths.RXD, "radio.py")

FAKE_SYSTEMCTL = r"""#!/bin/sh
# fake systemctl --user: the running unit lives in $FAKE/up
echo "$*" >> "$FAKE/systemctl.log"
[ "$1" = --user ] && shift
cmd=$1; shift
case $cmd in
  start)
    [ -e "$FAKE/fail-start" ] && { echo "Job for $1 failed." >&2; exit 1; }
    [ -e "$FAKE/fail" ] || echo "$1" > "$FAKE/up" ;;
  stop)
    if [ -e "$FAKE/up" ]; then
      up=$(cat "$FAKE/up")
      case $up in $1) rm -f "$FAKE/up" ;; esac
    fi ;;
  is-active)
    [ -e "$FAKE/up" ] && [ "$(cat "$FAKE/up")" = "$1" ] && { echo active; exit 0; }
    if [ -e "$FAKE/fail" ]; then echo failed; else echo inactive; fi
    exit 3 ;;
esac
exit 0
"""

FAKE_JOURNALCTL = r"""#!/bin/sh
echo "$*" >> "$FAKE/journalctl.log"
echo "Nov 05 10:00:00 uconsole rxd[123]: rxd: dongle SN 57818712 is not plugged in"
echo "Nov 05 10:00:00 uconsole systemd[1]: rxd@vhf.service: Failed with result 'exit-code'."
"""


def load_radio(home):
    path = RADIO_PY
    old = os.environ.get("HOME")
    os.environ["HOME"] = home  # the module reads it at import
    try:
        spec = importlib.util.spec_from_file_location("radio_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is not None:
            os.environ["HOME"] = old
    return mod


class FakeRxd:
    """Answers /api/status as rxd would, for the unit the fake systemctl runs."""

    def __init__(self, fake_dir):
        self.fake_dir = fake_dir
        self.status = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                up = os.path.join(outer.fake_dir, "up")
                if self.path != "/api/status" or not os.path.exists(up):
                    self.send_response(503)
                    self.end_headers()
                    return
                with open(up) as fh:
                    unit = fh.read().strip()
                name = unit[len("rxd@"):-len(".service")]
                body = json.dumps(dict(outer.status, profile=name, running=True)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        # Port 0: 8073 may be in use by a real rxd.
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeTty:
    """sys.stdin for radio: a terminal that answers each question with the
    next of answers (then "y"), or no terminal at all."""

    def __init__(self, answers=(), tty=True):
        self.answers, self.tty, self.asked = list(answers), tty, 0

    def isatty(self):
        return self.tty

    def readline(self):
        self.asked += 1
        return (self.answers.pop(0) if self.answers else "y") + "\n"


class RadioTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="radio-test-")
        self.home = os.path.join(self.tmp, "home")
        self.fake = os.path.join(self.tmp, "fake")
        bindir = os.path.join(self.tmp, "bin")
        for d in (self.home, self.fake, bindir):
            os.makedirs(d)
        for name, body in (("systemctl", FAKE_SYSTEMCTL), ("journalctl", FAKE_JOURNALCTL)):
            path = os.path.join(bindir, name)
            with open(path, "w") as fh:
                fh.write(body)
            os.chmod(path, 0o755)

        self.env = {k: os.environ.get(k) for k in ("PATH", "FAKE", "DISPLAY", "RXD_SWITCH")}
        os.environ["PATH"] = bindir + os.pathsep + os.environ["PATH"]
        # the Ham It Up's switch: nobody has said which way it is yet
        self.switch_file = os.path.join(self.tmp, "switch.json")
        os.environ["RXD_SWITCH"] = self.switch_file
        self.tty = FakeTty()
        os.environ["FAKE"] = self.fake
        os.environ.pop("DISPLAY", None)  # no i3-nagbar

        self.rxd = FakeRxd(self.fake)
        self.r = load_radio(self.home)
        self.r.RXD_URL = self.rxd.url
        self.r.RXD_START_SECS = 2

        # Desktop side effects, recorded instead of run.
        self.calls = []
        r = self.r
        r.check_clock = lambda *a: self.calls.append(("clock",) + a)
        r.i3 = lambda cmd: self.calls.append(("i3", cmd))

    def tearDown(self):
        self.rxd.close()
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp)

    # -------------------------------------------------------------- helpers

    def radio(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        old = sys.argv
        sys.argv = ["radio", *argv]
        stdin, sys.stdin = sys.stdin, self.tty
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.r.main()
        finally:
            sys.argv, sys.stdin = old, stdin
            # Kept for tests where main() exits: the return never happens.
            self._last_err = (out.getvalue(), err.getvalue())
        return self._last_err

    def systemctl_log(self):
        path = os.path.join(self.fake, "systemctl.log")
        if not os.path.exists(path):
            return []
        with open(path) as fh:
            return fh.read().splitlines()

    def clear_log(self):
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(self.fake, "systemctl.log"))

    def up(self):
        path = os.path.join(self.fake, "up")
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            return fh.read().strip()

    def run_unit(self, name):
        with open(os.path.join(self.fake, "up"), "w") as fh:
            fh.write("rxd@%s.service\n" % name)
        self.r.set_active(name)

    def saved(self, name):
        with open(os.path.join(self.r.STATE, name + ".json")) as fh:
            return json.load(fh)

    def write_saved(self, name, doc):
        os.makedirs(self.r.STATE, exist_ok=True)
        with open(os.path.join(self.r.STATE, name + ".json"), "w") as fh:
            json.dump(doc, fh)

    # ---------------------------------------------------------------- tests

    def test_first_switch_writes_merged_profile_and_starts_unit(self):
        self.assertFalse(os.path.exists(os.path.join(self.r.STATE, "vhf.json")))
        out, _ = self.radio("vhf")
        # rxd knows only the file, so the built-in default must be on disk.
        self.assertEqual(self.saved("vhf"), self.r.PROFILES["vhf"])
        self.assertNotIn("vfo_offset", self.saved("vhf"))
        log = self.systemctl_log()
        self.assertIn("--user stop rxd@*.service", log)
        self.assertIn("--user start rxd@vhf.service", log)
        self.assertLess(log.index("--user stop rxd@*.service"),
                        log.index("--user start rxd@vhf.service"))
        self.assertEqual(self.up(), "rxd@vhf.service")
        self.assertEqual(self.r.active(), "vhf")
        self.assertIn("146.5200 MHz", out)

    def test_saved_edits_merge_over_defaults(self):
        self.write_saved("vhf", {"description": "2 m simplex"})
        self.radio("vhf")
        p = self.saved("vhf")
        self.assertEqual(p["description"], "2 m simplex")
        self.assertEqual(p["frequency"], 146520000.0)

    def test_no_profile_carries_the_speaker_volume(self):
        # rxd starts its speaker muted; a volume saved by an older radio is dropped
        for name, p in self.r.PROFILES.items():
            self.assertNotIn("volume", p, name)
        self.write_saved("vhf", {"volume": 0.9})
        self.assertNotIn("volume", self.r.profile("vhf"))
        self.radio("vhf")
        self.assertNotIn("volume", self.saved("vhf"))

    def test_switch_saves_profile_being_left_from_status(self):
        # An old SDR++-era file still carrying vfo_offset.
        self.write_saved("vhf", dict(self.r.PROFILES["vhf"], vfo_offset=-250000.0))
        self.run_unit("vhf")
        self.rxd.status = {"freq": 146940000.0, "mode": "FM",
                           "bandwidth": 10000.0, "gain_db": 28.0, "volume": 0.7}
        _, err = self.radio("js8")

        p = self.saved("vhf")
        self.assertEqual(p["frequency"], 146940000.0)
        self.assertEqual(p["demod"], "FM")
        self.assertEqual(p["demod_settings"]["bandwidth"], 10000.0)
        self.assertEqual(p["rtl"]["gain_db"], 28.0)
        self.assertEqual(p["rtl"]["gain"], 20)  # index kept alongside
        self.assertNotIn("volume", p)  # an unmute lasts until rxd next starts
        self.assertNotIn("vfo_offset", p)

        self.assertEqual(self.up(), "rxd@js8.service")
        self.assertEqual(self.r.active(), "js8")
        self.assertIn("--user start rxd@js8.service", self.systemctl_log())
        # rxd decodes JS8 itself: nothing else starts, the clock is checked.
        self.assertEqual(self.calls, [("clock", "JS8")])
        # vhf -> js8 crosses the Ham It Up's switch: asked, and confirmed
        self.assertIn("js8 needs the Ham It Up on UPCONVERT", err)
        self.assertEqual(self.switch_position(), "upconvert")

    def test_js8_profile_is_the_dial_and_the_speaker(self):
        p = self.r.PROFILES["js8"]
        self.assertEqual((p["frequency"], p["decoder"], p["sink"]),
                         (7078000.0, "js8", self.r.STATION.sink))
        self.assertNotIn("volume", p)  # rxd starts the speaker muted
        self.radio("js8")
        self.rxd.status = {"freq": 7080000.0, "mode": "USB", "bandwidth": 2800.0,
                           "gain_db": 3.7, "volume": 0.6}
        self.radio("vhf")
        p = self.saved("js8")
        self.assertEqual(p["frequency"], 7080000.0)
        self.assertNotIn("volume", p)  # turned up, but not saved: muted next time

    def test_rerun_active_profile_does_not_restart(self):
        self.radio("vhf")
        before = self.saved("vhf")
        self.rxd.status = {"freq": 146940000.0, "mode": "FM",
                           "bandwidth": 10000.0, "gain_db": 28.0, "volume": 0.7}
        self.clear_log()
        self.radio("vhf")
        log = self.systemctl_log()
        self.assertFalse([ln for ln in log if " start " in ln or " stop " in ln], log)
        self.assertEqual(self.up(), "rxd@vhf.service")
        self.assertEqual(self.saved("vhf"), before)  # live tuning not frozen

    FALLBACK = {"serial": "25120901", "wanted": "57818712", "fallback": True,
                "reason": "Fallback radio (SN 25120901)"}

    def test_on_the_fallback_nothing_asks_about_the_switch(self):
        self.run_unit("vhf")
        self.rxd.status = {"freq": 146.52e6, "mode": "FM", "sdr": self.FALLBACK}
        self.tty = FakeTty(tty=False)   # as rxd runs radio, for the clients
        out, err = self.radio("js8")
        self.assertEqual(self.up(), "rxd@js8.service")
        self.assertIn("Fallback radio (SN 25120901)", err)
        self.assertIn("fallback radio", out)
        self.assertNotIn("Ham It Up", out)

    def test_resume_leaves_the_fallback_and_keeps_the_tuning(self):
        self.radio("vhf")
        self.rxd.status = {"freq": 146.94e6, "mode": "FM", "sdr": self.FALLBACK}
        self.clear_log()
        self.radio("resume")
        self.assertIn("--user start rxd@vhf.service", self.systemctl_log())
        self.assertEqual(self.saved("vhf")["frequency"], 146.94e6)

    def test_active_profile_on_another_unit_is_restarted(self):
        # 'radio save NEW' makes NEW active while rxd@vhf still plays.
        self.run_unit("vhf")
        self.r.set_active("dcara")
        self.clear_log()
        self.radio("dcara")
        self.assertIn("--user start rxd@dcara.service", self.systemctl_log())
        self.assertEqual(self.up(), "rxd@dcara.service")

    def test_off_saves_and_stops(self):
        self.run_unit("vhf")
        self.rxd.status = {"freq": 162550000.0, "mode": "FM", "bandwidth": 12500.0}
        out, _ = self.radio("off")
        self.assertEqual(self.saved("vhf")["frequency"], 162550000.0)
        self.assertIn("--user stop rxd@*.service", self.systemctl_log())
        self.assertIsNone(self.up())
        self.assertIn("radio resume", out)

    def test_off_without_rxd_keeps_saved_profile(self):
        self.write_saved("vhf", dict(self.r.PROFILES["vhf"], frequency=146550000.0))
        self.r.set_active("vhf")
        self.radio("off")
        self.assertEqual(self.saved("vhf")["frequency"], 146550000.0)

    def test_a_channel_keeps_its_frequency(self):
        # Manual tuned to 40 m while cb19 ran (2026-12-02): leaving it saved
        # 7.239 MHz LSB into CB 19, and the Listen view lost the channel.
        ch = self.r.PROFILES["cb19"]
        self.run_unit("cb19")
        self.rxd.status = {"freq": 7239000.0, "mode": "LSB", "bandwidth": 2800.0, "gain_db": 3.7}
        self.radio("js8")
        p = self.r.profile("cb19")
        self.assertEqual((p["frequency"], p["demod"]), (ch["frequency"], "AM"))
        with self.assertRaises(SystemExit):   # nor saved there by name
            self.run_unit("cb19")
            self.radio("save", "cb19")
        # on the channel, its settings are saved as any profile's are
        self.run_unit("cb19")
        self.rxd.status = {"freq": ch["frequency"], "mode": "AM", "squelch": -60.0}
        self.radio("js8")
        p = self.saved("cb19")
        self.assertEqual(p["frequency"], ch["frequency"])
        self.assertEqual(p["demod_settings"]["squelchLevel"], -60.0)

    def test_stations_and_digital_bands_keep_their_frequency(self):
        # 105.3 FM left on 21.2 MHz AM came back as 21.2 MHz AM, and WSPR 15 m
        # was saved on 20.9064 MHz, where nothing decodes (2026-12-28).
        for name in ("fm-105.3", "am-820", "wspr-15m", "wspr", "js8-20m", "ghostnet"):
            with self.subTest(name):
                was = self.r.PROFILES[name]
                self.run_unit(name)
                self.rxd.status = {"freq": 20906400.0, "mode": "LSB", "bandwidth": 2800.0}
                self.radio("vhf")
                self.write_saved(name, dict(was, frequency=20906400.0))   # and one saved so before
                p = self.r.profile(name)
                self.assertEqual((p["frequency"], p["demod"]), (was["frequency"], was["demod"]))

    def test_a_channel_saved_off_its_frequency_is_the_channel_again(self):
        self.write_saved("cb19", dict(self.r.PROFILES["cb19"], frequency=7239000.0, demod="LSB",
                                      demod_settings={"bandwidth": 2800.0}))
        p = self.r.profile("cb19")
        self.assertEqual((p["frequency"], p["demod"]), (self.r.PROFILES["cb19"]["frequency"], "AM"))
        self.assertEqual(p["frequency"], 27185000.0)
        self.assertEqual(p["demod_settings"]["bandwidth"], 10000.0)   # AM's, not LSB's 2.8 kHz

    def test_save_active_and_new_name(self):
        self.run_unit("vhf")
        self.rxd.status = {"freq": 146580000.0, "mode": "FM", "bandwidth": 12500.0,
                           "gain_db": 33.8, "volume": 0.5}
        self.radio("save")
        self.assertEqual(self.saved("vhf")["frequency"], 146580000.0)
        self.assertEqual(self.saved("vhf")["rtl"]["gain_db"], 33.8)

        out, _ = self.radio("save", "simplex")
        p = self.saved("simplex")
        self.assertEqual(p["frequency"], 146580000.0)
        self.assertEqual(p["description"], "simplex")
        self.assertEqual(self.r.active(), "simplex")
        self.assertIn("saved simplex", out)

    def test_save_without_rxd_dies(self):
        self.r.set_active("vhf")
        with self.assertRaises(SystemExit):
            self.radio("save")

    def test_save_rejects_name_systemd_would_mangle(self):
        self.run_unit("vhf")
        with self.assertRaises(SystemExit):
            self.radio("save", "my profile")

    def test_resume_starts_active_profile(self):
        self.write_saved("vhf", dict(self.r.PROFILES["vhf"], frequency=146550000.0))
        self.r.set_active("vhf")
        self.radio("resume")
        self.assertEqual(self.up(), "rxd@vhf.service")
        self.assertEqual(self.saved("vhf")["frequency"], 146550000.0)

    def test_resume_when_up_is_a_no_op(self):
        self.run_unit("vhf")
        self.write_saved("vhf", self.r.PROFILES["vhf"])
        self.radio("resume")
        self.assertFalse([ln for ln in self.systemctl_log() if " start " in ln])

    def test_resume_with_nothing_active(self):
        out, _ = self.radio("resume")
        self.assertIn("no active profile", out)
        self.assertEqual(self.systemctl_log(), [])

    def test_failing_unit_dies_with_journal(self):
        open(os.path.join(self.fake, "fail"), "w").close()
        with self.assertRaises(SystemExit) as cm:
            self.radio("vhf")
        self.assertEqual(cm.exception.code, 1)
        _, err = self._last_err
        self.assertIn("dongle SN 57818712 is not plugged in", err)
        self.assertIn("rxd@vhf.service exited", err)
        log = self.systemctl_log()
        self.assertIn("--user stop rxd@vhf.service", log)  # no restart loop left behind
        with open(os.path.join(self.fake, "journalctl.log")) as fh:
            self.assertIn("--user -u rxd@vhf.service -n 15 --no-pager", fh.read())

    def test_start_command_failing_dies_with_journal(self):
        open(os.path.join(self.fake, "fail-start"), "w").close()
        with self.assertRaises(SystemExit):
            self.radio("vhf")
        _, err = self._last_err
        self.assertIn("rxd@vhf.service did not start: dongle SN 57818712", err)

    def test_upconverting_follows_frequency_unless_pinned(self):
        up = self.r.upconverting
        for name in self.r.PROFILES:
            self.assertEqual(self.r.PROFILES[name]["offset"], "auto", name)
        self.assertTrue(up(self.r.PROFILES["js8"]))
        self.assertTrue(up(self.r.PROFILES["am-820"]))
        self.assertFalse(up(self.r.PROFILES["vhf"]))
        self.assertFalse(up({"frequency": 7e6, "offset": "None"}))  # old saved, pinned
        self.assertTrue(up({"frequency": 146e6, "offset": "Ham-It-Up"}))
        self.assertFalse(up({"frequency": 7e6, "offset": "auto", "upconvert_below_hz": 5e6}))
        self.assertIn("Ham It Up bypass", self.r.summary("vhf", self.r.PROFILES["vhf"]))
        self.assertIn("Ham It Up upconvert", self.r.summary("js8", self.r.PROFILES["js8"]))

    def switch_position(self):
        return self.r.station_conf.read_switch(self.switch_file)["position"]

    def test_crossing_the_switch_asks_at_the_terminal(self):
        self.radio("am-820")                       # nothing confirmed: asked
        self.assertEqual((self.tty.asked, self.switch_position()), (1, "upconvert"))
        _, err = self.radio("noaa")                # to BYPASS: asked again
        self.assertIn("noaa needs the Ham It Up on BYPASS, and it's on UPCONVERT", err)
        self.assertIn("flip it to BYPASS, then press y", err)
        self.assertEqual((self.tty.asked, self.switch_position()), (2, "bypass"))
        self.assertEqual(self.up(), "rxd@noaa.service")
        _, err = self.radio("vhf")                 # the same side: nothing asked
        self.assertEqual(self.tty.asked, 2)
        self.assertNotIn("needs the Ham It Up", err)
        self.assertEqual(self.up(), "rxd@vhf.service")

    def test_cancel_stays_put(self):
        self.r.station_conf.confirm_switch("bypass", self.switch_file)
        self.radio("vhf")
        self.tty = FakeTty(["n"])
        with self.assertRaises(SystemExit):
            self.radio("js8")
        self.assertIn("not switched; still on vhf", self._last_err[1])
        self.assertEqual((self.up(), self.r.active(), self.switch_position()),
                         ("rxd@vhf.service", "vhf", "bypass"))

    def test_no_terminal_refuses_plainly(self):
        self.r.station_conf.confirm_switch("bypass", self.switch_file)
        self.radio("vhf")
        self.clear_log()
        self.tty = FakeTty(tty=False)
        with self.assertRaises(SystemExit):
            self.radio("js8")
        err = self._last_err[1]
        self.assertIn("not switched: js8 needs the Ham It Up on UPCONVERT, and it's on BYPASS", err)
        self.assertIn("rxd's web UI or rxd-tui", err)
        self.assertEqual(self.tty.asked, 0)
        self.assertEqual((self.up(), self.r.active(), self.switch_position()),
                         ("rxd@vhf.service", "vhf", "bypass"))
        self.assertFalse([ln for ln in self.systemctl_log() if " stop " in ln])
        # the same side needs no terminal
        self.radio("noaa")
        self.assertEqual(self.up(), "rxd@noaa.service")

    def test_resume_asks_nothing(self):
        # after a reboot nobody knows the switch, but resuming changes no side
        self.r.set_active("js8")
        self.tty = FakeTty(tty=False)
        self.radio("resume")
        self.assertEqual((self.up(), self.tty.asked, self.switch_position()),
                         ("rxd@js8.service", 0, "unknown"))

    def test_no_switch_asks_nothing(self):
        station = os.path.join(self.tmp, "station.json")
        with open(station, "w") as fh:
            json.dump({"upconverter": {"name": "Ham It Up", "switch": False}}, fh)
        old = os.environ.get("RXD_STATION")
        os.environ["RXD_STATION"] = station
        try:
            r = load_radio(self.home)
        finally:
            os.environ["RXD_STATION"] = old
        r.RXD_URL, r.RXD_START_SECS = self.rxd.url, 2
        r.check_clock = lambda *a: None
        self.r = r
        self.tty = FakeTty(tty=False)
        self.radio("vhf")
        self.radio("js8")
        self.assertEqual((self.up(), self.tty.asked), ("rxd@js8.service", 0))

    def test_capture_keeps_offset_mode(self):
        self.radio("js8")
        self.rxd.status = {"freq": 7078000.0, "mode": "USB",
                           "upconverter_hz": 125e6, "offset_mode": "auto"}
        self.radio("vhf")
        p = self.saved("js8")
        self.assertEqual(p["offset"], "auto")
        self.assertNotIn("upconverter_hz", p)

    def test_list_and_show(self):
        out, _ = self.radio()
        self.assertIn("ghostnet", out)
        out, _ = self.radio("show", "vhf")
        self.assertEqual(json.loads(out), self.r.PROFILES["vhf"])

    def test_capture_keeps_auto_gain_and_audio(self):
        st = {"gain_db": 16.6, "gain_auto": False,
              "audio": {"auto": True, "nr": True, "nr_setting": None, "filter": True,
                        "norm": False, "limit": True, "squelch": True, "active": ["nr"]}}
        p = self.r.capture(self.r.profile("noaa"), st)
        self.assertEqual((p["rtl"]["gain_db"], p["rtl"]["gain_auto"]), (16.6, False))
        self.assertEqual(p["audio"], {"auto": True, "filter": True, "norm": False,
                                      "limit": True, "squelch": True, "nr": None})

    def test_capture_keeps_squelch(self):
        p = self.r.capture(self.r.profile("vhf"), {"squelch": -55.0})
        self.assertEqual((p["demod_settings"]["squelchEnabled"],
                          p["demod_settings"]["squelchLevel"]), (True, -55.0))
        p = self.r.capture(p, {"squelch": None})
        self.assertFalse(p["demod_settings"]["squelchEnabled"])
        self.assertEqual(self.r.capture(p, {})["demod_settings"], p["demod_settings"])

    def test_wspr_profile_and_its_reporting_switch(self):
        p = self.r.profile("wspr")
        self.assertEqual((p["decoder"], p["wspr_report"]), ("wspr", True))
        self.assertNotIn("volume", p)
        self.assertTrue(self.r.upconverting(p))
        off = {"wspr": {"report": {"enabled": False, "call": "KA1PID", "grid": "EN52lk"}}}
        self.assertFalse(self.r.capture(p, off)["wspr_report"])
        # No callsign: rxd can't report, which says nothing about the setting.
        cant = {"wspr": {"report": {"enabled": False, "reason": "no callsign"}}}
        self.assertTrue(self.r.capture(p, cant)["wspr_report"])
        self.assertNotIn("wspr_report", self.r.capture(self.r.profile("js8"), off))

    def test_switch_to_wspr_checks_the_clock_and_nothing_else(self):
        self.radio("js8")
        self.calls.clear()
        self.radio("wspr")
        self.assertEqual(self.calls, [("clock", "WSPR")])
        self.assertEqual(self.up(), "rxd@wspr.service")
        self.assertEqual(self.saved("wspr")["decoder"], "wspr")

    def test_json_lists_profiles_for_the_web_ui(self):
        self.radio("js8")
        doc = json.loads(self.radio("--json")[0])
        self.assertEqual(doc["active"], "js8")
        rows = {r["name"]: r for r in doc["profiles"]}
        self.assertEqual(list(rows)[:2], ["ghostnet", "js8-160m"])
        self.assertEqual(rows["js8"], {"name": "js8", "description": "JS8, 40 m",
                                       "freq": 7078000.0, "mode": "USB", "upconvert": True,
                                       "js8": True, "decoder": "js8", "band": "40m",
                                       "plan": True, "group": "JS8", "bandwidth": 3000.0,
                                       "saved": True})
        self.assertEqual((rows["ghostnet"]["band"], rows["ghostnet"]["plan"]), ("40m", False))
        self.assertEqual((rows["wspr"]["decoder"], rows["wspr"]["js8"], rows["wspr"]["freq"]),
                         ("wspr", False, 7038600.0))
        self.assertIsNone(rows["vhf"]["decoder"])
        self.assertEqual((rows["fm-105.3"]["upconvert"], rows["fm-105.3"]["js8"],
                          rows["fm-105.3"]["mode"]), (False, False, "WFM"))
        self.assertTrue(rows["am-820"]["upconvert"])
        # every row has a group: the station file's are Favorites
        groups = {n: r["group"] for n, r in rows.items()}
        self.assertEqual((groups["fm-105.3"], groups["am-820"], groups["vhf"], groups["noaa"],
                          groups["wx7"], groups["gmrs20"], groups["cb19"], groups["wspr-20m"]),
                         ("Favorites", "Favorites", "Ham calling", "Weather",
                          "Weather", "GMRS and FRS", "CB", "WSPR"))
        self.assertEqual(sum(g == "CB" for g in groups.values()), 40)
        self.assertEqual(sum(g == "GMRS and FRS" for g in groups.values()), 22)
        self.assertEqual(sum(g == "Weather" for g in groups.values()), 7)

    def test_channels(self):
        P = self.r.PROFILES
        # NOAA weather: WX1 is noaa (and wx1 an alias), NFM 12.5 kHz
        wx = [P["noaa"]] + [P["wx%d" % i] for i in range(2, 8)]
        self.assertEqual([p["frequency"] for p in wx],
                         [162550000.0, 162400000.0, 162475000.0, 162425000.0, 162450000.0,
                          162500000.0, 162525000.0])
        self.assertEqual(P["noaa"]["description"], "NOAA weather WX1")
        self.assertEqual(self.r.ALIASES["wx1"], "noaa")
        self.assertTrue(all(p["demod"] == "FM" and p["demod_settings"]["bandwidth"] == 12500.0 for p in wx))
        # GMRS/FRS 1-22
        g = [P["gmrs%d" % i]["frequency"] for i in range(1, 23)]
        self.assertEqual((g[0], g[6], g[7], g[13], g[14], g[19], g[21]),
                         (462562500.0, 462712500.0, 467562500.0, 467712500.0, 462550000.0,
                          462675000.0, 462725000.0))
        self.assertEqual(P["gmrs8"]["description"], "FRS 8")
        self.assertNotIn("gmrs23", P)
        # CB 1-40 on the irregular plan, AM 10 kHz, through the upconverter
        cb = {i: P["cb%d" % i]["frequency"] / 1e3 for i in range(1, 41)}
        self.assertEqual((cb[1], cb[3], cb[4], cb[7], cb[8], cb[11], cb[12], cb[15], cb[16],
                          cb[19], cb[20], cb[22], cb[23], cb[24], cb[25], cb[26], cb[40]),
                         (26965, 26985, 27005, 27035, 27055, 27085, 27105, 27135, 27155,
                          27185, 27205, 27225, 27255, 27235, 27245, 27265, 27405))
        self.assertEqual(len(set(cb.values())), 40)
        self.assertEqual((P["cb9"]["description"], P["cb19"]["description"]),
                         ("CB 9 (emergency)", "CB 19 (highway)"))
        self.assertTrue(all(P["cb%d" % i]["demod"] == "AM" and
                            P["cb%d" % i]["demod_settings"]["bandwidth"] == 10000.0 for i in cb))
        self.assertTrue(self.r.upconverting(P["cb19"]))
        self.assertFalse(self.r.upconverting(P["gmrs1"]))

    def test_wx1_is_noaa(self):
        self.radio("wx1")
        self.assertEqual(self.up(), "rxd@noaa.service")

    def test_list_folds_the_channels(self):
        out, _ = self.radio()
        self.assertRegex(out, r"(?m)^  cb1-40 +40 channels AM ")
        self.assertRegex(out, r"(?m)^  gmrs1-22 +22 channels FM ")
        self.assertRegex(out, r"(?m)^  wx1-7 +7 channels FM ")
        self.assertNotRegex(out, r"(?m)^  cb19 ")
        self.assertIn("radio --all", out)
        # the active channel keeps its own line
        self.radio("cb19")
        out, _ = self.radio()
        self.assertRegex(out, r"(?m)^\* cb19 +27\.1850 MHz AM ")
        self.assertRegex(out, r"(?m)^  cb1-40 ")
        out, _ = self.radio("--all")
        self.assertRegex(out, r"(?m)^  cb40 +27\.4050 MHz AM ")
        self.assertRegex(out, r"(?m)^  gmrs22 +462\.7250 MHz FM ")
        self.assertNotIn("channels", out.split("\n\n")[0])


if __name__ == "__main__":
    unittest.main()
