#!/usr/bin/env python3
"""rxd: a small RTL-SDR receiver daemon, the receiver behind `radio`.

  rxd PROFILE                 receive with a radio profile (a name under
                              ~/.config/rxd/radio/ or a path to its JSON)
  rxd PROFILE --audio stdout  raw s16le mono 48 kHz on stdout instead
  rxd PROFILE --iq FILE|-     read cu8 IQ from a file or stdin, not a dongle
  rxd PROFILE --iq synth      a synthetic signal: noise plus a test tone
                              1500 Hz above the dial, for testing anything
                              but the radio itself
  rxd PROFILE --iq synth:walk[,seed=N][,pace=N]
                              a search with no radio and no GPS: a simulated
                              walk around a hidden transmitter (simwalk.py)

It reads the same profile JSON as `radio`, opens the dongle by serial,
demodulates one channel (USB, LSB, AM, FM or WFM) and plays it to a
PipeWire/PulseAudio sink. Control is over HTTP, on 127.0.0.1 by default:

  8073  HTTP JSON (docs/API.md): GET /api/v1/status, POST /api/v1/tune {"freq": 7078000,
        "mode": "USB", "bandwidth": 2800, "gain_db": 3.7, "volume": 0.2}
        ("gain_db" turns automatic gain off; "gain_auto": true turns it on;
        "audio_auto", "audio_nr", "audio_filter", "audio_norm", "audio_limit"
        and "audio_squelch" switch the listening clean-up)

A JS8 profile ("decoder": "js8") also decodes JS8 itself, with js8.py beside
rxd; GET /api/v1/js8 lists the messages. A WSPR
profile ("decoder": "wspr") decodes WSPR with wsprd and reports the spots to
WSPRnet as the station's call at its grid (/etc/rxd/station.json, see
docs/station.md); GET /api/v1/wspr lists them. Both decode
the audio before squelch and volume, so the volume is only the speaker's.

The speaker starts muted (volume 0) every time rxd starts, whatever the
profile says; /api/v1/tune {"volume": V} turns it up until rxd next starts.
The browser and rxd-tui stream (GET /api/v1/audio) is taken before the
volume, so it plays either way.

A profile's "frequency" is the dial: for USB, where a signal 1500 Hz up in
the audio is 1500 Hz above it.

SIGHUP re-reads the profile; SIGINT or SIGTERM stops.
"""
import argparse
import collections
import ctypes
import ctypes.util
import gzip
import json
import math
import os
import queue
import re
import signal
import socket
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# One BLAS thread. The filters are small matrix products, and OpenBLAS's
# default pool of one thread per core busy-waits between them: measured on
# the uConsole, a live run sat at 131% CPU with the pool and the DSP needed
# about 16% of one core without it. Set before numpy loads, or it is ignored.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

import numpy as np  # noqa: E402
from scipy import signal as sps  # noqa: E402

# rxd's version: the one place it is set. GET /api/v1/status reports it, and
# the release workflow refuses a tag that doesn't match it.
VERSION = "0.7.3"
# The HTTP API's version: the N in /api/vN/. It goes up only when a client
# written for the old one would misread the new one (docs/API.md).
API_VERSION = 1

STATE = os.path.expanduser("~/.config/rxd/radio")
# Where this file really is: bin/rxd is a link to it, and js8.py and the
# browser UI are installed beside it.
HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import station as station_conf  # noqa: E402
import hd as hd_mod  # noqa: E402
import location as location_conf  # noqa: E402
import find as find_mod  # noqa: E402
import maps as maps_mod  # noqa: E402
import simwalk  # noqa: E402
AUDIO_RATE = 48000
# A profile's "offset": "auto" (the default) upconverts below
# upconvert_below_hz when the station has an upconverter (station.json), since
# the R820T tunes no lower than about 24 MHz and an upconverter such as the
# Ham It Up is how HF gets in; "Ham-It-Up" always upconverts and "None" (or
# SDR++'s "Manual") never does. A profile's own upconverter_hz and
# upconvert_below_hz win over the station's. An upconverter's UPCONVERT/BYPASS
# switch may be physical: rxd can only report which way it should be.
OFFSET_MODES = ("auto", "Ham-It-Up", "None", "Manual")
# Profile sink descriptions -> PipeWire node names (None: default sink).
SINKS = {"Built-in Audio": None}
MODES = ("USB", "LSB", "AM", "FM", "WFM")
DECODERS = ("js8", "wspr", None)
DEFAULT_BW = {"USB": 2800.0, "LSB": 2800.0, "AM": 10000.0, "FM": 12500.0,
              "WFM": 150000.0}


def log(msg):
    print("rxd: " + msg, file=sys.stderr, flush=True)


_station = {"key": None, "st": None}


# On while rxd runs on the station's fallback dongle (sdr.fallback_serial).
_fallback = {"on": False}


def use_fallback(on=True):
    """Say rxd is on the fallback dongle: the station then has no upconverter."""
    _fallback["on"] = on
    _station["key"] = None   # read the station again


def station():
    """The station file (docs/station.md), read again whenever it changes."""
    path = station_conf.path()
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        mtime = None
    key = (path, mtime)
    if _station["key"] != key:
        st = station_conf.load(path)
        for p in st.problems:
            log("station: " + p)
        if _fallback["on"]:
            st.upconverter = None   # it's in front of the other dongle
        _station.update(key=key, st=st)
    return _station["st"]


# The station's grid: a live GPS fix, else the last one saved, else the
# station file's (location.py). Everything that needs the station's grid gets
# it from station_id(), which asks this.
_location = {"loc": None}


def location():
    if _location["loc"] is None:
        _location["loc"] = location_conf.Location(
            lambda: station().identity()[1], location_conf.SavedGrid(log=log),
            off_reason="GPS is off" if station().gpsd() is None else "rxd isn't reading the GPS")
    return _location["loc"]


def start_gps():
    """Read the GPS through gpsd, unless the station file or $RXD_GPSD says off."""
    addr = station().gpsd()
    loc = location()
    if addr is None:
        loc.off_reason = "GPS is off (station file or $RXD_GPSD)"
        log("gps: off")
        return None
    gps = location_conf.GpsLocation(addr, log=log)
    loc.attach(gps)
    return gps.start()


# ------------------------------------------------------------------ profile

def load_profile(spec):
    path = spec if os.sep in spec or spec.endswith(".json") else \
        os.path.join(STATE, spec + ".json")
    if not os.path.isfile(path):
        sys.exit("rxd: no profile at %s (save one with: radio show NAME > FILE)"
                 % path)
    with open(path, encoding="utf-8") as fh:
        p = json.load(fh)
    return p, path


def hd_program_value(v):
    """An HD program number: 0 is HD1 (the main program) ... 7 is HD8."""
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 7:
        raise ValueError("hd_program must be 0 (HD1) to 7 (HD8)")
    return v


def hd_profile(v):
    """A profile's "hd": true/false, or {"enabled": bool, "program": N} -> (enabled, program)."""
    if v is None:
        return True, 0
    if isinstance(v, bool):
        return v, 0
    if not isinstance(v, dict):
        raise ValueError('hd must be true, false or {"enabled": ..., "program": N}')
    enabled = v.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("hd.enabled must be true or false")
    return enabled, hd_program_value(v.get("program", 0))


VIEW_REACH = 400e3   # a browsed view further than this from the dial isn't of its band


class Settings:
    """What to receive. Shared between the control ports and the DSP thread."""

    def __init__(self, p, name=None):
        self.lock = threading.Lock()
        self.name = name
        self.apply_profile(p)

    def apply_profile(self, p):
        with self.lock:
            mode = p.get("demod", "USB")
            if mode not in MODES:
                raise ValueError("rxd does not demodulate %s" % mode)
            self.mode = mode
            ds = p.get("demod_settings", {})
            bw = float(ds.get("bandwidth", DEFAULT_BW[mode]))
            # SDR++'s 3000 Hz USB filter starts at 0; ours starts at 200 Hz.
            self.bandwidth = min(bw, 2800.0) if mode in ("USB", "LSB") else bw
            self.agc_attack = float(ds.get("agcAttack", 50.0))
            self.agc_decay = float(ds.get("agcDecay", 5.0))
            # The speaker starts muted, whatever the profile says: the audio
            # is for the device listening over the network, and the speaker
            # only plays once someone turns it up (POST /tune {"volume"}).
            # A reload (SIGHUP) keeps the level it has now.
            self.volume = getattr(self, "volume", 0.0)
            # SDR++'s squelchEnabled/squelchLevel, carried in demod_settings.
            self.squelch = float(ds["squelchLevel"]) if ds.get("squelchEnabled") and \
                ds.get("squelchLevel") is not None else None
            self.dial = float(p["frequency"])
            self.offset_mode = p.get("offset", "auto")
            if self.offset_mode not in OFFSET_MODES:
                raise ValueError("offset must be one of " + ", ".join(OFFSET_MODES))
            st = station()
            self.upconverter_hz = 0.0 if _fallback["on"] else \
                float(p.get("upconverter_hz", st.upconverter_hz))
            self.upconvert_below = float(p.get("upconvert_below_hz", st.upconvert_below_hz))
            rtl = p.get("rtl", {})
            self.serial = str(rtl.get("serial") or st.serial)
            self.gain_index = rtl.get("gain")
            # A saved gain_db wins; otherwise the index (SDR++'s convention)
            # is looked up in the dongle's gain table once it is open.
            self.gain_db = float(rtl["gain_db"]) if rtl.get("gain_db") is not None else None
            # Automatic RF gain (AutoGain), on unless the profile says false;
            # gain_db is then only where it starts.
            self.gain_auto = rtl.get("gain_auto", True) is not False
            self.audio = audio_settings(p.get("audio"))
            self.ppm = int(rtl.get("ppm", 0))
            self.bias_t = bool(rtl.get("biasT", False))
            sink = p["sink"] if "sink" in p else st.sink
            self.sink = SINKS.get(sink, sink)
            # What rxd decodes in this profile's audio: JS8, WSPR or nothing.
            self.decoder = p.get("decoder")
            if self.decoder not in DECODERS:
                raise ValueError("decoder must be one of " + ", ".join(d for d in DECODERS if d))
            self.wspr_report = bool(p.get("wspr_report", True))
            self.hd_enabled, self.hd_program = hd_profile(p.get("hd"))
            self.view = None   # browsing: where the captured band is centred (dial scale), or None
            self.version = getattr(self, "version", 0) + 1

    def snapshot(self):
        with self.lock:
            return dict(mode=self.mode, bandwidth=self.bandwidth, dial=self.dial,
                        upconverter=self.upconverter(),
                        offset_mode=self.offset_mode,
                        upconvert_below=self.upconvert_below,
                        agc_attack=self.agc_attack, agc_decay=self.agc_decay,
                        volume=self.volume, gain_db=self.gain_db, squelch=self.squelch,
                        wspr_report=self.wspr_report, gain_auto=self.gain_auto,
                        audio=dict(self.audio), hd_enabled=self.hd_enabled,
                        hd_program=self.hd_program, view=self.view, version=self.version)

    def upconverter(self):
        """The offset in effect for the current dial (call with the lock held)."""
        if self.offset_mode == "Ham-It-Up":
            return self.upconverter_hz
        if self.offset_mode == "auto" and self.dial < self.upconvert_below:
            return self.upconverter_hz
        return 0.0

    def update(self, freq=None, mode=None, bandwidth=None, gain_db=None,
               volume=None, squelch=Ellipsis, wspr_report=None, gain_auto=None,
               hd_program=None, hd_enabled=None, view=Ellipsis, **audio):
        with self.lock:
            if gain_auto is not None and not isinstance(gain_auto, bool):
                raise ValueError("gain_auto must be true or false")
            if hd_enabled is not None and not isinstance(hd_enabled, bool):
                raise ValueError("hd_enabled must be true or false")
            if hd_program is not None:
                hd_program = hd_program_value(hd_program)
            new_audio = audio_update(self.audio, audio)
            if wspr_report is not None:
                if not isinstance(wspr_report, bool):
                    raise ValueError("wspr_report must be true or false")
                self.wspr_report = wspr_report
            if mode is not None:
                mode = mode.upper()
                if mode not in MODES:
                    raise ValueError("mode must be one of " + ", ".join(MODES))
                if mode != self.mode and bandwidth is None:
                    self.bandwidth = DEFAULT_BW[mode]
                self.mode = mode
            if freq is not None:
                freq = float(freq)
                if not 100e3 <= freq <= 1.7e9:
                    raise ValueError("frequency out of range")
                self.dial = freq
                # Browsing ends when the dial goes where the view can't follow.
                if self.view is not None and abs(self.view - freq) > VIEW_REACH:
                    self.view = None
            if bandwidth is not None and float(bandwidth) > 0:
                self.bandwidth = float(bandwidth)
            if gain_db is not None:
                self.gain_db = float(gain_db)
                if gain_auto is None:  # a gain set by hand turns the automatic off
                    self.gain_auto = False
            if gain_auto is not None:
                self.gain_auto = gain_auto
            self.audio = new_audio
            if hd_enabled is not None:
                self.hd_enabled = hd_enabled
            if hd_program is not None:
                self.hd_program = hd_program
            if volume is not None:
                volume = float(volume)
                if not 0 <= volume <= 4:
                    raise ValueError("volume must be between 0 and 4")
                self.volume = volume
            if view is not Ellipsis:  # None (JSON null): back to the dial
                if view is not None:
                    view = float(view)
                    if not 100e3 <= view <= 1.7e9:
                        raise ValueError("view out of range")
                self.view = view
            if squelch is not Ellipsis:  # None (JSON null) turns it off
                if squelch is not None:
                    squelch = float(squelch)
                    if not -150 <= squelch <= 0:
                        raise ValueError("squelch must be in dBFS, -150 to 0, or null")
                self.squelch = squelch
            self.version += 1

    def set_find_gain(self, db):
        """The gain a search is using (find.py), whatever gain_auto says."""
        with self.lock:
            self.gain_db = float(db)

    def touch(self):
        """Have the DSP thread look at the settings again."""
        with self.lock:
            self.version += 1

    def set_auto_gain(self, db):
        """AutoGain's choice, kept unless gain_db was set by hand meanwhile."""
        with self.lock:
            if self.gain_auto:
                self.gain_db = float(db)
            return self.gain_auto


# ------------------------------------------------------------------ sources

_ASYNC_CB = ctypes.CFUNCTYPE(None, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint32,
                             ctypes.c_void_p)


class RtlSource:
    """An RTL-SDR dongle through librtlsdr (the library radio already uses).

    Reads run librtlsdr's async loop in a thread of their own, with 15 USB
    transfers of 256 kB in flight (about 1.3 s at 1488375 S/s). Read one
    block at a time with rtlsdr_read_sync, as rxd did until 0.5.0, the
    dongle loses whatever arrives while Python is busy between reads:
    measured on the CM4, 1.1% of the samples at 1488375 S/s. FM shrugs that
    off as a click; HD Radio's OFDM can't sync through it.
    """

    ASYNC_BUFS, ASYNC_LEN = 15, 262144
    # During a search (find.py) a transfer is this long instead, so samples
    # arrive soon after they are received: 16 kB at 240 kS/s. Still about a
    # second of them in flight.
    BRIEF_S, BRIEF_BUFS = 0.034, 30
    PENDING_S = 2.0   # bytes waiting for read_raw beyond this: drop the oldest

    FALLBACK_WAIT_S = 3.0   # for the wanted dongle to enumerate, before the fallback

    def __init__(self, serial, fallback=""):
        """Open the dongle with this serial ("": the first one found), or, when
        it isn't plugged in, the one with the serial fallback ("": none).
        .serial is the one opened and .fallback whether it's the fallback."""
        path = ctypes.util.find_library("rtlsdr")
        if not path:
            sys.exit("rxd: librtlsdr not found")
        lib = self.lib = ctypes.CDLL(path)
        lib.rtlsdr_get_device_usb_strings.argtypes = [
            ctypes.c_uint32, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
        lib.rtlsdr_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32]
        for fn in ("set_tuner_gain_mode", "set_tuner_gain", "set_freq_correction",
                   "set_bias_tee", "set_direct_sampling", "set_agc_mode"):
            if hasattr(lib, "rtlsdr_" + fn):  # bias-T is rtl-sdr-blog's
                getattr(lib, "rtlsdr_" + fn).argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.rtlsdr_set_sample_rate.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.rtlsdr_set_center_freq.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.rtlsdr_get_tuner_gains.argtypes = [ctypes.c_void_p,
                                               ctypes.POINTER(ctypes.c_int)]
        lib.rtlsdr_reset_buffer.argtypes = [ctypes.c_void_p]
        lib.rtlsdr_close.argtypes = [ctypes.c_void_p]
        lib.rtlsdr_read_sync.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        index = self.find(serial)
        self.wanted, self.fallback = serial, False
        if index is None and serial and fallback and fallback != serial:
            # At start-up the wanted one may only be slow to enumerate.
            deadline = time.monotonic() + self.FALLBACK_WAIT_S
            while index is None and time.monotonic() < deadline:
                time.sleep(0.25)
                index = self.find(serial)
            if index is None:
                index = self.find(fallback)
                if index is None:
                    sys.exit("rxd: dongle SN %s is not plugged in, nor is the fallback, SN %s"
                             % (serial, fallback))
                log("dongle SN %s is not plugged in: using the fallback, SN %s" % (serial, fallback))
                serial, self.fallback = fallback, True
        if index is None:
            sys.exit("rxd: dongle SN %s is not plugged in" % serial)
        self.serial = serial
        self.dev = ctypes.c_void_p()
        if lib.rtlsdr_open(ctypes.byref(self.dev), index) != 0:
            sys.exit("rxd: could not open dongle SN %s (is another rxd holding it? sudo fuser -v /dev/bus/usb/*/*)"
                     % serial)
        self.center = None
        self.rate = None
        self.lock = threading.Lock()
        self.has_async = hasattr(lib, "rtlsdr_read_async") and hasattr(lib, "rtlsdr_cancel_async")
        if self.has_async:
            lib.rtlsdr_read_async.argtypes = [ctypes.c_void_p, _ASYNC_CB, ctypes.c_void_p,
                                              ctypes.c_uint32, ctypes.c_uint32]
            lib.rtlsdr_cancel_async.argtypes = [ctypes.c_void_p]
        self.cond = threading.Condition()
        self.pending = bytearray()
        self.streaming = None      # the async thread, while it runs
        self.halted = True         # no stream because none was wanted, not because it failed
        self.brief = False         # short transfers, during a search
        self.total = 0             # samples received, ever
        self.read_at = 0           # the number of the first sample read last
        self.timing = find_mod.SampleClock(1)
        self.overruns = 0          # times read_raw fell PENDING_S behind and lost the oldest
        self._cb = _ASYNC_CB(self._on_data)  # kept: librtlsdr calls it from its thread

    def find(self, serial):
        """The index of the dongle with this serial ("": any), or None."""
        for i in range(self.lib.rtlsdr_get_device_count()):
            bufs = [ctypes.create_string_buffer(256) for _ in range(3)]
            if self.lib.rtlsdr_get_device_usb_strings(i, *bufs) == 0 and \
                    (not serial or bufs[2].value.decode(errors="replace") == serial):
                return i
        return None

    def _on_data(self, buf, n, _ctx):
        now = time.monotonic()
        data = ctypes.string_at(buf, n)
        with self.cond:
            self.pending += data
            self.total += n // 2
            self.timing.add(self.total, now)
            limit = int(2 * (self.rate or 2.4e6) * self.PENDING_S)
            if len(self.pending) > limit:
                del self.pending[:len(self.pending) - limit]
                self.overruns += 1
            self.cond.notify_all()

    def _stream(self):
        try:
            bufs, length = self.transfers()
            r = self.lib.rtlsdr_read_async(self.dev, self._cb, None, bufs, length)
            if r != 0:
                log("rtlsdr_read_async returned %d" % r)
        finally:
            with self.cond:
                self.streaming = None
                self.cond.notify_all()

    def transfers(self):
        """(how many USB transfers in flight, bytes in each)."""
        if not self.brief:
            return self.ASYNC_BUFS, self.ASYNC_LEN
        return self.BRIEF_BUFS, max(1, int(round(2 * (self.rate or 240000) * self.BRIEF_S /
                                                 16384))) * 16384

    def set_brief(self, on):
        """Short transfers on or off. Streaming restarts if that's a change."""
        with self.lock:
            if on != self.brief and self.dev is not None:
                self._stop_stream()
                self.brief = on

    def read_time(self):
        """When the first sample of the last read was received (time.monotonic's)."""
        with self.cond:
            return self.timing.time_of(self.read_at)

    def _start_stream(self):
        with self.cond:
            if self.streaming is None and self.dev is not None:
                self.halted = False
                self.pending = bytearray()
                self.timing.reset(self.rate or 2.4e6)
                self.lib.rtlsdr_reset_buffer(self.dev)
                self.streaming = threading.Thread(target=self._stream, name="rtlsdr", daemon=True)
                self.streaming.start()

    def _stop_stream(self):
        # halted first: a read waiting for samples then waits for the stream
        # to start again, rather than taking this for the dongle failing.
        with self.cond:
            self.halted = True
            t = self.streaming
        if t is not None:
            self.lib.rtlsdr_cancel_async(self.dev)
            t.join(timeout=3)

    def gains(self):
        n = self.lib.rtlsdr_get_tuner_gains(self.dev, None)
        arr = (ctypes.c_int * max(n, 0))()
        self.lib.rtlsdr_get_tuner_gains(self.dev, arr)
        return [g / 10.0 for g in arr]

    def configure(self, rate, ppm, bias_t):
        lib, dev = self.lib, self.dev
        lib.rtlsdr_set_direct_sampling(dev, 0)
        lib.rtlsdr_set_agc_mode(dev, 0)
        lib.rtlsdr_set_tuner_gain_mode(dev, 1)
        if ppm:
            lib.rtlsdr_set_freq_correction(dev, ppm)
        if hasattr(lib, "rtlsdr_set_bias_tee"):
            lib.rtlsdr_set_bias_tee(dev, int(bias_t))
        self.set_rate(rate)

    def set_rate(self, rate):
        with self.lock:
            if rate != self.rate and self.dev is not None:
                # Stop streaming: nothing read at the old rate gets through.
                self._stop_stream()
                self.lib.rtlsdr_set_sample_rate(self.dev, int(rate))
                self.lib.rtlsdr_reset_buffer(self.dev)
                with self.cond:
                    self.pending = bytearray()
                self.rate = rate

    def set_gain(self, db):
        with self.lock:
            if self.dev is not None:
                self.lib.rtlsdr_set_tuner_gain(self.dev, int(round(db * 10)))

    def set_center(self, hz):
        with self.lock:
            if self.dev is not None:
                self.lib.rtlsdr_set_center_freq(self.dev, int(hz))
            self.center = float(hz)

    def read(self, n):
        return cu8_to_complex(self.read_raw(n))

    def read_raw(self, n):
        """n samples as the dongle's own cu8 bytes (what nrsc5 reads)."""
        if self.has_async:
            return self._read_async(n)
        buf = (ctypes.c_uint8 * (2 * n))()
        got = ctypes.c_int()
        with self.lock:
            if self.dev is None:
                raise EOFError("closed")
            r = self.lib.rtlsdr_read_sync(self.dev, buf, 2 * n, ctypes.byref(got))
        if r != 0:
            raise IOError("rtlsdr_read_sync returned %d" % r)
        with self.cond:
            if self.timing.rate != self.rate:
                self.timing.reset(self.rate)
            self.read_at = self.total
            self.total += got.value // 2
            self.timing.add(self.total, time.monotonic())
        return np.frombuffer(buf, np.uint8, got.value)

    def _read_async(self, n):
        want = 2 * n
        deadline = time.monotonic() + 5.0
        while True:
            if self.streaming is None:
                # The lock: a rate change or a search starting may have stopped
                # the stream, and must finish before it starts again.
                with self.lock:
                    if self.dev is None:
                        raise EOFError("closed")
                    self._start_stream()
            with self.cond:
                while len(self.pending) < want and self.streaming is not None:
                    if self.dev is None:
                        raise EOFError("closed")
                    if time.monotonic() > deadline:
                        raise IOError("no samples from the dongle for 5 s")
                    self.cond.wait(0.5)
                if len(self.pending) >= want:
                    self.read_at = self.total - len(self.pending) // 2
                    out = bytes(self.pending[:want])
                    del self.pending[:want]
                    return np.frombuffer(out, np.uint8)
                if self.dev is None:
                    raise EOFError("closed")
                if not self.halted:
                    raise IOError("the dongle stopped streaming")

    def close(self):
        # Streaming stopped first, then under the lock: closing the device
        # in the middle of a read can crash librtlsdr.
        with self.lock:
            if self.dev is not None:
                self._stop_stream()
                self.lib.rtlsdr_close(self.dev)
                self.dev = None
        with self.cond:
            self.cond.notify_all()


class FileSource:
    """cu8 IQ from a file or stdin. Retuning only moves the software mixer."""

    paced = False  # nothing is lost by waiting: block rather than drop

    def __init__(self, path, center=None):
        self.fh = sys.stdin.buffer if path == "-" else open(path, "rb")
        self.center = center
        self.rate = None
        self.fixed_center = center is not None

    def gains(self):
        return []

    def configure(self, rate, ppm, bias_t):
        self.rate = rate

    def set_rate(self, rate):
        self.rate = rate

    def set_gain(self, db):
        pass

    def set_center(self, hz):
        if not self.fixed_center:
            self.center = float(hz)

    def read(self, n):
        return cu8_to_complex(self.read_raw(n))

    def read_raw(self, n):
        raw = self.fh.read(2 * n)
        if len(raw) < 2:
            raise EOFError
        return np.frombuffer(raw[: len(raw) // 2 * 2], np.uint8)

    def close(self):
        if self.fh is not sys.stdin.buffer:
            self.fh.close()


class SynthSource:
    """Noise plus a carrier at a fixed RF, paced in real time."""

    def __init__(self, tone_rf, snr_db=20.0):
        self.tone_rf = tone_rf
        self.amp = 10 ** (snr_db / 20) * 0.01
        self.center = None
        self.rate = None
        self.phase = 0.0
        self.t_next = None
        self.rng = np.random.default_rng(8)

    def gains(self):
        return [0.0, 3.7, 16.6, 37.2]

    def configure(self, rate, ppm, bias_t):
        self.rate = rate

    def set_rate(self, rate):
        self.rate = rate

    def set_gain(self, db):
        pass

    def set_center(self, hz):
        self.center = float(hz)

    def read(self, n):
        now = time.monotonic()
        if self.t_next is None:
            self.t_next = now
        if self.t_next > now:
            time.sleep(self.t_next - now)
        self.t_next += n / self.rate
        w = 2 * np.pi * (self.tone_rf - self.center) / self.rate
        ph = self.phase + w * np.arange(n)
        self.phase = (self.phase + w * n) % (2 * np.pi)
        noise = (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n))
        return (self.amp * np.exp(1j * ph) + 0.01 * noise).astype(np.complex64)

    def close(self):
        pass


# Every (I, Q) byte pair as one little-endian uint16 -> its complex sample.
_CU8 = (np.arange(256, dtype=np.float32) - 127.5) / 127.5
CU8_LUT = (_CU8[np.arange(65536) & 0xFF] + 1j * _CU8[np.arange(65536) >> 8]).astype(np.complex64)


def complex_to_cu8(x):
    """The inverse of cu8_to_complex, for a source with no bytes of its own (synth)."""
    v = np.empty(2 * len(x), np.float32)
    v[0::2], v[1::2] = x.real, x.imag
    return np.clip(np.round(v * 127.5 + 127.5), 0, 255).astype(np.uint8)


def cu8_to_complex(b):
    b = b[: len(b) // 2 * 2]
    return CU8_LUT[np.ascontiguousarray(b).view("<u2")]


# --------------------------------------------------------------------- sinks

class PulseSink:
    """Playback through libpulse-simple (PipeWire's Pulse server)."""

    class Spec(ctypes.Structure):
        _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32),
                    ("channels", ctypes.c_uint8)]

    class Attr(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint32) for n in
                    ("maxlength", "tlength", "prebuf", "minreq", "fragsize")]

    def __init__(self, device):
        path = ctypes.util.find_library("pulse-simple")
        if not path:
            sys.exit("rxd: libpulse-simple not found")
        lib = self.lib = ctypes.CDLL(path)
        lib.pa_simple_new.restype = ctypes.c_void_p
        lib.pa_simple_new.argtypes = [
            ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
            ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int)]
        lib.pa_simple_write.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                        ctypes.c_size_t, ctypes.POINTER(ctypes.c_int)]
        lib.pa_simple_free.argtypes = [ctypes.c_void_p]
        spec = self.Spec(3, AUDIO_RATE, 1)  # PA_SAMPLE_S16LE, mono
        # About 300 ms of buffer: enough to ride out a slow block.
        tl = AUDIO_RATE * 2 * 3 // 10
        attr = self.Attr(0xFFFFFFFF, tl, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
        err = ctypes.c_int()
        self.s = lib.pa_simple_new(None, b"rxd", 1, device.encode() if device else None,
                                   b"receiver", ctypes.byref(spec), None,
                                   ctypes.byref(attr), ctypes.byref(err))
        if not self.s:
            sys.exit("rxd: could not open audio sink %s (pulse error %d)"
                     % (device or "default", err.value))

    def write(self, pcm):
        err = ctypes.c_int()
        b = pcm.tobytes()
        if self.lib.pa_simple_write(self.s, b, len(b), ctypes.byref(err)) < 0:
            raise IOError("pulse write failed (%d)" % err.value)

    def close(self):
        self.lib.pa_simple_free(self.s)


class StdoutSink:
    def write(self, pcm):
        sys.stdout.buffer.write(pcm.tobytes())
        sys.stdout.buffer.flush()

    def close(self):
        pass


class NullSink:
    def write(self, pcm):
        pass

    def close(self):
        pass


# ----------------------------------------------------------------------- DSP

class FirDecimator:
    """FIR filter keeping only every D-th output, with history across blocks."""

    def __init__(self, taps, decim):
        self.taps = np.asarray(taps)[::-1].copy()
        self.decim = decim
        self.hist = np.zeros(len(taps) - 1, np.complex64 if np.iscomplexobj(taps)
                             else np.float32)
        self.phase = 0  # index into the next block of the next output
        self.count = 0  # samples taken in before this block

    def set_taps(self, taps):
        """New taps of the same length, keeping history and phase."""
        self.taps = np.asarray(taps)[::-1].copy()

    def __call__(self, x):
        n = len(self.taps)
        if np.iscomplexobj(x) and not np.iscomplexobj(self.hist):
            self.hist = self.hist.astype(np.complex64)
        xx = np.concatenate([self.hist, x])
        win = np.lib.stride_tricks.sliding_window_view(xx, n)
        out = win[self.phase::self.decim] @ self.taps
        consumed = len(x) - self.phase
        self.phase = (-consumed) % self.decim
        self.hist = xx[len(xx) - (n - 1):]
        self.count += len(x)
        return out.astype(np.complex64 if np.iscomplexobj(out) else np.float32)


class Agc:
    """Envelope-following gain, computed per 5 ms and interpolated between."""

    STEP = 240

    def __init__(self, attack, decay, rate=AUDIO_RATE, target=0.5):
        # SDR++'s attack and decay are per-second rates: a = rate / fs.
        self.a = 1 - (1 - min(attack / rate, 1.0)) ** self.STEP
        self.d = 1 - (1 - min(decay / rate, 1.0)) ** self.STEP
        self.env = 1e-4
        self.gain = target / self.env
        self.target = target

    def __call__(self, x):
        n = len(x)
        steps = max(n // self.STEP, 1)
        pk = np.abs(x[: steps * self.STEP]).reshape(steps, -1).max(axis=1) \
            if n >= self.STEP else np.array([np.abs(x).max() if n else 0.0])
        gains = np.empty(steps + 1)
        gains[0] = self.gain
        for i, e in enumerate(pk):
            k = self.a if e > self.env else self.d
            self.env += (e - self.env) * k
            self.env = max(self.env, e if e > 4 * self.env else 0.0, 1e-6)
            gains[i + 1] = self.target / self.env
        self.gain = gains[-1]
        g = np.interp(np.arange(n), np.linspace(0, n, steps + 1), gains)
        return x * g.astype(np.float32)


class Chain:
    """Shift and decimate -> channel filter -> demodulator -> 48 kHz audio.

    The frequency shift is folded into the first filter: its taps are the
    low-pass prototype moved up to the signal, and the output is turned back
    down at the decimated rate. Mixing every input sample first costs a
    complex exponential per sample, which at WFM's 1.2 MS/s alone was more
    than the CM4 has.

    hd=True (a WFM profile that may play HD Radio) runs at nrsc5's 1488375
    S/s with the dongle centred on the station, so its raw bytes can go to
    nrsc5 untouched. With no offset the first filter's taps are real, and
    filtering I and Q apart costs half a complex filter: measured on the CM4
    the whole chain then costs the same as the 1.2 MS/s one (about 22% of a
    core). 1488375 = 5 x 297675, and 297675 / 3 x 640/1323 is exactly 48 kHz,
    done by a polyphase resampler (hd.PolyResampler).
    """

    def __init__(self, mode, bandwidth, attack, decay, hd=False):
        self.mode = mode
        self.bandwidth = bandwidth
        self.hd = bool(hd and mode == "WFM")
        if self.hd:
            self.rate, self.if_rate = hd_mod.HD_RATE, hd_mod.HD_RATE / 5
            self.offset = 0.0
            cutoff = min(bandwidth / 2 + 15000, 100000)
        elif mode == "WFM":
            self.rate, self.if_rate = 1200000, 240000
            self.offset = 250000.0
            cutoff = min(bandwidth / 2 + 15000, 100000)
        else:
            self.rate, self.if_rate = 240000, AUDIO_RATE
            self.offset = 50000.0
            cutoff = 20000.0 if mode in ("USB", "LSB") else min(bandwidth / 2 + 2000, 20000)
        d1 = int(round(self.rate / self.if_rate))
        self.proto1 = sps.firwin(16 * d1 + 1, cutoff, fs=self.rate)
        self.stage1 = FirDecimator(self.proto1.astype(np.complex64), d1)
        if self.hd:  # I and Q apart, for no offset
            self.stage1_re = FirDecimator(self.proto1.astype(np.float32), d1)
            self.stage1_im = FirDecimator(self.proto1.astype(np.float32), d1)
        self.shift = None  # the offset stage1's taps are built for
        fs = self.if_rate
        if mode == "WFM":
            # stage1 already cuts at 90 kHz; a second filter adds nothing.
            self.chan = None
        elif mode in ("USB", "LSB"):
            lo, hi = 200.0, 200.0 + bandwidth
            half = (hi - lo) / 2
            proto = sps.firwin(255, half, fs=fs)
            fc = (lo + hi) / 2 * (1 if mode == "USB" else -1)
            taps = proto * np.exp(2j * np.pi * fc * np.arange(len(proto)) / fs)
            self.chan = FirDecimator(taps.astype(np.complex64), 1)
        else:
            self.chan = FirDecimator(sps.firwin(127, min(bandwidth / 2, fs / 2 * 0.9),
                                                fs=fs), 1)
        self.agc = Agc(attack, decay) if mode in ("USB", "LSB", "AM") else None
        self.prev = np.complex64(1)
        self.dc = 0.0
        if mode == "WFM":
            tau = 75e-6
            a = np.exp(-1 / (fs * tau))
            self.deemph = ([1 - a], [1, -a])
            self.deemph_zi = np.zeros(1)
            if self.hd:
                self.stage2 = FirDecimator(sps.firwin(63, 15000, fs=fs).astype(np.float32), 3)
                self.resample = hd_mod.PolyResampler(640, 1323, 15500.0, fs / 3, 32)
            else:
                self.stage2 = FirDecimator(sps.firwin(63, 15000, fs=fs), int(fs // AUDIO_RATE))
                self.resample = None
        self.level_db = -120.0

    def shift_decimate(self, x, offset):
        if self.hd and offset == 0:
            # Both stay in step with stage1 so a later offset carries on cleanly.
            y = (self.stage1_re(np.ascontiguousarray(x.real)) +
                 1j * self.stage1_im(np.ascontiguousarray(x.imag))).astype(np.complex64)
            self.stage1.count += len(x)
            self.stage1.phase = self.stage1_re.phase
            return y
        w = 2 * np.pi * offset / self.rate
        if offset != self.shift:
            n = np.arange(len(self.proto1))
            self.stage1.set_taps((self.proto1 * np.exp(1j * w * n)).astype(np.complex64))
            self.shift = offset
        first = self.stage1.count + self.stage1.phase
        y = self.stage1(x)
        m = first + self.stage1.decim * np.arange(len(y), dtype=np.int64)
        return y * np.exp(-1j * ((w * m) % (2 * np.pi))).astype(np.complex64)

    def fm(self, y):
        z = np.concatenate([[self.prev], y])
        self.prev = y[-1] if len(y) else self.prev
        return np.angle(z[1:] * np.conj(z[:-1])).astype(np.float32)

    def __call__(self, iq, offset):
        y = self.shift_decimate(iq, offset)
        if self.chan is not None:
            y = self.chan(y)
        if len(y):
            p = float(np.mean(np.abs(y) ** 2))
            self.level_db = float(10 * np.log10(p + 1e-12))
        if self.mode in ("USB", "LSB"):
            audio = self.agc(y.real.astype(np.float32))
        elif self.mode == "AM":
            env = np.abs(y).astype(np.float32)
            self.dc += (float(env.mean()) - self.dc) * 0.1 if len(env) else 0
            audio = self.agc(env - self.dc)
        elif self.mode == "FM":
            audio = self.fm(y) * (self.if_rate / (2 * np.pi * 5000.0))
        else:  # WFM
            d = self.fm(y) * (self.if_rate / (2 * np.pi * 75000.0))
            d, self.deemph_zi = sps.lfilter(*self.deemph, d, zi=self.deemph_zi)
            audio = self.stage2(d.astype(np.float32))
            if self.resample is not None:
                audio = self.resample(audio)
        return audio.astype(np.float32)


# ------------------------------------------------------- automatic RF gain

def db10(p):
    return float(10 * np.log10(p + 1e-12))


class AutoGain:
    """Picks the dongle's gain step from the raw IQ, a block at a time.

    The aim is the best signal-to-noise without overload. With an 8-bit ADC
    that means: enough gain that the band's noise floor (from the spectrum
    rxd already makes) sits well above the ADC's own quantisation noise, so
    the antenna sets the floor and not the ADC, and no more, since more gain
    only spends headroom. Overload shows as clipped samples (bytes 0 or 255)
    or an RMS near full scale; on the uConsole's R820T a crowded band
    compresses (the RMS stops rising with gain) before much clips.

    Measured 2026-11-06 on the box, 820 kHz AM through the Ham It Up: the
    carrier's SNR was best (47 dB) at 3.7-7.7 dB of gain, where the floor is
    7-11 dB over the ADC's, and fell to 34 dB at 30+ dB as the band compressed.

    After a start or a retune it steps once a second until it settles, then
    at most once every SLOW seconds. Under a WSPR or JS8 profile it then moves
    only in the gap between slots, so a decode never sees a step, unless the
    signal overloads or is far too low.
    """

    ADC_FLOOR_DB = -50.0   # 8-bit quantisation noise on make_spectrum's scale
    MARGIN_LO, MARGIN_HI, MARGIN_FAR = 6.0, 13.0, 2.0  # floor over the ADC's, dB
    RMS_HI, RMS_UP, RMS_URGENT = -10.0, -15.0, -5.0    # dBFS
    CLIP_HI, CLIP_UP, CLIP_URGENT = 1e-4, 1e-6, 1e-3   # fraction of I/Q values
    URGENT_DROP = 6.0      # dB: an overload steps down at least this far
    FAST, SLOW = 1.0, 5.0  # seconds between steps while settling / after
    SETTLE_FOR = 30.0      # seconds of fast steps at most
    # The floor doesn't always move dB for dB: on WFM at 93.3 MHz the R820T's
    # floor rose 11 dB for its 0 -> 3.7 dB step, so neither was in the band
    # and the loop flipped between them every second (2026-11-06). A step
    # that would undo the last one within REVERSAL_S is refused, the loop
    # holds the higher gain, and that move waits BAR_S. Overload isn't barred.
    REVERSAL_S, BAR_S = 120.0, 600.0
    # Decoder -> (slot period, gap start, gap end), seconds into the period.
    # WSPR records 114 s from the even minute; a JS8 Normal frame ends 13.1 s
    # into its 15 s slot.
    SLOTS = {"wspr": (120.0, 114.5, 119.5), "js8": (15.0, 13.3, 14.8)}

    def __init__(self, gains, decoder=None):
        self.gains = sorted(set(float(g) for g in gains))
        self.decoder = decoder
        self.key = None          # what it settled for: (mode, tuner MHz)
        self.spec_seq = None     # the last spectrum it took a floor from
        self.fresh_from = 0      # the first block read at the current gain
        self.steps = 0
        self.state = "settling"
        self.reason = None
        self.last = {}
        self.cpu = 0.0
        self.reset(0.0)

    def reset(self, now):
        """Start settling again (a start, a retune or auto turned back on)."""
        self.t_dec = self.t_short = self.t_start = now
        self.acc = [0, 0, 0.0, []]   # clipped values, samples, sum |x|^2, floors
        self.short = [0, 0, 0.0]
        self.skip = 0
        self.settling = True
        self.holds = 0
        self.state = "settling"
        self.last_step = None    # (from, to, when) of the last non-overload step
        self.barred = {}         # (index, direction) -> until when

    @staticmethod
    def measure(x):
        """(clipped I/Q values, samples, sum of |x|^2) for a block from the dongle."""
        v = x.view(np.float32)
        # cu8 bytes 0 and 255 are -1.0 and +1.0; 1 and 254 are 0.992.
        return int(np.count_nonzero(np.abs(v) > 0.995)), len(x), float(np.dot(v, v))

    @staticmethod
    def floor_of(bins):
        """The band's noise floor: the 20th percentile of the spectrum, without
        the outer tenths (the dongle's filter rolls off) or the DC spike."""
        b = np.asarray(bins, np.float32)
        n = len(b)
        if n < 40:
            return None
        e, mid = n // 10, n // 2
        return float(np.percentile(np.concatenate([b[e:mid - 6], b[mid + 6:n - e]]), 20))

    def index(self, gain):
        g = self.gains
        return int(np.argmin([abs(x - (gain or 0.0)) for x in g]))

    def in_gap(self, wall):
        period, a, b = self.SLOTS[self.decoder]
        return a <= wall % period < b

    def decide(self, clip, rms, margin, i):
        """(-1, 0 or +1, why) for one window of measurements at gain step i."""
        g = self.gains
        down = None
        if clip > self.CLIP_HI:
            down = "clipping"
        elif rms > self.RMS_HI:
            down = "near full scale"
        elif margin is not None and margin > self.MARGIN_HI:
            down = "more gain than the noise needs"
        if down:
            return (-1, down) if i > 0 else (0, down + ", at the lowest gain")
        if margin is not None and margin < self.MARGIN_LO:
            if i + 1 >= len(g):
                return 0, "noise near the ADC's, at the highest gain"
            if clip > self.CLIP_UP or rms + (g[i + 1] - g[i]) > self.RMS_UP:
                return 0, "noise near the ADC's, but no headroom for more"
            return 1, "noise near the ADC's"
        return 0, "the antenna sets the noise floor, with headroom"

    def target(self, i, d, urgent=False):
        g = self.gains
        if d < 0 and urgent:
            lower = [j for j in range(i) if g[j] <= g[i] - self.URGENT_DROP]
            return lower[-1] if lower else 0
        return max(0, min(len(g) - 1, i + d))

    def jump(self, i, d, rms, margin):
        """While settling: the step nearest the middle of the target, at least
        one step in direction d."""
        g = self.gains
        mid = (self.MARGIN_LO + self.MARGIN_HI) / 2
        if d < 0:
            move = max(rms - self.RMS_UP, (margin - mid) if margin is not None else 0.0)
            want = g[i] - 0.75 * move  # the floor seldom falls dB for dB
            j = min(range(i), key=lambda k: abs(g[k] - want)) if i else 0
        else:
            move = min(mid - margin, self.RMS_UP - rms)
            want = g[i] + 0.75 * move
            j = min(range(i + 1, len(g)), key=lambda k: abs(g[k] - want)) \
                if i + 1 < len(g) else i
        return j

    def observe(self, x, gain, now, wall, floor=None):
        """One block of IQ in (with a new noise floor, if there is one); the
        gain to step to, or None to stay where it is."""
        if not self.gains:
            return None
        if self.skip > 0:      # blocks read before the last step
            self.skip -= 1
            return None
        c, n, pw = self.measure(x)
        for a in (self.acc, self.short):
            a[0] += c
            a[1] += n
            a[2] += pw
        if floor is not None:
            self.acc[3].append(floor)
        i = self.index(gain)
        if now - self.t_short >= self.FAST and self.short[1]:
            sc, sn, sp = self.short
            self.short = [0, 0, 0.0]
            self.t_short = now
            clip, rms = sc / (2.0 * sn), db10(sp / sn)
            fl = self.acc[3][-3:]
            margin = float(np.median(fl)) - self.ADC_FLOOR_DB if fl else None
            if (clip > self.CLIP_URGENT or rms > self.RMS_URGENT) and i > 0:
                return self.step(i, self.target(i, -1, urgent=True), now, "overload")
            if not self.settling and margin is not None and margin < self.MARGIN_FAR:
                d, why = self.decide(clip, rms, margin, i)
                if d > 0:
                    return self.step(i, i + 1, now, "noise far too near the ADC's")
        if now - self.t_dec < (self.FAST if self.settling else self.SLOW):
            return None
        cl, n, pw, fl = self.acc
        if not n:
            return None
        clip, rms = cl / (2.0 * n), db10(pw / n)
        floor_db = float(np.median(fl)) if fl else None
        margin = floor_db - self.ADC_FLOOR_DB if floor_db is not None else None
        if not self.settling and self.decoder in self.SLOTS and not self.in_gap(wall):
            d, why = self.decide(clip, rms, margin, i)
            if d:  # keep measuring; step in the gap
                self.state, self.reason = "waiting for the gap between slots", why
            return None
        self.last = {"clip": clip, "rms_dbfs": round(rms, 1),
                     "floor_db": None if floor_db is None else round(floor_db, 1),
                     "margin_db": None if margin is None else round(margin, 1)}
        self.acc = [0, 0, 0.0, []]
        self.t_dec = now
        d, why = self.decide(clip, rms, margin, i)
        self.reason = why
        if d and why not in ("clipping", "near full scale"):
            if self.barred.get((i, d), -1.0) > now:
                d, why = 0, why + "; held, as the step flip-flopped"
                self.reason = why
            elif self.last_step and now - self.last_step[2] < self.REVERSAL_S and \
                    (self.last_step[1] - self.last_step[0]) * d < 0:
                self.barred[(i, d) if d < 0 else (self.last_step[0], -1)] = now + self.BAR_S
                if d < 0:  # stay up here
                    d, why = 0, why + "; held, as the step flip-flopped"
                    self.reason = why
        if d:
            self.holds = 0
            j = self.jump(i, d, rms, margin) if self.settling else i + d
            if why not in ("clipping", "near full scale"):
                self.last_step = (i, j, now)
            return self.step(i, j, now, why)
        self.holds += 1
        if self.settling and (self.holds >= 2 or now - self.t_start > self.SETTLE_FOR):
            self.settling = False
        self.state = "settling" if self.settling else "holding"
        return None

    def step(self, i, j, now, why):
        self.reason = why
        self.acc = [0, 0, 0.0, []]
        self.short = [0, 0, 0.0]
        self.t_dec = self.t_short = now
        self.holds = 0
        if j == i:
            return None
        self.steps += 1
        self.state = "settling" if self.settling else "stepped"
        return self.gains[j]

    def status(self):
        return dict(self.last, state=self.state, reason=self.reason, steps=self.steps,
                    cpu=round(self.cpu, 4))


# ------------------------------------------------------- listening audio

# audio_* in /api/tune and the profile's "audio": {...}. nr is None for "by
# mode": on for voice (AM, FM, USB, LSB), off for WFM, whose music the
# noise estimate would eat into on long notes.
AUDIO_KEYS = ("auto", "nr", "filter", "norm", "limit", "squelch")


def audio_settings(p):
    a = {k: True for k in AUDIO_KEYS}
    a["nr"] = None
    return audio_update(a, {"audio_" + k: v for k, v in (p or {}).items()})


def audio_update(cur, fields):
    out = dict(cur)
    for name, v in fields.items():
        k = name[len("audio_"):] if name.startswith("audio_") else None
        if k not in AUDIO_KEYS:
            raise ValueError("unknown audio setting %s" % name)
        if not (isinstance(v, bool) or (k == "nr" and v is None)):
            raise ValueError("%s must be true or false%s" % (name, " or null" if k == "nr" else ""))
        out[k] = v
    return out


class NoiseReducer:
    """Spectral subtraction on 48 kHz audio: 512-point frames, half overlap.

    The noise is each bin's smoothed power at its quietest, let rise
    RISE_DB_S a second so it follows a changing band; a bin keeps
    1 - OVER * noise / power of itself, but never less than FLOOR. About
    11 ms of delay.
    """

    N, H = 512, 256
    RISE_DB_S = 3.0        # a held note 40 dB over the noise lasts ~13 s untouched
    OVER = 4.0             # the quietest of a smoothed power reads low: make up
    FLOOR = 0.18           # -15 dB
    SMOOTH = 0.2

    def __init__(self):
        n = np.arange(self.N)
        self.win = np.sqrt(0.5 - 0.5 * np.cos(2 * np.pi * n / self.N)).astype(np.float32)
        self.buf = np.zeros(self.H, np.float32)       # input not yet framed
        self.fifo = np.zeros(self.H, np.float32)      # output not yet given out
        self.tail = np.zeros(self.H, np.float32)      # overlap from the last frame
        self.rise = 10 ** (self.RISE_DB_S * self.H / AUDIO_RATE / 10)
        self.s = None          # smoothed power per bin
        self.noise = None

    def __call__(self, a):
        N, H = self.N, self.H
        data = np.concatenate([self.buf, a.astype(np.float32)])
        m = (len(data) - H) // H
        if m > 0:
            fr = np.lib.stride_tricks.sliding_window_view(data, N)[::H][:m]
            X = np.fft.rfft(fr * self.win, axis=1)
            P = (X.real ** 2 + X.imag ** 2).astype(np.float64)
            if self.s is None:  # start from the typical bin, so a tone isn't "noise"
                self.s = P[0].copy()
                self.noise = np.minimum(P[0], np.median(P[0]))
            S, _ = sps.lfilter([self.SMOOTH], [1, self.SMOOTH - 1], P, axis=0,
                               zi=(1 - self.SMOOTH) * self.s[None, :])
            # noise_k = min(noise_{k-1} * rise, S_k), all frames at once
            r = self.rise ** np.arange(1, m + 1)[:, None]
            runs = np.minimum.accumulate(np.vstack([self.noise[None, :], S / r]), axis=0)[1:]
            Nk = runs * r
            self.s, self.noise = S[-1], Nk[-1]
            G = np.maximum(1 - self.OVER * Nk / (S + 1e-20), self.FLOOR)
            y = np.fft.irfft(X * G, n=N, axis=1).astype(np.float32) * self.win
            out = (np.vstack([self.tail[None, :], y[:-1, H:]]) + y[:, :H]).ravel()
            self.tail = y[-1, H:].copy()
            self.buf = data[m * H:]
            self.fifo = np.concatenate([self.fifo, out])
        else:
            self.buf = data
        n = len(a)
        res, self.fifo = self.fifo[:n], self.fifo[n:]
        if len(res) < n:   # can't happen with the H samples banked first
            res = np.concatenate([res, np.zeros(n - len(res), np.float32)])
        return res


def soft_limit(a, knee=0.6, ceil=0.97):
    """Unchanged below knee; above it, a tanh curve up to ceil."""
    m = np.abs(a) > knee
    if not m.any():
        return a
    y = a.copy()
    v = np.abs(a[m])
    y[m] = np.sign(a[m]) * (knee + (ceil - knee) * np.tanh((v - knee) / (ceil - knee)))
    return y


class AudioFx:
    """Clean-up for listening: never on the audio a decoder gets.

    In order: an automatic noise squelch (NFM), a hum and DC filter (on NFM a
    300-3500 Hz voice band, so sub-audible tones and the discriminator's hiss
    go too), the noise reducer, a loudness normaliser so quiet and loud
    stations come out alike, and a soft limiter.
    """

    # mode -> (high-pass Hz, its order, low-pass Hz or None)
    FILTERS = {"USB": (100.0, 2, None), "LSB": (100.0, 2, None), "AM": (100.0, 4, None),
               "FM": (300.0, 6, 3500.0), "WFM": (30.0, 2, None)}
    TARGET_DB = -20.0                  # RMS the normaliser aims at, dBFS
    GAIN_MIN_DB, GAIN_MAX_DB = -20.0, 12.0  # +12: dead air stays quiet
    NORM_GATE_DB = -60.0               # quieter than this doesn't move it
    SQ_BAND = (8000.0, 16000.0)        # NFM noise squelch measures here
    SQ_OPEN_DB, SQ_CLOSE_DB = 6.0, 3.0  # quieter than pure noise by, to open/close
    SQ_HANG = 3                        # blocks it stays open after the signal goes

    def __init__(self, mode, bandwidth):
        self.mode, self.bandwidth = mode, bandwidth
        hp, order, lp = self.FILTERS[mode]
        sos = sps.butter(order, hp, "highpass", fs=AUDIO_RATE, output="sos")
        if lp:
            sos = np.vstack([sos, sps.butter(6, lp, "lowpass", fs=AUDIO_RATE, output="sos")])
        self.sos = sos
        self.zi = np.zeros((sos.shape[0], 2))
        self.nr = NoiseReducer()
        self.level = None      # the normaliser's loudness estimate, dBFS
        self.gain = 1.0
        self.sq_open, self.sq_hang = True, 0
        self.sq_ref = self.noise_ref(bandwidth) if mode == "FM" else None
        self.sq_quiet = None   # dB quieter than pure noise, last block
        self.active = []
        self.cpu = 0.0

    @classmethod
    def hf_power(cls, a):
        if len(a) < 64:
            return None
        X = np.fft.rfft(a)
        f = np.fft.rfftfreq(len(a), 1.0 / AUDIO_RATE)
        sel = (f >= cls.SQ_BAND[0]) & (f < cls.SQ_BAND[1])
        return float(np.mean(X.real[sel] ** 2 + X.imag[sel] ** 2)) / len(a)

    @classmethod
    def noise_ref(cls, bandwidth):
        """What the NFM discriminator gives for noise alone, in SQ_BAND: it
        depends only on the channel filter, not on the noise's level."""
        rng = np.random.default_rng(5)
        ch = Chain("FM", bandwidth, 0, 0)
        x = (rng.standard_normal(72000) + 1j * rng.standard_normal(72000)).astype(np.complex64)
        a = ch(x * 0.01, 50000.0)
        return cls.hf_power(a[len(a) // 3:])

    def nr_on(self, opt):
        return opt["nr"] if opt["nr"] is not None else self.mode != "WFM"

    def squelch(self, a):
        p = self.hf_power(a)
        if p is None or not self.sq_ref:
            return
        self.sq_quiet = db10(self.sq_ref) - db10(p)
        if self.sq_quiet >= (self.SQ_CLOSE_DB if self.sq_open else self.SQ_OPEN_DB):
            self.sq_open, self.sq_hang = True, self.SQ_HANG
        elif self.sq_hang > 0:
            self.sq_hang -= 1
        else:
            self.sq_open = False

    def normalise(self, a, adapt):
        lv = db10(float(np.mean(a * a))) if len(a) else -120.0
        if adapt and lv > self.NORM_GATE_DB:
            if self.level is None:
                self.level = lv
            self.level += (lv - self.level) * (0.35 if lv > self.level else 0.03)
        g_db = 0.0 if self.level is None else \
            min(max(self.TARGET_DB - self.level, self.GAIN_MIN_DB), self.GAIN_MAX_DB)
        g = 10 ** (g_db / 20)
        ramp = np.linspace(self.gain, g, len(a), endpoint=False, dtype=np.float32) \
            if len(a) else 1.0
        self.gain = g
        return a * ramp

    def __call__(self, a, opt, manual_squelch=False):
        """Audio for the speaker and the phone. opt is Settings.audio."""
        t0 = time.thread_time()
        act = []
        if not opt["auto"]:
            self.sq_open = True
            self.active = act
            return a
        if self.mode == "FM" and opt["squelch"] and not manual_squelch:
            self.squelch(a)
            act.append("squelch")
        else:
            self.sq_open = True
        if opt["filter"]:
            a, self.zi = sps.sosfilt(self.sos, a, zi=self.zi)
            a = a.astype(np.float32)
            act.append("filter")
        if self.nr_on(opt):
            a = self.nr(a)
            act.append("nr")
        if not self.sq_open:
            a = np.zeros_like(a)
        if opt["norm"]:
            a = self.normalise(a, adapt=self.sq_open)
            act.append("norm")
        if opt["limit"]:
            a = soft_limit(a)
            act.append("limit")
        self.active = act
        dt = time.thread_time() - t0
        self.cpu += (dt / (len(a) / AUDIO_RATE) - self.cpu) * 0.05 if len(a) else 0
        return a.astype(np.float32)

    def status(self, opt):
        return {"auto": opt["auto"], "nr": bool(self.nr_on(opt)), "nr_setting": opt["nr"],
                "filter": opt["filter"], "norm": opt["norm"], "limit": opt["limit"],
                "squelch": opt["squelch"], "active": list(self.active),
                "squelch_open": self.sq_open if "squelch" in self.active else None,
                "norm_gain_db": round(db10(self.gain ** 2), 1) if "norm" in self.active else None,
                "cpu": round(self.cpu, 4)}


# -------------------------------------------------------------------- engine

# ------------------------------------------------------- signals in the band

# Digital modes' windows: a signal inside one is that mode, tuned at its dial
# (USB, 3 kHz), not guessed from its shape. (lo, hi, name, dial), on the dial's scale.
def _windows():
    out = []
    ft8 = (1840000, 3573000, 5357000, 7074000, 10136000, 14074000, 18100000, 21074000,
           24915000, 28074000, 50313000, 144174000)
    ft4 = (3575000, 7047500, 10140000, 14080000, 18104000, 21140000, 24919000, 28180000,
           50318000)
    js8 = (1843500, 3578000, 5363000, 7078000, 10130000, 14078000, 18104000, 21078000,
           24922000, 28078000, 50318000, 144178000)
    wspr = (1836600, 3568600, 5364700, 7038600, 10138700, 14095600, 18104600, 21094600,
            24924600, 28124600, 50293000, 144489000)
    out += [(d, d + 3000, "FT8", d) for d in ft8]
    out += [(d, d + 3000, "FT4", d) for d in ft4]
    out += [(d, d + 3000, "JS8", d) for d in js8]
    out += [(d + 1400, d + 1600, "WSPR", d) for d in wspr]
    return tuple(out)


DIGITAL_WINDOWS = _windows()


class SignalFinder:
    """Signals that keep coming back, from the spectrum rxd already makes.

    Each FFT bin keeps how often, over the last few seconds, it has stood
    6 dB over the noise floor. Runs of bins that do it at least a fifth of the
    time are a signal: voice that comes and goes counts, a moment's noise
    doesn't. Each gets a guess at what it is from its shape (width, a carrier,
    a digital mode's window) and the tuning that would play it. A steady,
    one-bin line is a spur of the receiver's own, and an edge of the band
    captured is its filter, so neither is a signal."""

    TAU = 4.0          # seconds of memory
    OVER_DB = 6.0      # above the floor, to count
    ACTIVE = 0.2       # of the time, to be a signal
    EVERY = 5          # spectra between looks (about 2 a second)
    MAX = 24

    # What a signal is comes from its history, not its latest shape: each look
    # votes, older votes fade (HALF_LIFE), and the kind changes only when
    # another holds SWITCH of the votes. Unheard for FORGET, it's forgotten,
    # and what's there next is judged afresh.
    HALF_LIFE = 60.0
    SWITCH = 0.6
    FORGET = 120.0

    def __init__(self):
        self.key = None
        self.start = None
        self.n = 0
        self.t = 0.0
        self.tracks = []
        self.signals = []

    def feed(self, p, start, stop, dt=0.1):
        """p: the FFT's linear power, bins across start..stop Hz (the dial's scale)."""
        key = (len(p), round(stop - start))
        db = 10 * np.log10(p + 1e-12)
        if key == self.key and start != self.start:   # the band slid (browsing): slide the memory
            k = int(round((start - self.start) / ((stop - start) / len(p))))
            if abs(k) < len(p) // 2:
                self.occ, self.pw = np.roll(self.occ, -k), np.roll(self.pw, -k)
                if k > 0:
                    self.occ[-k:], self.pw[-k:] = 0.0, p[-k:]
                elif k < 0:
                    self.occ[:-k], self.pw[:-k] = 0.0, p[:-k]
            else:
                self.key = None
        self.start = start
        if key != self.key:   # retuned: start over
            self.key, self.occ, self.pw, self.n, self.signals = key, np.zeros(len(p)), p.copy(), 0, []
            self.tracks = []
            self.floor = float(np.percentile(db, 20))
        self.t += dt
        a = min(1.0, dt / self.TAU)
        self.floor += (float(np.percentile(db, 20)) - self.floor) * min(1.0, dt / 1.0)
        self.now = db > self.floor + self.OVER_DB
        self.occ += (self.now - self.occ) * a
        self.pw += (p - self.pw) * a
        self.n += 1
        if self.n % self.EVERY == 0:
            self.signals = self.find(start, stop)
        return self.signals

    def find(self, start, stop):
        n = len(self.occ)
        hz = (stop - start) / n
        act = self.occ >= self.ACTIVE
        # close gaps of up to 2 bins (a pause between syllables, an AM carrier's notch)
        idx = np.flatnonzero(act)
        runs = []
        for i in idx:
            if runs and i - runs[-1][1] <= 3:
                runs[-1][1] = i
            else:
                runs.append([i, i])
        pdb = 10 * np.log10(self.pw + 1e-12)
        edge = max(2, n // 50)
        out = []
        for lo, hi in runs:
            if lo < edge or hi >= n - edge:
                continue
            seg, occ = pdb[lo:hi + 1], self.occ[lo:hi + 1]
            width = (hi - lo + 1) * hz
            w = self.pw[lo:hi + 1]
            center = start + (lo + float((np.arange(len(w)) * w).sum() / w.sum()) + 0.5) * hz
            k = int(np.argmax(seg))
            peak, med = float(seg[k]), float(np.median(seg))
            # carriers: local maxima 8 dB over the signal's median, 3 kHz apart, strongest first
            cand = [i for i in range(len(seg)) if seg[i] - med >= 8 and
                    (i == 0 or seg[i] >= seg[i - 1]) and (i == len(seg) - 1 or seg[i] >= seg[i + 1])]
            peaks = []
            for i in sorted(cand, key=lambda i: -seg[i]):
                if all(abs(i - j) * hz >= 3000 for j in peaks) and len(peaks) < 4:
                    peaks.append(i)
            sig = {"lo_hz": round(start + lo * hz), "hi_hz": round(start + (hi + 1) * hz),
                   "center_hz": round(center), "snr_db": round(peak - self.floor, 1),
                   "peak_hz": round(start + (lo + k + 0.5) * hz),
                   "carriers_hz": [round(start + (lo + i + 0.5) * hz) for i in peaks],
                   "active": round(float(occ.mean()), 2),
                   "on": bool(self.now[lo:hi + 1].mean() > 0.3)}
            kind = self.classify(sig, width, start + (lo + k + 0.5) * hz, peak - med)
            kind = self.settle(sig, kind)
            if kind:
                sig.update(kind)
                out.append(sig)
        self.tracks = [tr for tr in self.tracks if self.t - tr["last"] <= self.FORGET]
        out.sort(key=lambda x: -x["snr_db"])
        return sorted(out[:self.MAX], key=lambda x: x["lo_hz"])

    def settle(self, sig, look):
        """This look (a classify() result, or None) into the signal's track;
        the track's settled {"kind", "tune", "sure"}, or None if it has none."""
        best, over = None, 0.0
        for tr in self.tracks:
            ov = min(tr["hi"], sig["hi_hz"]) - max(tr["lo"], sig["lo_hz"])
            if ov > over or (best is None and abs(tr["center"] - sig["center_hz"]) < 2000):
                best, over = tr, max(ov, over)
        tr = best
        if tr is None:
            tr = {"votes": {}, "tunes": {}, "kind": None, "last": self.t, "seen": self.t}
            self.tracks.append(tr)
        fade = 0.5 ** ((self.t - tr["seen"]) / self.HALF_LIFE)
        tr["votes"] = {k: v * fade for k, v in tr["votes"].items()}
        tr.update(lo=sig["lo_hz"], hi=sig["hi_hz"], center=sig["center_hz"], seen=self.t, last=self.t)
        tr["looks"] = tr.get("looks", 0) + 1
        tr["ons"] = tr.get("ons", 0) + bool(sig["on"])
        if look and look["kind"] == "narrow":
            # keyed (CW) or always on: a steady carrier (an AM station with
            # nobody talking, or on no channel the receiver's own spur)
            if tr["looks"] < 4:
                look = None
            elif tr["ons"] / tr["looks"] >= 0.9:
                look = dict(look, kind="carrier")
            else:
                c = sig["center_hz"]
                look = {"kind": "CW", "tune": {"freq": round(c - 700, -1), "mode": "USB", "bandwidth": 500}}
        if look:
            k = look["kind"]
            tr["votes"][k] = tr["votes"].get(k, 0.0) + 1.0
            t, old = dict(look["tune"]), tr["tunes"].get(k)
            if old and abs(old["freq"] - t["freq"]) < 3000:   # smooth the edges' jitter
                t["freq"] = round(old["freq"] + (t["freq"] - old["freq"]) * 0.3, -1)
            tr["tunes"][k] = t
        total = sum(tr["votes"].values())
        if not total:
            return None
        top = max(tr["votes"], key=tr["votes"].get)
        cur = tr["kind"]
        if cur is None or cur not in tr["votes"] or \
                (top != cur and tr["votes"][top] / total >= self.SWITCH):
            tr["kind"] = cur = top
        return {"kind": cur, "tune": dict(tr["tunes"][cur]),
                "sure": round(tr["votes"][cur] / total, 2)}

    @staticmethod
    def classify(sig, width, peak_hz, carrier_db):
        """{"kind", "tune": {"freq", "mode", "bandwidth"}} for a signal, or None."""
        c = sig["center_hz"]
        for lo, hi, name, dial in DIGITAL_WINDOWS:
            if lo <= c <= hi:
                return {"kind": name, "tune": {"freq": dial, "mode": "USB", "bandwidth": 3000}}
        # The width tells what it is; the bandwidth to play it is the mode's
        # standard, never the width measured: past that is splatter.
        if width >= 80000:
            return {"kind": "WFM", "tune": {"freq": round(c, -3), "mode": "WFM",
                                            "bandwidth": DEFAULT_BW["WFM"]}}
        if width >= 3000 and carrier_db >= 8 and abs(peak_hz - c) <= width / 4:
            return {"kind": "AM", "tune": {"freq": round(peak_hz, -2), "mode": "AM",
                                           "bandwidth": DEFAULT_BW["AM"]}}
        if 7000 <= width < 30000:
            return {"kind": "FM", "tune": {"freq": round(c, -2), "mode": "FM",
                                           "bandwidth": DEFAULT_BW["FM"]}}
        if 1500 <= width < 4500:
            lsb = c < 10e6 and not 5.3e6 <= c <= 5.41e6     # 60 m is USB
            dial = sig["hi_hz"] + 200 if lsb else sig["lo_hz"] - 200
            return {"kind": "LSB" if lsb else "USB",
                    "tune": {"freq": round(dial, -2), "mode": "LSB" if lsb else "USB",
                             "bandwidth": DEFAULT_BW["LSB" if lsb else "USB"]}}
        if width < 1500:   # CW or a steady carrier: its track's history decides (settle)
            return {"kind": "narrow", "tune": {"freq": round(c, -1), "mode": "AM",
                                               "bandwidth": DEFAULT_BW["AM"]}}
        return None


class Receiver:
    """Reader thread -> queue -> DSP thread -> sink."""

    MIN_OFF, MAX_OFF = 20000.0, 100000.0  # keep clear of the DC spike

    def __init__(self, settings, source, sink):
        self.s = settings
        self.src = source
        self.sink = sink
        self.q = queue.Queue(maxsize=8)
        self.stop = threading.Event()
        self.dropped = 0
        self.blocks = 0
        self.chain = None
        self.version = None
        self.error = None
        self.cpu = 0.0
        self.offset = 0.0
        self.spectrum = None
        self.spectrum_at = 0.0
        self.finder = SignalFinder()
        self.viewing = False
        self.squelch_open = True
        self.listeners = []          # (rate, queue) per streaming client
        self.listen_lock = threading.Lock()
        self.resamplers = {}         # rate -> FirDecimator from 48 kHz
        self.wspr = None             # a WsprDecoder, for a WSPR profile
        self.autogain = None         # an AutoGain, once the dongle's gains are known
        self.fx = None               # AudioFx for what's listened to
        self.clock, self.wallclock = time.monotonic, time.time  # tests run on their own
        self.bands = None            # the BandPlanner, on a live rxd
        self.js8dec = None           # a js8.SlotDecoder, for JS8 decoded by rxd
        self.hd = None               # an hd.Hd, on a WFM profile that may play HD Radio
        self.hd_why = None           # why not, when it doesn't
        self.find = None             # the find.Finder, in a live rxd
        self.meter = None            # a find.Meter, only while a search is running
        self.gain_before = None      # (gain_db, gain_auto) to go back to after it
        self.nrsc5 = hd_mod.find_nrsc5  # () -> nrsc5's path or None; tests replace it

    def gain_db_for(self, index):
        g = self.src.gains()
        if not g:
            return 0.0
        return g[max(0, min(int(index), len(g) - 1))] if index is not None else g[len(g) // 2]

    def start(self):
        snap = self.s.snapshot()
        self.build(snap)
        self.src.configure(self.chain.rate, self.s.ppm, self.s.bias_t)
        with self.s.lock:
            if self.s.gain_db is None:
                self.s.gain_db = self.gain_db_for(self.s.gain_index)
        self.src.set_gain(self.s.gain_db)
        gains = self.src.gains()
        self.autogain = AutoGain(gains, self.s.decoder) if gains else None
        self.retune(self.s.snapshot(), force=True)
        # Again after tuning: the R820T can lose a gain set before its first
        # tune (measured 2026-11-06: the band's floor 22 dB high at 3.7 dB
        # until the gain was set once more).
        self.src.set_gain(self.s.gain_db)
        self.version = self.s.snapshot()["version"]
        threading.Thread(target=self.reader, name="reader", daemon=True).start()
        threading.Thread(target=self.dsp, name="dsp", daemon=True).start()

    def hd_capable(self, snap):
        """(nrsc5 command or None, why not): whether this tuning may play HD Radio."""
        if snap["mode"] != "WFM":
            return None, "HD Radio is for FM broadcast (WFM) profiles."
        st = station()
        if not st.hd["enabled"]:
            return None, "HD Radio is off for this station."
        if not snap["hd_enabled"]:
            return None, "HD Radio is off for this profile."
        if self.meter is not None:  # nrsc5 needs a core, and a tuning Find can't measure well
            return None, "HD Radio is off during a search."
        path = self.nrsc5(st.hd["nrsc5"])
        if path is None:
            return None, hd_mod.NOT_INSTALLED
        return (list(path) if isinstance(path, (list, tuple)) else [path]), None

    def build(self, snap):
        cmd, self.hd_why = self.hd_capable(snap)
        self.chain = Chain(snap["mode"], snap["bandwidth"], snap["agc_attack"],
                           snap["agc_decay"], hd=cmd is not None)
        if self.hd is not None:
            self.hd.close()
            self.hd = None
        if cmd is not None:
            self.hd = hd_mod.Hd(cmd, snap["hd_program"], clock=self.clock)
            log("HD Radio: %s, program HD%d" % (cmd[0], snap["hd_program"] + 1))

    def close(self):
        if self.hd is not None:
            self.hd.close()

    def rf(self, snap):
        return snap["dial"] + snap["upconverter"]

    def retune(self, snap, force=False):
        rf = self.rf(snap)
        off = rf - (self.src.center or 0.0)
        if self.chain.hd:  # centred on the station, for nrsc5
            if force or self.src.center is None or abs(off) > 0.5:
                self.src.set_center(rf)
                if self.hd is not None:
                    self.hd.retuned()
            self.offset = rf - self.src.center
            return
        lo = self.MIN_OFF if self.chain.mode != "WFM" else 150000.0
        hi = self.MAX_OFF if self.chain.mode != "WFM" else 400000.0
        if snap.get("view") is not None:
            # Browsing: the captured band slides to the view, as far as it can
            # with the dial still inside it (lo to hi from its centre), so what
            # plays keeps playing.
            o = rf - (snap["view"] + snap["upconverter"])
            o = math.copysign(min(max(abs(o), lo), hi), o if o else 1.0)
            want = rf - o
            if force or self.src.center is None or abs(want - self.src.center) > 500:
                self.src.set_center(want)
            self.viewing = True
        elif force or self.src.center is None or not lo <= abs(off) <= hi or self.viewing:
            self.src.set_center(rf - self.chain.offset)
            self.viewing = False
        self.offset = rf - self.src.center

    def block_len(self):
        return int(self.chain.rate // 10) // 256 * 256  # ~100 ms, 512-byte multiple

    def reader(self):
        while not self.stop.is_set():
            try:
                raw = None
                if self.chain.hd and hasattr(self.src, "read_raw"):
                    raw = self.src.read_raw(self.block_len())
                    x = cu8_to_complex(raw)
                else:
                    x = self.src.read(self.block_len())
                    if self.chain.hd:
                        raw = complex_to_cu8(x)
                x = (x, raw, self.received_at(len(x)))
            except EOFError:
                self.q.put(None)
                return
            except Exception as e:  # dongle unplugged and the like
                if self.stop.is_set():  # shutting down: the source closing isn't a fault
                    self.q.put(None)
                    return
                self.error = str(e)
                log("read failed: %s" % e)
                self.q.put(None)
                return
            if not getattr(self.src, "paced", True):
                self.q.put(x)
                continue
            try:
                self.q.put_nowait(x)
            except queue.Full:
                self.dropped += 1

    # ------------------------------------------------ a search's readings

    def received_at(self, n):
        """When the n samples just read began, as unix time. Only a search asks."""
        if self.meter is None:
            return None
        wall = getattr(self.src, "read_wall", None)
        if wall is not None:    # a source with a time of its own (the synthetic walk)
            return wall()
        mono = getattr(self.src, "read_time", lambda: None)()
        now = time.time()
        if mono is None:
            return now - n / self.chain.rate
        return mono + (now - time.monotonic())

    def wall(self):
        return getattr(self.src, "wall", time.time)()

    def measure(self, on):
        """Start or stop taking a search's readings (find.py hears each one)."""
        if on == (self.meter is not None):
            return
        if on:
            with self.s.lock:
                self.gain_before = (self.s.gain_db, self.s.gain_auto)
            meter = find_mod.Meter(self.src.gains(), self.gain_before[0])
            meter.disturbed(self.wall())
            self.meter = meter
        else:
            self.meter = None
            db, auto = self.gain_before
            if self.autogain is not None:
                self.autogain.key = None   # AutoGain settles afresh
            with self.s.lock:
                if not auto and not self.s.gain_auto:
                    self.s.gain_db = db
        if hasattr(self.src, "set_brief"):
            self.src.set_brief(on)
        self.s.touch()      # HD Radio makes way, or may come back

    def searching(self):
        return self.meter is not None

    def take_reading(self, x, at, snap):
        """One block's reading, for the search, and the gain it asks for."""
        meter, sp, rate = self.meter, self.spectrum, self.chain.rate
        if meter is None or at is None or sp is None:
            return
        if self.autogain is not None:
            self.autogain.key, self.autogain.state = None, "a search sets the gain"
        c, n, pw = AutoGain.measure(x)
        clip, rms = c / (2.0 * max(n, 1)), db10(pw / max(n, 1))
        width = min(snap["bandwidth"], rate) if self.chain.mode != "WFM" else \
            min(snap["bandwidth"] + 30000.0, 200000.0)   # what its first filter passes
        r = meter.block(at, n / rate, self.chain.level_db,
                        find_mod.channel_noise(sp["bins"], rate, width), rms, clip)
        if r is not None and self.find is not None:
            self.find.reading(r, snap)
        new = meter.step(rms, clip, at)
        if new is not None:
            self.src.set_gain(new)
            meter.gain = meter.rule.nearest(new)
            meter.disturbed(self.wall())
            self.s.set_find_gain(new)

    def dsp(self):
        while not self.stop.is_set():
            x = self.q.get()
            if x is None:
                self.stop.set()
                return
            x, raw, at = x if isinstance(x, tuple) else (x, None, None)
            snap = self.s.snapshot()
            if snap["version"] != self.version:
                rebuild = (snap["mode"] != self.chain.mode or
                           snap["bandwidth"] != self.chain.bandwidth or
                           (self.hd_capable(snap)[0] is not None) != self.chain.hd)
                if not rebuild and self.hd is not None:
                    self.hd.set_program(snap["hd_program"])
                if rebuild:
                    self.build(snap)
                    self.src.set_rate(self.chain.rate)
                    while not self.q.empty():  # blocks read at the old rate
                        try:
                            if self.q.get_nowait() is None:  # the reader has stopped
                                self.stop.set()
                                return
                        except queue.Empty:
                            break
                if snap["gain_db"] is None:  # a reloaded profile: index -> dB
                    with self.s.lock:
                        self.s.gain_db = self.gain_db_for(self.s.gain_index)
                    snap = self.s.snapshot()
                self.retune(snap, force=rebuild)
                self.src.set_gain(snap["gain_db"])  # after a retune, as in start()
                if self.meter is not None:
                    self.meter.gain = self.meter.rule.nearest(snap["gain_db"])
                    self.meter.disturbed(self.wall())
                self.version = snap["version"]
                if rebuild:
                    continue  # the block in hand was at the old rate
            t0 = time.thread_time()
            audio = self.chain(x, self.offset)
            if self.hd is not None:
                # Analog, HD or a crossfade: for the speaker and the stream alike.
                audio = self.hd.process(audio, raw, self.clock())
            self.auto_gain(x, snap)
            if self.wspr is not None:  # before squelch and volume
                self.wspr.push(audio, snap["dial"])
            if self.js8dec is not None:  # likewise
                self.js8dec.push(audio, snap["dial"])
            # Listening clean-up, for the speaker and the stream alike; the
            # decoders above have had the audio as it was.
            heard = self.listening(audio, snap)
            audio = self.gate(heard, snap["squelch"])
            pcm = np.clip(audio * snap["volume"] * 32767, -32768, 32767).astype("<i2")
            self.sink.write(pcm)
            if self.listeners:
                self.stream(heard)
            dt = time.thread_time() - t0
            self.cpu += (dt / (len(x) / self.chain.rate) - self.cpu) * 0.05
            self.blocks += 1
            now = self.clock()
            if now - self.spectrum_at >= self.SPECTRUM_EVERY:
                self.spectrum_at = now
                self.spectrum = self.make_spectrum(x, snap)
                if self.hd is not None and self.spectrum is not None:
                    self.hd.spectrum(self.spectrum)
            if self.meter is not None:
                self.take_reading(x, at, snap)

    def auto_gain(self, x, snap):
        """Feed AutoGain a block and make the step it asks for."""
        ag = self.autogain
        if ag is None or self.meter is not None:  # a search has a gain rule of its own
            return
        if not snap["gain_auto"]:
            ag.key, ag.state = None, "off"
            return
        t0 = time.thread_time()
        now = self.clock()
        key = (self.chain.mode, round((self.src.center or 0.0) / 1e6))
        if key != ag.key:  # started, retuned by a MHz or more, or turned back on
            ag.key = key
            ag.reset(now)
        ag.decoder = self.s.decoder
        floor, sp = None, self.spectrum
        if sp is not None and sp.get("seq") != ag.spec_seq:
            ag.spec_seq = sp.get("seq")
            # Not a spectrum of a block read before the last step: its floor
            # is the old gain's, and would ask for the same step again.
            if sp.get("block", 0) >= ag.fresh_from:
                floor = ag.floor_of(sp["bins"])
        new = ag.observe(x, snap["gain_db"], now, self.wallclock(), floor)
        if new is not None and self.s.set_auto_gain(new):
            self.src.set_gain(new)
            ag.skip = self.q.qsize() + 2   # blocks already read at the old gain
            ag.fresh_from = self.blocks + 1 + ag.skip
            log("auto gain %.1f dB (%s)" % (new, ag.reason))
        ag.cpu += ((time.thread_time() - t0) / (len(x) / self.chain.rate) - ag.cpu) * 0.05

    def listening(self, audio, snap):
        """The audio for the speaker and the phone, cleaned up by AudioFx."""
        if self.fx is None or (self.fx.mode, self.fx.bandwidth) != (self.chain.mode,
                                                                   self.chain.bandwidth):
            self.fx = AudioFx(self.chain.mode, self.chain.bandwidth)
        return self.fx(audio, snap["audio"], manual_squelch=snap["squelch"] is not None)

    # A spectrum for every ~100 ms block (0: no timer, since blocks arrive
    # unevenly and a timer skips some): about 10 a second, each the average of
    # every FFT in its block, so a short burst can't fall between spectra and
    # the noise floor is smooth.
    SPECTRUM_EVERY = 0.0
    SPECTRUM_BINS = 512

    def make_spectrum(self, x, snap):
        """The whole captured band, averaged over all the block's FFTs, on the dial's scale."""
        n = 2 * self.SPECTRUM_BINS
        segs = len(x) // n
        if not segs:
            return self.spectrum
        w = np.hanning(n).astype(np.float32)
        p = (np.abs(np.fft.fft(x[: segs * n].reshape(segs, n) * w, axis=1)) ** 2).mean(axis=0)
        p = np.fft.fftshift(p) / (n * float(np.sum(w ** 2)) / n)
        rate = self.chain.rate
        # RF -> dial scale: take off the upconverter.
        to_dial = -snap["upconverter"]
        center = self.src.center + to_dial
        signals = self.finder.feed(p, center - rate / 2, center + rate / 2, len(x) / rate)
        p = p.reshape(self.SPECTRUM_BINS, -1).mean(axis=1)
        db = 10 * np.log10(p + 1e-12)
        dial, bw, mode = snap["dial"], snap["bandwidth"], snap["mode"]
        if mode == "USB":
            band = [dial + 200, dial + 200 + bw]
        elif mode == "LSB":
            band = [dial - 200 - bw, dial - 200]
        else:
            band = [dial - bw / 2, dial + bw / 2]
        return {"bins": [round(float(v), 1) for v in db], "start_hz": center - rate / 2,
                "stop_hz": center + rate / 2, "dial_hz": dial, "passband": band,
                "seq": (self.spectrum or {}).get("seq", 0) + 1, "block": self.blocks,
                "signals": signals}

    def gate(self, audio, level):
        """Squelch: silence below level dBFS; opens at it, closes 3 dB under."""
        if level is None:
            self.squelch_open = True
            return audio
        lv = self.chain.level_db
        # bool(): lv is numpy's, and a numpy bool_ in status breaks json.dumps.
        self.squelch_open = bool(lv >= (level - 3 if self.squelch_open else level))
        return audio if self.squelch_open else np.zeros_like(audio)

    # ------------------------------------------------ audio to the clients

    STREAM_RATES = (12000, 24000, 48000)
    MAX_LISTENERS = 4

    def listen(self, rate):
        """A queue of s16le chunks at rate, or None if too many are listening."""
        q = queue.Queue(maxsize=30)  # about 3 s; a slow client loses chunks, never the DSP
        with self.listen_lock:
            if len(self.listeners) >= self.MAX_LISTENERS:
                return None
            self.listeners.append((rate, q))
        return q

    def unlisten(self, q):
        with self.listen_lock:
            self.listeners = [(r, x) for r, x in self.listeners if x is not q]

    def stream(self, audio):
        # Before the uConsole's own volume, so muting its speaker doesn't
        # silence the phone; the client has its own volume.
        with self.listen_lock:
            listeners = list(self.listeners)
        chunks = {}
        for rate, q in listeners:
            if rate not in chunks:
                d = AUDIO_RATE // rate
                if d > 1:
                    if rate not in self.resamplers:
                        self.resamplers[rate] = FirDecimator(
                            sps.firwin(16 * d + 1, rate * 0.45, fs=AUDIO_RATE), d)
                    a = self.resamplers[rate](audio)
                else:
                    a = audio
                chunks[rate] = np.clip(a * 0.8 * 32767, -32768, 32767).astype("<i2").tobytes()
            try:
                q.put_nowait(chunks[rate])
            except queue.Full:
                pass

    def status(self):
        snap = self.s.snapshot()
        return {"profile": self.s.name, "freq": snap["dial"],
                "mode": snap["mode"], "bandwidth": snap["bandwidth"],
                "gain_db": snap["gain_db"], "volume": snap["volume"],
                "squelch": snap["squelch"],
                "squelch_open": self.squelch_open and (self.fx is None or self.fx.sq_open),
                "gain_auto": snap["gain_auto"],
                "gain_loop": self.autogain.status() if self.autogain is not None else
                {"state": "unavailable", "reason": "this source has no gain control"},
                "audio": self.fx.status(snap["audio"]) if self.fx is not None else
                # Before the first block: the same shape, nothing active yet.
                dict(snap["audio"], active=[], nr_setting=snap["audio"]["nr"],
                     nr=snap["audio"]["nr"] if snap["audio"]["nr"] is not None
                     else snap["mode"] != "WFM"),
                "offset_mode": snap["offset_mode"], "upconverter_hz": snap["upconverter"],
                "upconvert_below_hz": snap["upconvert_below"],
                "upconverter": upconverter_status(snap["upconverter"] > 0),
                "sdr": sdr_status(self.src, snap["dial"]),
                "speaker": speaker_status(self.sink),
                "level_dbfs": round(self.chain.level_db, 1) if self.chain else None,
                "tuner_hz": self.src.center, "offset_hz": self.offset,
                "view_hz": snap["view"],
                "sample_rate": self.chain.rate if self.chain else None,
                "dsp_cpu": round(self.cpu, 3), "blocks": self.blocks,
                "dropped": self.dropped, "error": self.error,
                "running": not self.stop.is_set(), "gains": self.src.gains(),
                "decoder": self.s.decoder, "station": station_status(),
                "wspr": self.wspr.status() if self.wspr is not None else None,
                "js8_decoder": self.js8dec.status() if self.js8dec is not None else None,
                "clock": clock_status(),
                "band_plan": self.bands.status() if self.bands is not None else None,
                "listeners": len(self.listeners),
                "hd": self.hd_status(snap),
                "api_version": API_VERSION, "version": VERSION}

    def hd_status(self, snap):
        if self.hd is not None:
            doc = self.hd.status(self.clock())
            if doc["program"] != snap["hd_program"]:
                # Picked, and the DSP thread hasn't restarted nrsc5 yet.
                n = snap["hd_program"]
                doc.update(state="acquiring", synced=False, title=None, artist=None, album=None,
                           reason=("Analog: switching to HD1." if n == 0 else
                                   "HD%d is digital-only: switching to it." % (n + 1)))
        else:
            why = self.hd_why or self.hd_capable(snap)[1] or "HD Radio is starting."
            doc = hd_mod.off_status(why, snap["hd_program"])
        doc["enabled"] = snap["hd_enabled"]   # the profile's settings, which radio saves
        doc["program"] = snap["hd_program"]
        doc["station_enabled"] = station().hd["enabled"]
        return doc


# ---------------------------------------------------------------------- HTTP

# ------------------------------------------------------- profiles via radio

# radio from the same install as this rxd (beside it), else the one on PATH.
RADIO = os.environ.get("RXD_RADIO") or \
    (os.path.join(HERE, "radio.py") if os.path.isfile(os.path.join(HERE, "radio.py")) else
     shutil.which("radio") or "/usr/local/bin/radio")
_profiles = {"at": 0.0, "doc": None}


def list_profiles():
    """radio's profiles and the active one ({"active", "profiles"}), cached briefly."""
    if _profiles["doc"] is not None and time.monotonic() - _profiles["at"] < 5:
        return _profiles["doc"]
    out = subprocess.run([RADIO, "--json"], capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        raise OSError((out.stderr or out.stdout).strip() or "radio --json failed")
    _profiles.update(at=time.monotonic(), doc=json.loads(out.stdout))
    return _profiles["doc"]


def spawn_switch(name):
    """Run `radio NAME` outside this unit: it stops this very rxd to start the next.

    systemd-run --scope puts radio in a scope of its own, so it doesn't die
    with rxd@OLD when it stops it.
    """
    env = dict(os.environ)
    argv = [RADIO, name]
    if shutil.which("systemd-run"):
        argv = ["systemd-run", "--user", "--scope", "--collect", "--quiet",
                "--unit=radio-switch-%d" % int(time.time() * 1000)] + argv
    subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    _profiles["doc"] = None


# ------------------------------------------------------------------ clock

_clock = {"at": 0.0, "doc": None}


def parse_tracking(text):
    """chronyc -n tracking -> {"synced", "source", "offset_s"}.

    JS8's 15 s slots tolerate about 2 s of error and fail silently past it,
    so "synced" means chrony is locked (leap status Normal) and within 1 s.
    """
    def field(name):
        m = re.search(r"^%s\s*:\s*(.*)$" % re.escape(name), text, re.M)
        return m.group(1).strip() if m else None
    ref, leap, sys_t = field("Reference ID"), field("Leap status"), field("System time")
    offset = None
    if sys_t:
        m = re.match(r"([0-9.]+) seconds (fast|slow)", sys_t)
        if m:
            offset = float(m.group(1)) * (1 if m.group(2) == "fast" else -1)
    name = re.search(r"\((.*)\)", ref or "")
    name = name.group(1) if name else None
    if name in ("PPS", "NMEA", "GPS", "GPS1", "SHM0", "SOCK"):
        source = "GPS"
    elif name and name not in ("", "0.0.0.0"):
        source = "network"
    else:
        source = None
    synced = leap == "Normal" and offset is not None and abs(offset) < 1.0
    return {"synced": synced, "source": source if synced or source else None,
            "offset_s": offset}


def clock_status():
    """The system clock as JS8 sees it; synced None when chrony can't say."""
    if _clock["doc"] is not None and time.monotonic() - _clock["at"] < 10:
        return _clock["doc"]
    try:
        out = subprocess.run(["chronyc", "-n", "tracking"], capture_output=True,
                             text=True, timeout=5)
        doc = parse_tracking(out.stdout) if out.returncode == 0 else \
            {"synced": False, "source": None, "offset_s": None}
    except (OSError, subprocess.SubprocessError):
        doc = {"synced": None, "source": None, "offset_s": None}
    _clock.update(at=time.monotonic(), doc=doc)
    return doc


# ------------------------------------------------------------- JS8 messages

# A callsign: a 1-3 character prefix, a digit, a 1-4 letter suffix, and an
# optional /P-style part. Not "INFO", "HELLO" or a group like "@HB".
CALLSIGN = re.compile(r"^(?:[A-Z0-9]{1,4}/)?[A-Z0-9]{1,3}[0-9][A-Z]{1,4}(?:/[A-Z0-9]{1,4})?$")


JS8_DIR = os.path.expanduser(os.environ.get("RXD_JS8_DIR", "~/.local/share/rxd/js8"))
JS8_LOG = os.path.join(JS8_DIR, "DIRECTED.TXT")


class Js8Feed:
    """New lines of the JS8 decoder's DIRECTED.TXT (JS8's usual message log
    format), parsed and numbered, read as they're asked for. It outlives the
    profile, so /api/js8 keeps its history on a WSPR profile and after a
    restart."""

    KEEP = 500

    def __init__(self, path=None):
        self.path = path or JS8_LOG
        self.lock = threading.Lock()
        self.lines = collections.deque(maxlen=self.KEEP)
        self.seq = 0
        self.pos = None
        self.inode = None
        self.partial = b""

    @staticmethod
    def parse(raw):
        f = raw.rstrip("\n").split("\t")
        if len(f) < 5:
            return None
        text = f[4].replace("\u2662", "").strip()  # JS8's end-of-message diamond
        frm, _, body = text.partition(":")
        words = body.split()
        to = words[0] if words and CALLSIGN.match(words[0]) else None
        try:
            freq = float(f[1]) * 1e6 if float(f[1]) < 1000 else float(f[1])
            off, snr = int(f[2]), int(f[3])
        except ValueError:
            return None
        return {"time": f[0], "freq": freq, "offset": off, "snr": snr,
                "from": frm.strip() or None, "to": to, "text": text}

    def refresh(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return
        if self.inode != st.st_ino or (self.pos or 0) > st.st_size:
            # First read, or logrotate moved it: start over, from the last 64 KB.
            self.inode, self.partial = st.st_ino, b""
            self.pos = max(st.st_size - 65536, 0)
            skip_first = self.pos > 0
        else:
            skip_first = False
        if st.st_size == self.pos:
            return
        with open(self.path, "rb") as fh:
            fh.seek(self.pos)
            data = self.partial + fh.read()
            self.pos = fh.tell()
        rows = data.split(b"\n")
        self.partial = rows.pop()
        if skip_first and rows:
            rows.pop(0)
        for r in rows:
            line = self.parse(r.decode("utf-8", "replace"))
            if line:
                self.seq += 1
                line["seq"] = self.seq
                self.lines.append(line)

    def since(self, after):
        with self.lock:
            self.refresh()
            if after <= 0:
                out = list(self.lines)[-200:]
            else:
                out = [x for x in self.lines if x["seq"] > after]
            return {"seq": self.seq, "lines": out}


# ------------------------------------------------------------ JS8 decoder

# A JS8 profile ("decoder": "js8") decodes JS8 with js8.py. It records slots
# of this audio, before squelch and volume, and writes ALL.TXT (frames) and
# DIRECTED.TXT (messages) under JS8_DIR, which Js8Feed tails for /api/js8.
# "js8_submodes" picks the speeds to decode (default normal, fast and slow,
# about a third of one CM4 core; turbo adds about a fifth).
JS8_SUBMODES = ("normal", "fast", "turbo", "slow")
JS8_DEFAULT_SUBMODES = ["normal", "fast", "slow"]
JS8_PY = (os.environ.get("RXD_JS8_PY", ""),
          os.path.join(HERE, "js8.py"),
          "/usr/local/lib/rxd/js8.py")


def load_js8():
    import importlib.util
    for path in JS8_PY:
        if path and os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("js8", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


def make_js8(settings, p):
    """The SlotDecoder for a JS8 profile decoded by rxd, or None."""
    js8 = load_js8()
    if js8 is None:
        log("no js8.py at %s: JS8 won't decode" % ", ".join(x for x in JS8_PY if x))
        return None
    subs = p.get("js8_submodes") or JS8_DEFAULT_SUBMODES
    bad = [x for x in subs if x not in JS8_SUBMODES]
    if bad:
        raise ValueError("js8_submodes: unknown %s (have %s)" % (", ".join(bad),
                                                                ", ".join(JS8_SUBMODES)))
    return js8.SlotDecoder(settings.snapshot()["dial"], subs, rate_in=AUDIO_RATE)


# --------------------------------------------------------------------- WSPR

# rxd decodes WSPR itself rather than through WSJT-X: it records each
# two-minute slot from its own audio, before the volume and squelch, and runs
# wsprd (WSJT-X's command-line decoder, from the wsjtx package) on it. Spots
# go to the feed at /api/wspr and, when reporting is on, to WSPRnet.
WSPRD = os.environ.get("RXD_WSPRD") or shutil.which("wsprd") or "/usr/bin/wsprd"
WSPR_DIR = os.path.expanduser(os.environ.get("RXD_WSPR_DIR", "~/.local/share/rxd/wspr"))
# WSJT-X's own upload endpoint (Network/wsprnet.cpp): one form POST per spot.
WSPRNET_URL = os.environ.get("RXD_WSPRNET", "http://wsprnet.org/post/")
RXD_VERSION = "rxd-" + VERSION
GRID = re.compile(r"^[A-Ra-r]{2}[0-9]{2}(?:[A-Xa-x]{2})?$")


def grid_latlon(grid):
    """A Maidenhead locator's centre as (lat, lon), or None."""
    if not grid or not GRID.match(grid):
        return None
    g = grid.upper()
    lon = (ord(g[0]) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1]) - 65) * 10 - 90 + int(g[3])
    if len(g) >= 6:
        lon += (ord(g[4]) - 65) * (2 / 24) + 1 / 24
        lat += (ord(g[5]) - 65) * (1 / 24) + 1 / 48
    else:
        lon, lat = lon + 1, lat + 0.5
    return lat, lon


def grid_km(a, b):
    pa, pb = grid_latlon(a), grid_latlon(b)
    if not pa or not pb:
        return None
    la1, lo1, la2, lo2 = map(np.radians, (pa[0], pa[1], pb[0], pb[1]))
    h = np.sin((la2 - la1) / 2) ** 2 + np.cos(la1) * np.cos(la2) * np.sin((lo2 - lo1) / 2) ** 2
    return int(round(float(2 * 6371 * np.arcsin(np.sqrt(h)))))


def upconverter_name():
    return station().upconverter_name or "upconverter"


def switch_position():
    """The upconverter switch's confirmed position: "upconvert", "bypass" or
    "unknown" when the station's upconverter has a switch only a person can
    flip; None when it has none (station.json), so there's nothing to confirm."""
    if not station().manual_switch:
        return None
    return station_conf.read_switch()["position"]


def upconverter_status(up):
    """The status's "upconverter", up being whether the profile now goes
    through it: null with none; else {"name", "switch", "needs" (the side the
    tuning needs), "position", "confirmed_at", "why" (why it's unknown), "ok"
    (it's confirmed on the side needed, or there's no switch)}."""
    st = station()
    if not st.upconverter:
        return None
    needs = station_conf.side(up)
    doc = {"name": st.upconverter_name, "switch": st.manual_switch, "needs": needs,
           "position": None, "confirmed_at": None, "why": None, "ok": True}
    if st.manual_switch:
        sw = station_conf.read_switch()
        doc.update(position=sw["position"], why=sw["why"], ok=sw["position"] == needs,
                   confirmed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sw["confirmed_at"]))
                   if sw["confirmed_at"] is not None else None)
    return doc


FALLBACK_MIN_HZ = 24e6   # an R820T or R828D tunes no lower without an upconverter


def speaker_status(sink):
    """The status's "speaker": {"host": this machine's name}, or null when rxd
    plays on none. A client on the same machine then knows it is the speaker
    its person hears, even where the address can't say (an SSH tunnel)."""
    return {"host": socket.gethostname()} if isinstance(sink, PulseSink) else None


def sdr_status(src, dial):
    """The status's "sdr": which dongle rxd is on, {"serial", "wanted",
    "fallback", "reason"}, or null when it isn't on one."""
    if not isinstance(src, RtlSource):
        return None
    why = None
    if src.fallback:
        why = "Fallback radio (SN %s), no upconverter: SN %s isn't plugged in." % (
            src.serial, src.wanted)
        if dial < FALLBACK_MIN_HZ:
            why = "Can't hear %g MHz: on the fallback radio, which tunes %g MHz and up. " \
                  "SN %s isn't plugged in." % (dial / 1e6, FALLBACK_MIN_HZ / 1e6, src.wanted)
    return {"serial": src.serial or None, "wanted": src.wanted or None,
            "fallback": src.fallback, "reason": why}


def station_missing():
    return "set call and grid in %s" % station_conf.path()


def station_id():
    """(call, grid): this station. The call is station.json's ($RXD_CALL wins);
    the grid is the GPS's when it has an accepted fix, else the last one saved,
    else station.json's ($RXD_GRID wins). See location()."""
    return station().identity()[0], location().grid()[0]


def station_status():
    """{"call", "grid", "grid_source", "grid_reason", "default_grid",
    "saved_grid", "gps", "file", "upconverter", "problems"}, and "missing"
    saying what to set when the call or grid is."""
    call = station().identity()[0]
    loc = location().status()
    grid = loc["grid"]
    doc = dict({"call": call}, **station().describe())
    if loc.pop("saved_problem"):
        doc["problems"].append(location().saved.problem)
    doc.update(loc)
    if not call or not grid:
        doc["missing"] = "no %s: %s" % (" or ".join(
            x for x, v in (("callsign", call), ("grid", grid)) if not v), station_missing())
    return doc


# wspr_spots.txt, which wsprd rewrites each run: date time sync snr dt freq
# message drift cycles jitter. WSJT-X parses it with this same expression.
SPOT_LINE = re.compile(r"^(\d{6})\s+(\d{4})\s+(-?\d+)\s+([+-]?\d+)\s+([+-]?\d+\.\d+)\s+"
                       r"(\d+\.\d+)\s+(\S.*\S)\s+([+-]?\d+)\s+([+-]?\d+)\s+([+-]?\d+)\s*$")
# ALL_WSPR.TXT, wsprd's running log: date time snr dt freq message drift ...
ALL_LINE = re.compile(r"^(\d{6})\s+(\d{4})\s+([+-]?\d+)\s+([+-]?\d+\.\d+)\s+(\d+\.\d+)\s+"
                      r"(\S.*?\S)\s+([+-]?\d+)\s+[+-]?\d+\.\d+\s")


def parse_wspr_message(msg):
    """'K1ABC FN42 37', 'PJ4/K1ABC 37' or '<PJ4/K1ABC> FK52UD 37' -> (call, grid, dbm)."""
    w = msg.split()
    try:
        dbm = int(w[-1])
    except (ValueError, IndexError):
        return None
    if len(w) == 3 and GRID.match(w[1]):
        call, grid = w[0].strip("<>"), w[1]
    elif len(w) == 2:
        call, grid = w[0].strip("<>"), None
    else:
        return None
    if not call or call == "...":
        return None
    return call, grid, dbm


def spot_from(date, hhmm, snr, dt, mhz, msg, drift, mygrid=None):
    parsed = parse_wspr_message(msg)
    if not parsed:
        return None
    call, grid, dbm = parsed
    if grid:  # DM33vq, as WSPRnet and everyone else writes it
        grid = grid[:4].upper() + grid[4:].lower()
    iso = "20%s-%s-%sT%s:%s:00Z" % (date[:2], date[2:4], date[4:6], hhmm[:2], hhmm[2:])
    return {"time": iso, "snr": int(snr), "dt": float(dt), "freq": round(float(mhz) * 1e6),
            "drift": int(drift), "call": call, "grid": grid, "dbm": dbm,
            "km": grid_km(mygrid, grid) if grid else None, "text": msg.strip(),
            "date": date, "hhmm": hhmm, "mhz": mhz}


# A WSPR spot that can't be real: wsprd's deep search sometimes "decodes"
# noise into a message that passes its checks, at about the noise floor. These
# rules only reject what no transmitter could send, so a real spot is never
# lost: the call isn't one any country issues, or the power isn't one WSPR
# encodes. A false decode set aside is kept apart (status "set_aside"), never
# listed, mapped, counted by the band plan or reported to WSPRnet.
WSPR_DBM = frozenset(d for d in range(61) if d % 10 in (0, 3, 7))


def wspr_doubt(sp, book=None):
    """Why spot sp is a false decode, in words, or None when it could be real.
    book (a CallBook) checks the prefix against cty.dat when it's installed."""
    call = str(sp.get("call") or "").upper()
    parts = [x for x in call.split("/") if x]
    homes = [x for x in parts if CALLSIGN.match(x)]
    if not homes:
        return "%s isn't a callsign" % call
    home = max(homes, key=len)
    if home[0] in "01" and not home.startswith("1A") and not home.startswith("1S"):
        return "no country's callsigns start with %s" % home[0]
    if home[0].isdigit() and not home[1].isalpha():
        return "a callsign that starts with a digit has a letter next (2E0, 9A1), not %s" % home[:2]
    dbm = sp.get("dbm")
    if dbm not in WSPR_DBM:
        return "%s dBm isn't a power WSPR can send (0 to 60, ending in 0, 3 or 7)" % dbm
    if book and not any(x in ("MM", "AM") for x in parts[1:]) and book.db() is not None \
            and book.lookup(call) is None:
        return "no country uses the prefix of %s" % call
    return None


class WsprNet:
    """Uploads spots to WSPRnet the way WSJT-X does: one form POST each, and a
    'wsprstat' heartbeat for a slot with none, so the station shows as on air.

    A spot that can't be sent (no internet) waits and goes with the next slot;
    one the server answers without "spot(s) added" is dropped, not retried.
    """

    KEEP = 2000  # about a day of a busy band, offline

    def __init__(self, call=None, grid=None, url=None, post=None, ident=None):
        # ident() -> (call, grid), read at each report so a new grid (the
        # GPS's, say) is used without a restart.
        self.ident = ident or (lambda: (call, grid))
        self.url = url or WSPRNET_URL
        self.post = post or self._post
        self.pending = collections.deque(maxlen=self.KEEP)
        self.sent = 0
        self.error = None
        self.online = None   # None until the first upload says either way

    def _post(self, fields):
        import urllib.request
        body = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(self.url, data=body, headers={
            "Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read(4096).decode("utf-8", "replace")

    @property
    def call(self):
        return self.ident()[0]

    @property
    def grid(self):
        return self.ident()[1]

    def queue_slot(self, spots, dial_hz):
        call, grid = self.ident()
        if not call or not grid:
            return 0
        rqrg = "%.6f" % (dial_hz / 1e6)
        common = {"version": RXD_VERSION, "rcall": call, "rgrid": grid,
                  "rqrg": rqrg, "mode": "2"}
        n = 0
        for s in spots:
            # WSJT-X's guard against reporting a spot off the band it's on.
            if abs(float(s["mhz"]) - dial_hz / 1e6) >= 0.01:
                continue
            f = {"function": "wspr", "date": s["date"], "time": s["hhmm"],
                 "sig": str(s["snr"]), "dt": "%.1f" % s["dt"], "drift": str(s["drift"]),
                 "tqrg": s["mhz"], "tcall": s["call"], "tgrid": s["grid"] or "",
                 "dbm": str(s["dbm"])}
            f.update(common)
            self.pending.append(f)
            n += 1
        return n

    def flush(self, dial_hz, had_spots):
        """Send what's waiting (and a heartbeat for an empty slot)."""
        call, grid = self.ident()
        if not had_spots and call and grid:
            beat = {"function": "wsprstat", "rcall": call, "rgrid": grid,
                    "rqrg": "%.6f" % (dial_hz / 1e6), "tpct": "0",
                    "tqrg": "%.6f" % (dial_hz / 1e6), "dbm": "0",
                    "version": RXD_VERSION, "mode": "2"}
            try:
                self.post(beat)
                self.online, self.error = True, None
            except OSError as e:
                self.online, self.error = False, "can't reach WSPRnet: %s" % e
        while self.pending:
            f = self.pending[0]
            try:
                code, text = self.post(f)
            except OSError as e:
                self.online, self.error = False, "can't reach WSPRnet: %s" % e
                return
            self.online = True
            self.pending.popleft()
            if code == 200 and "spot(s) added" in text:
                self.sent += 1
                self.error = None
            else:
                self.error = "WSPRnet refused a spot: %s" % (text.strip()[:120] or code)
            time.sleep(0.2)  # WSJT-X's pace

    def status(self):
        call, grid = self.ident()
        return {"enabled": True, "call": call, "grid": grid, "sent": self.sent,
                "pending": len(self.pending), "online": self.online, "error": self.error}


class WsprDecoder:
    """Two-minute slots of the receiver's audio -> wsprd -> spots.

    A slot starts on an even UTC minute and a transmission 1 s into it; wsprd
    reads 114 s at 12 kHz. A slot is joined at most 2 s late (padded with
    silence) and dropped if the dial moves during it.
    """

    RATE = 12000
    SLOT = 120
    SAMPLES = 114 * 12000
    LATE = 2.0
    KEEP = 1000

    def __init__(self, settings, datadir=None, wsprd=None, reporter=None, clock=time.time,
                 book=None):
        self.s = settings
        self.book = book if book is not None else CallBook()   # False: no prefix check
        self.set_aside = collections.deque(maxlen=20)          # false decodes, newest last
        self.set_aside_n = 0
        self.dir = datadir or WSPR_DIR
        os.makedirs(self.dir, exist_ok=True)
        self.wsprd = wsprd or WSPRD
        self.reporter = reporter
        self.clock = clock
        self.resample = FirDecimator(sps.firwin(129, 5000, fs=AUDIO_RATE).astype(np.float32),
                                     AUDIO_RATE // self.RATE)
        self.chunks, self.n, self.slot, self.dial = [], 0, None, None
        self.jobs = queue.Queue(maxsize=2)
        self.lock = threading.Lock()
        self.lines = collections.deque(maxlen=self.KEEP)
        self.seq = 0
        self.decoding = None   # the slot being decoded
        self.last = None       # {"slot", "spots"} for the last decoded slot
        self.error = None
        self.load_history()
        threading.Thread(target=self.worker, name="wspr", daemon=True).start()

    # The station, read live: the GPS may move the grid while rxd runs.
    @property
    def call(self):
        return station_id()[0]

    @property
    def grid(self):
        return station_id()[1]

    def iso(self, t):
        return time.strftime("%Y-%m-%dT%H:%M:00Z", time.gmtime(t))

    # -------------------------------------------------------- recording

    def push(self, audio, dial, now=None):
        """A block of 48 kHz audio that ended at now (Unix time)."""
        a = self.resample(audio)
        now = self.clock() if now is None else now
        t0 = now - len(a) / self.RATE
        if self.slot is not None and (dial != self.dial or t0 > self.slot + self.SLOT):
            self.slot = None  # retuned, or a gap (the dongle stalled)
        if self.slot is None:
            slot = (t0 // self.SLOT) * self.SLOT
            late = t0 - slot
            if late > self.LATE:
                return
            self.slot, self.dial = slot, dial
            pad = int(round(late * self.RATE))
            self.chunks, self.n = [np.zeros(pad, np.float32)], pad
        self.chunks.append(a)
        self.n += len(a)
        if self.n >= self.SAMPLES:
            x = np.concatenate(self.chunks)[: self.SAMPLES]
            try:
                self.jobs.put_nowait((self.slot, self.dial, x))
            except queue.Full:
                self.error = "decoding is falling behind; a slot was skipped"
                log(self.error)
            self.slot, self.chunks, self.n = None, [], 0

    # --------------------------------------------------------- decoding

    def worker(self):
        while True:
            slot, dial, x = self.jobs.get()
            self.decoding = slot
            try:
                spots = self.decode(slot, dial, x)
                self.error = None
            except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                self.error = "wsprd failed: %s" % e
                log(self.error)
                spots = None
            finally:
                self.decoding = None
            if spots is None:
                continue
            with self.lock:
                for sp in spots:
                    self.seq += 1
                    self.lines.append(dict(sp, seq=self.seq))
                self.last = {"slot": self.iso(slot), "spots": len(spots)}
            if self.reporter and self.s.snapshot().get("wspr_report"):
                self.reporter.queue_slot(spots, dial)
                self.reporter.flush(dial, bool(spots))

    def decode(self, slot, dial, x):
        import wave
        name = time.strftime("%y%m%d_%H%M", time.gmtime(slot))
        wav = os.path.join(self.dir, name + ".wav")
        # The audio is AGC'd to about 0.5 peak; wsprd wants 16-bit PCM.
        pcm = np.clip(x * 16000, -32768, 32767).astype("<i2")
        with wave.open(wav, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(self.RATE)
            w.writeframes(pcm.tobytes())
        spots_file = os.path.join(self.dir, "wspr_spots.txt")
        try:
            os.remove(spots_file)
        except OSError:
            pass
        argv = [self.wsprd, "-a", self.dir, "-f", "%.6f" % (dial / 1e6), wav]
        if shutil.which("nice"):
            argv = ["nice", "-n", "10"] + argv
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=110,
                                 cwd=self.dir)
        finally:
            try:
                os.remove(wav)
            except OSError:
                pass
        if "<DecodeFinished>" not in out.stdout:
            raise RuntimeError((out.stderr or out.stdout).strip()[-200:] or
                               "exit %d" % out.returncode)
        spots = []
        try:
            with open(spots_file, encoding="utf-8", errors="replace") as fh:
                for row in fh:
                    m = SPOT_LINE.match(row.rstrip("\n"))
                    if m:
                        sp = spot_from(m[1], m[2], m[4], m[5], m[6], m[7], m[8], self.grid)
                        if sp and self.sane(sp):
                            spots.append(sp)
        except FileNotFoundError:
            pass  # no spots this slot
        return spots

    def load_history(self):
        """The tail of ALL_WSPR.TXT, so a restart doesn't empty the feed."""
        path = os.path.join(self.dir, "ALL_WSPR.TXT")
        try:
            with open(path, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(size - 131072, 0))
                rows = fh.read().decode("utf-8", "replace").split("\n")
        except OSError:
            return
        if size > 131072:
            rows = rows[1:]
        for row in rows:
            m = ALL_LINE.match(row)
            if m:
                sp = spot_from(m[1], m[2], m[3], m[4], m[5], m[6], m[7], self.grid)
                if sp and self.sane(sp, quiet=True):
                    self.seq += 1
                    self.lines.append(dict(sp, seq=self.seq))

    def sane(self, sp, quiet=False):
        """True for a spot that could be real; a false decode is set aside."""
        why = wspr_doubt(sp, self.book)
        if why is None:
            return True
        with self.lock:
            self.set_aside_n += 1
            self.set_aside.append({"time": sp["time"], "call": sp["call"], "grid": sp.get("grid"),
                                   "snr": sp["snr"], "dbm": sp.get("dbm"), "freq": sp["freq"],
                                   "why": why})
        if not quiet:
            log("WSPR: set aside %r as a false decode: %s" % (sp.get("text"), why))
        return False

    # ----------------------------------------------------------- status

    def since(self, after):
        with self.lock:
            out = list(self.lines)[-200:] if after <= 0 else \
                [x for x in self.lines if x["seq"] > after]
            return {"seq": self.seq, "lines": out}

    def status(self):
        now = self.clock()
        if self.decoding is not None:
            state, slot = "decoding", self.decoding
        elif self.slot is not None:
            state, slot = "recording", self.slot
        else:
            state, slot = "waiting", (now // self.SLOT + 1) * self.SLOT
        snap = self.s.snapshot()
        call, grid = self.reporter.ident() if self.reporter is not None else station_id()
        if self.reporter is None or not call or not grid:
            report = {"enabled": False, "call": call, "grid": grid,
                      "reason": "no callsign and grid to report as: " + station_missing()}
        else:
            report = self.reporter.status()
            report["enabled"] = bool(snap.get("wspr_report"))
        with self.lock:
            aside = {"count": self.set_aside_n, "recent": list(self.set_aside)[-5:]}
        return {"state": state, "slot": self.iso(slot),
                "decoding": self.iso(self.decoding) if self.decoding is not None else None,
                "last": self.last, "error": self.error, "report": report, "set_aside": aside}


# ---------------------------------------------------------------- band plan

# With the band plan on Auto, rxd picks the JS8 or WSPR band itself: from the
# day's band conditions (Albireo's, from albireo.cygnusstrategy.com, or NOAA
# SWPC's indices when Albireo can't be had), the sun at the station, and what rxd has heard
# on each band at this hour. With no conditions (no internet) it scans the
# bands it has not yet heard at this hour, a couple of WSPR slots or a few
# minutes of JS8 each, and learns. Band changes go through `radio NAME`, which
# restarts rxd, so the planner keeps everything on disk and picks up where it
# was in the next rxd:
#   ~/.config/rxd/bands.json            its settings, as the UI sets them
#   ~/.local/share/rxd/bands.json       what was heard, per profile and UTC hour
#   ~/.local/share/rxd/bandplan.json    where it is: scanning or holding, and why
#   ~/.local/share/rxd/conditions.json  the last band conditions fetched
BANDS_CONF = os.path.expanduser(os.environ.get("RXD_BANDS_CONF", "~/.config/rxd/bands.json"))
BANDS_DIR = os.path.expanduser(os.environ.get("RXD_BANDS_DIR", "~/.local/share/rxd"))
# Albireo: NOAA SWPC data and ITU-R models, free. Its HF band words don't
# depend on where the station is, so rxd sends no grid.
ALBIREO_URL = os.environ.get("RXD_ALBIREO", "https://albireo.cygnusstrategy.com/v1/now")
SWPC_FLUX_URL = os.environ.get("RXD_SWPC_FLUX",
                               "https://services.swpc.noaa.gov/json/f107_cm_flux.json")
SWPC_KP_URL = os.environ.get("RXD_SWPC_KP",
                             "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json")
HF_BANDS = ("160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m")
BAND_ORDER = ("2190m", "630m") + HF_BANDS + ("6m", "2m")
PLAN_MODES = ("wspr", "js8")
# Albireo's calculated conditions come in four groups of HF bands (the
# groups hamqsl.com used, which rxd read before 0.6.1).
BAND_GROUP = {"160m": "80m-40m", "80m": "80m-40m", "60m": "80m-40m", "40m": "80m-40m",
                "30m": "30m-20m", "20m": "30m-20m", "17m": "17m-15m", "15m": "17m-15m",
                "12m": "12m-10m", "10m": "12m-10m"}
COND_VALUE = {"good": 1.0, "fair": 0.6, "poor": 0.2}
# What a mid-latitude station usually hears, by the sun: low bands at night,
# high bands by day, the middle ones around the gray line. 0 to 1.
BAND_PRIOR = {
    "day": {"2190m": .05, "630m": .1, "160m": .05, "80m": .25, "60m": .45, "40m": .6,
            "30m": .8, "20m": 1.0, "17m": .9, "15m": .8, "12m": .6, "10m": .5,
            "6m": .15, "2m": .05},
    "gray": {"2190m": .3, "630m": .4, "160m": .5, "80m": .75, "60m": .75, "40m": .9,
             "30m": .85, "20m": .85, "17m": .6, "15m": .45, "12m": .3, "10m": .25,
             "6m": .1, "2m": .05},
    "night": {"2190m": .5, "630m": .7, "160m": .7, "80m": .9, "60m": .8, "40m": 1.0,
              "30m": .8, "20m": .45, "17m": .25, "15m": .15, "12m": .1, "10m": .08,
              "6m": .05, "2m": .05},
}
PART_WORDS = {"day": "day", "night": "night", "gray": "gray line"}
# What counts as a lot heard: WSPR spots per two-minute slot, JS8 decodes a minute.
HEARD_SCALE = {"wspr": 10.0, "js8": 2.0}
# How much listening makes one good look at a band: two WSPR slots, six minutes of JS8.
HEARD_PER = {"wspr": 2.0, "js8": 6.0}
PLAN_DEFAULTS = {"plan": "auto", "mode": "wspr", "bands": None, "dwell_min": 6,
                 "every_min": 30, "cross_side": False}
CREDITS = {"albireo": "Band conditions from Albireo, albireo.cygnusstrategy.com (NOAA SWPC data, ITU-R models)",
           "swpc": "Solar indices from NOAA SWPC; band conditions estimated by rxd"}


def band_label(band):
    """"20m" -> "20 m"."""
    return band[:-1] + " m" if band and band.endswith("m") and not band.endswith("cm") else \
        (band or "?")


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, doc):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    os.replace(tmp, path)


def http_get(url, timeout=10.0, limit=262144):
    import urllib.request  # here, not at the top: only the band plan fetches
    req = urllib.request.Request(url, headers={"User-Agent": RXD_VERSION + " (band plan)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit)


# ------------------------------------------------------- band conditions

def _num(text):
    m = re.search(r"-?\d+(?:\.\d+)?", text or "")
    return float(m.group(0)) if m else None


# The 10.7 cm solar flux has never been below about 63 (a deep solar minimum)
# and rarely above 300: a reading outside this is a broken feed, not the sun.
# hamqsl.com once said 0 for an hour (2026-11-06), and its band words with
# it, which sent Auto to 60 m and 160 m; any source is checked the same way.
SFI_RANGE = (50, 400)


def sane_sfi(sfi, source):
    if sfi is None or not SFI_RANGE[0] <= sfi <= SFI_RANGE[1]:
        raise ValueError("%s's solar flux %s isn't a real reading" % (
            source, "is missing" if sfi is None else "of %g" % sfi))
    return sfi


def parse_albireo(body):
    """Albireo's /v1/now JSON -> {"source", "updated", "sfi", "a", "k", "bands", "vhf", ...}.

    "bands" is {"80m-40m": {"day": "Fair", "night": "Good"}, ...}, as Albireo
    calculates it; "vhf" is its VHF aurora word. A value whose status isn't
    "ok" (stale, no data) counts as missing."""
    doc = json.loads(body)
    if not isinstance(doc, dict) or doc.get("schema") != "now.v1":
        raise ValueError("not Albireo's now.v1 JSON")

    def val(key):
        f = doc.get(key)
        return f.get("value") if isinstance(f, dict) and f.get("status") == "ok" else None
    bands = {}
    for b in val("hf_bands") or []:
        if isinstance(b, dict) and b.get("band"):
            bands[b["band"]] = {w: b[w] for w in ("day", "night") if isinstance(b.get(w), str)}
    sfi = val("solar_flux")
    if not isinstance(sfi, (int, float)) or not bands:
        raise ValueError("Albireo has no current solar flux or band conditions")
    sane_sfi(sfi, "Albireo")
    k, a = val("kp"), val("a_index")
    aur = val("vhf_aurora")
    return {"source": "albireo", "updated": doc.get("generated_at"), "sfi": int(round(sfi)),
            "a": int(round(a)) if isinstance(a, (int, float)) else None,
            "k": int(round(k)) if isinstance(k, (int, float)) else None,
            "bands": bands, "vhf": {"aurora": aur} if isinstance(aur, str) else {},
            "geomag": val("geomag_field"), "noise": val("noise_s_units")}


def model_conditions(sfi, k):
    """Day and night words for the four HF groups from SFI and K alone: a
    rough stand-in for Albireo's calculation, used when only NOAA answers."""
    hi = min(max((sfi - 65) / 100.0, 0.0), 1.0)      # SFI 65 -> 0, 165 -> 1
    storm = min(max(((k or 0) - 3) / 4.0, 0.0), 1.0)  # K 3 -> 0, K 7 -> 1

    def word(v):
        v *= 1 - 0.7 * storm
        return "Good" if v >= 0.7 else "Fair" if v >= 0.4 else "Poor"
    day = {"80m-40m": .55, "30m-20m": .6 + .4 * hi, "17m-15m": .25 + .7 * hi,
           "12m-10m": .1 + .8 * hi}
    night = {"80m-40m": .85, "30m-20m": .4 + .4 * hi, "17m-15m": .1 + .5 * hi,
             "12m-10m": .05 + .3 * hi}
    return {g: {"day": word(day[g]), "night": word(night[g])} for g in day}


def parse_swpc(flux_json, kp_json):
    """NOAA SWPC's 10.7 cm flux and planetary K JSON -> the same shape as parse_albireo."""
    flux = json.loads(flux_json)
    rows = [r for r in flux if isinstance(r, dict) and r.get("flux") is not None]
    if not rows:
        raise ValueError("no solar flux in SWPC's JSON")
    latest = max(rows, key=lambda r: r.get("time_tag") or "")
    sfi = sane_sfi(float(latest["flux"]), "NOAA")
    kp = json.loads(kp_json)
    k = a = None
    if kp and isinstance(kp[0], list):  # the older shape: a header row, then rows
        head = kp[0]
        last = kp[-1]
        k = float(last[head.index("Kp")]) if "Kp" in head else None
        a = float(last[head.index("a_running")]) if "a_running" in head else None
    elif kp:
        last = max((r for r in kp if isinstance(r, dict)), key=lambda r: r.get("time_tag") or "")
        k, a = last.get("Kp"), last.get("a_running")
    k = int(round(float(k))) if k is not None else None
    return {"source": "swpc", "updated": latest.get("time_tag"), "sfi": int(round(sfi)),
            "a": int(a) if a is not None else None, "k": k,
            "bands": model_conditions(sfi, k), "vhf": {}, "geomag": None, "noise": None}


class Conditions:
    """Band conditions, fetched at most every 45 minutes and kept on disk, so
    the rxd that starts after each band switch doesn't fetch them again."""

    MAX_AGE = 45 * 60    # fetch again after this
    RETRY = 15 * 60      # after a failure, wait this long
    STALE = 3 * 3600     # older than this, they're no guide

    def __init__(self, path, fetch=None, clock=time.time):
        self.path = path
        self.fetch = fetch or http_get
        self.clock = clock
        self.doc = read_json(path, {}) or {}

    def due(self, now=None):
        now = self.clock() if now is None else now
        d = self.doc
        return now - (d.get("fetched") or 0) >= self.MAX_AGE and \
            now - (d.get("tried") or 0) >= self.RETRY

    def refresh(self, now=None):
        """Fetch them (blocking, up to about 20 s); True if they came."""
        now = self.clock() if now is None else now
        errors = []
        cond = None
        try:
            cond = parse_albireo(self.fetch(ALBIREO_URL))
        except Exception as e:  # noqa: BLE001 - any failure falls back to NOAA
            errors.append("Albireo: %s" % (getattr(e, "reason", None) or e))
        if cond is None:
            try:
                cond = parse_swpc(self.fetch(SWPC_FLUX_URL), self.fetch(SWPC_KP_URL))
            except Exception as e:  # noqa: BLE001
                errors.append("NOAA: %s" % (getattr(e, "reason", None) or e))
        d = dict(self.doc, tried=now)
        if cond is not None:
            d.update(fetched=now, cond=cond, error=None)
        else:
            d["error"] = "; ".join(str(x) for x in errors)[:200]
            log("band conditions: %s" % d["error"])
        self.doc = d
        try:
            write_json(self.path, d)
        except OSError as e:
            log("can't keep band conditions in %s: %s" % (self.path, e))
        return cond is not None

    def current(self, now=None):
        """The conditions if they're fresh enough to steer by, else None."""
        now = self.clock() if now is None else now
        c = self.doc.get("cond")
        if c and now - (self.doc.get("fetched") or 0) < self.STALE:
            try:
                sane_sfi(c.get("sfi"), c.get("source") or "the cache")
            except ValueError:
                return None   # kept by an rxd from before the check
            return c
        return None

    def error(self):
        return self.doc.get("error")


# ------------------------------------------------------------- the sun

def sun_elevation(lat, lon, t):
    """The sun's elevation in degrees at (lat, lon) at Unix time t; good to a
    fraction of a degree, which is plenty for day, night and gray line."""
    import math
    d = t / 86400.0 + 2440587.5 - 2451545.0  # days since J2000
    g = math.radians((357.529 + 0.98560028 * d) % 360)
    q = (280.459 + 0.98564736 * d) % 360
    lam = math.radians((q + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g)) % 360)
    eps = math.radians(23.439 - 0.00000036 * d)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (18.697374558 + 24.06570982441908 * d) % 24
    ha = math.radians(gmst * 15 + lon) - ra
    la = math.radians(lat)
    return math.degrees(math.asin(math.sin(la) * math.sin(dec) +
                                  math.cos(la) * math.cos(dec) * math.cos(ha)))


def day_part(t, latlon=None):
    """"day", "gray" (the sun within 6 degrees of the horizon) or "night".
    With no location, this machine's local clock stands in for the sun."""
    if latlon:
        e = sun_elevation(latlon[0], latlon[1], t)
        return "day" if e > 6 else "night" if e < -6 else "gray"
    h = time.localtime(t).tm_hour
    return "day" if 8 <= h < 17 else "gray" if h in (6, 7, 17, 18) else "night"


def sun_times(t, latlon):
    """(sunrise, sunset) Unix times on the station's solar day holding t, either None if it doesn't
    happen (or no location)."""
    if not latlon:
        return None, None
    # The station's own solar day (local mean time from its longitude), not
    # the machine's time zone: on a UTC clock, an American sunset falls after
    # midnight and would come before that day's sunrise.
    off = latlon[1] / 15.0 * 3600
    start = (t + off) // 86400 * 86400 - off
    rise = sset = None
    prev = sun_elevation(latlon[0], latlon[1], start)
    for m in range(5, 24 * 60 + 1, 5):
        e = sun_elevation(latlon[0], latlon[1], start + m * 60)
        if prev < -0.833 <= e and rise is None:
            rise = start + m * 60
        if prev >= -0.833 > e and sset is None:
            sset = start + m * 60
        prev = e
    return rise, sset


# ----------------------------------------------------- scoring a band

def cond_value(band, cond, part):
    """0 to 1: how good the conditions say band is now, or None if they don't say."""
    if not cond:
        return None
    if band in BAND_GROUP:
        g = (cond.get("bands") or {}).get(BAND_GROUP[band]) or {}
        vals = [COND_VALUE.get((g.get(w) or "").lower()) for w in
                (("day", "night") if part == "gray" else (part,))]
        vals = [v for v in vals if v is not None]
        if not vals:
            return None
        v = sum(vals) / len(vals)
        if band == "160m" and part == "day":
            v *= 0.3  # the 80-40 group says little about 160 m by day
        return v
    vhf = " ".join((cond.get("vhf") or {}).values()).lower()
    if band == "6m":
        if "50mhz" in vhf or "6m es" in vhf:
            return 1.0
        sfi = cond.get("sfi") or 0
        return 0.6 if part == "day" and sfi >= 180 else 0.1
    if band == "2m":
        return 1.0 if "144mhz" in vhf else 0.05
    return None  # 2190 m and 630 m: the sun and what's heard are the guide


def band_score(band, part, cond, heard):
    """(score 0..1, what it rests on: "conditions", "heard" or "usual").

    heard is (how much was heard 0..1, how many good looks that rests on).
    The conditions and the usual pattern for the time of day make the base;
    what rxd has actually heard here at this hour soon outweighs them, since
    hearing the most is the point: 72 % after one good look, up to 90 %."""
    prior = BAND_PRIOR[part].get(band, 0.1)
    c = cond_value(band, cond, part)
    base = prior if c is None else 0.4 * prior + 0.6 * c
    h, n = heard or (0.0, 0.0)
    w = 0.9 * n / (n + 0.25) if n > 0 else 0.0
    return round((1 - w) * base + w * h, 4), ("conditions" if c is not None else "usual"), w


class BandHistory:
    """What rxd heard on each profile, by UTC hour, kept on disk.

    A sample is one visit's worth in one hour: units (WSPR slots decoded, or
    minutes of JS8), count (spots or decodes), calls (distinct stations) and
    the median signal level. Old samples count for less: half every 14 days."""

    KEEP_DAYS = 60
    PER_HOUR = 40
    HALF_LIFE = 14 * 86400.0

    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        doc = read_json(path, {}) or {}
        self.bands = doc.get("bands") if isinstance(doc.get("bands"), dict) else {}

    def save(self):
        try:
            write_json(self.path, {"version": 1, "bands": self.bands})
        except OSError as e:
            log("can't keep the band history in %s: %s" % (self.path, e))

    def add(self, name, t, units, count, calls, visit, level=None):
        """Add to the sample for this visit and hour (made if it's new)."""
        hour = "%02d" % time.gmtime(t).tm_hour
        rows = self.bands.setdefault(name, {}).setdefault(hour, [])
        s = rows[-1] if rows and rows[-1].get("v") == visit else None
        if s is None:
            s = {"t": round(t), "v": visit, "units": 0, "count": 0, "calls": 0}
            rows.append(s)
        s["units"] += units
        s["count"] += count
        s["calls"] += calls
        s["t"] = round(t)
        if level is not None:
            s["level"] = round(level, 1)
        cut = self.clock() - self.KEEP_DAYS * 86400
        rows[:] = [x for x in rows if x.get("t", 0) >= cut][-self.PER_HOUR:]
        self.save()

    def heard(self, name, t, scale, per=1.0):
        """(0..1, good looks it rests on, rate) for name around t's UTC hour;
        per is how many units make one good look."""
        hour = time.gmtime(t).tm_hour
        now = self.clock()
        wsum = rsum = 0.0
        for dh, wh in ((0, 1.0), (-1, 0.5), (1, 0.5)):
            for s in (self.bands.get(name) or {}).get("%02d" % ((hour + dh) % 24), []):
                if not s.get("units"):
                    continue
                w = wh * 0.5 ** (max(0.0, now - s.get("t", now)) / self.HALF_LIFE) * \
                    min(s["units"] / per, 3.0)
                rate = (s.get("count", 0) + s.get("calls", 0)) / 2.0 / s["units"]
                wsum += w
                rsum += w * rate
        if wsum <= 0:
            return 0.0, 0.0, None
        import math
        rate = rsum / wsum
        return 1 - math.exp(-rate / scale), wsum, rate


def js8_decoding(rx):
    """Whether rxd's JS8 decoder (rx.js8dec) is running without an error."""
    dec = getattr(rx, "js8dec", None)
    if dec is None or not hasattr(dec, "status"):
        return False
    try:
        st = dec.status()
        return bool(st.get("running", not st.get("error")))
    except Exception:  # noqa: BLE001
        return False


class NeedsFlip(Exception):
    """POST /api/bands can't turn Auto on until a person flips (or confirms)
    the upconverter's switch: 409 with what's needed."""

    def __init__(self, doc, code=409):
        self.code = code
        if "error" not in doc:
            doc = dict(doc, error=(
                "The best %s band now is %s, which needs the %s on %s, and it's %s. Flip the "
                'switch, then send "switch": "%s"%s.' % (
                    "JS8" if doc.get("mode") == "js8" else "WSPR", band_label(doc["band"]), upconverter_name(),
                    station_conf.side_word(doc["needs"]),
                    "on " + station_conf.side_word(doc["position"])
                    if doc["position"] != "unknown" else "not confirmed",
                    doc["needs"],
                    ', or send "switch": "%s" to stay on %s (%s)' % (
                        doc["position"], station_conf.side_word(doc["position"]),
                        band_label(doc["stay"])) if doc.get("stay") else "")))
        self.doc = doc
        super().__init__(doc["error"])


class BandPlanner:
    """Auto: choose and hop bands; Manual: stay put. Runs in rxd, one tick
    every few seconds, and keeps its state on disk across rxd's restarts."""

    TICK = 5.0
    SCAN_SLOTS = 2          # WSPR slots a band needs, scanning
    SETTLE = 90.0           # a switch asked for this recently is still under way
    STAY = 0.85             # stay unless another band scores this much better
    RESCAN = 20 * 3600.0    # a band scanned at this hour this recently counts as heard
    ROWS_EVERY = 60.0       # how often radio's profile list is re-read

    def __init__(self, rx, js8=None, conf_path=None, data_dir=None, profiles=None,
                 switch=None, conditions=None, clock=time.time, latlon=Ellipsis,
                 synced=None, js8_alive=None, position=None):
        self.rx = rx
        self.js8 = js8
        self.conf_path = conf_path or BANDS_CONF
        d = data_dir or BANDS_DIR
        self.state_path = os.path.join(d, "bandplan.json")
        self.profiles = profiles or list_profiles
        self.switch_fn = switch or spawn_switch
        self.clock = clock
        self.cond = conditions or Conditions(os.path.join(d, "conditions.json"), clock=clock)
        self.history = BandHistory(os.path.join(d, "bands.json"), clock=clock)
        self._latlon = latlon   # Ellipsis: the station's grid centre, read live
        self.synced = synced or (lambda: clock_status().get("synced") is not False)
        self.js8_alive = js8_alive or (lambda: js8_decoding(rx))
        # the upconverter switch's confirmed position (None: no switch to mind)
        self.position = position or switch_position
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.conf = self.load_conf()
        self.state = read_json(self.state_path, None)
        self.fresh = self.state is None
        self.state = self.state if isinstance(self.state, dict) else {}
        self.rows, self.rows_at, self.rows_error = None, -1e18, None
        self.tried_at = -1e18
        self.scores = {}
        self.doc = None
        now = clock()
        w = rx.wspr
        self.visit = {"name": rx.s.name, "t": now, "id": int(now), "slots": 0, "units": 0.0,
                      "count": 0, "levels": [], "wspr_last": w.last if w else None,
                      "wspr_seq": w.seq if w else 0, "js8_seq": None, "js8_at": now}
        self.arrive(now)

    # ----------------------------------------------------- settings, state

    @property
    def latlon(self):
        """Where the sun is worked out for: the station's grid centre, live
        (so a GPS fix moves it), or the location the planner was given."""
        return grid_latlon(station_id()[1]) if self._latlon is Ellipsis else self._latlon

    @latlon.setter
    def latlon(self, v):
        self._latlon = v

    def load_conf(self):
        c = dict(PLAN_DEFAULTS)
        doc = read_json(self.conf_path, {})
        if isinstance(doc, dict):
            try:
                c.update(self.check(doc))
            except ValueError as e:
                log("ignoring %s: %s" % (self.conf_path, e))
        return c

    @staticmethod
    def check(doc):
        """The valid settings in doc; ValueError for one that isn't."""
        out = {}
        for k, v in doc.items():
            if k == "plan":
                if v not in ("auto", "manual"):
                    raise ValueError("plan must be auto or manual")
            elif k == "mode":
                if v not in PLAN_MODES:
                    raise ValueError("mode must be wspr or js8")
            elif k == "bands":
                if v is not None and (not isinstance(v, list) or
                                      any(b not in BAND_ORDER for b in v)):
                    raise ValueError("bands must be null (the default) or a list of: " +
                                     ", ".join(BAND_ORDER))
                v = None if v is None else [b for b in BAND_ORDER if b in v]
            elif k == "dwell_min":
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not 2 <= v <= 60:
                    raise ValueError("dwell_min must be 2 to 60 minutes")
            elif k == "every_min":
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not 10 <= v <= 240:
                    raise ValueError("every_min must be 10 to 240 minutes")
            elif k == "cross_side":
                if not isinstance(v, bool):
                    raise ValueError("cross_side must be true or false")
            else:
                continue  # scan and anything unknown are not settings
            out[k] = v
        return out

    def save_conf(self):
        try:
            write_json(self.conf_path, self.conf)
        except OSError as e:
            log("can't save the band plan's settings in %s: %s" % (self.conf_path, e))

    def save_state(self):
        try:
            write_json(self.state_path, self.state)
        except OSError as e:
            log("can't keep the band plan's state in %s: %s" % (self.state_path, e))

    def arrive(self, now):
        """A new rxd on rx.s.name: carry on if the plan sent it here, or go
        Manual if someone switched to it by hand (radio NAME, a picker)."""
        name = self.rx.s.name
        st = self.state
        if not self.fresh and self.conf["plan"] == "auto" and \
                name not in (st.get("on"), st.get("requested")):
            self.conf["plan"] = "manual"
            self.save_conf()
            st["reason"] = "Manual: %s was chosen outside the band plan" % name
            log("band plan: Manual, since %s was switched to by hand" % name)
        elif self.fresh and self.conf["plan"] == "auto" and not os.path.exists(self.conf_path) \
                and not getattr(self.rx.s, "decoder", None):
            # A first start on a station, with no plan ever saved: it's there to
            # be heard, so the plan waits to be turned on instead of taking the
            # radio to WSPR.
            self.conf["plan"] = "manual"
            self.save_conf()
            st["reason"] = "Manual: %s was chosen outside the band plan" % name
        st["on"], st["requested"], st["requested_at"] = name, None, None
        if self.fresh:
            st["after_scan"] = True  # the very first choice: the best band, no margin
        self.save_state()

    # ------------------------------------------------------------- inputs

    def profile_rows(self, now, force=False):
        if force or self.rows is None or now - self.rows_at >= self.ROWS_EVERY:
            try:
                self.rows = self.profiles()["profiles"]
                self.rows_error = None
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
                self.rows_error = str(e)
            self.rows_at = now
        return self.rows or []

    def side_up(self):
        """True if the upconverter is (as far as rxd knows) on UPCONVERT: the
        side the running profile needs, which is how its switch was last set."""
        with self.rx.s.lock:
            return self.rx.s.upconverter() > 0

    def enabled(self, up):
        b = self.conf.get("bands")
        if b is None:  # the default: every band (Win's call, 2026-11-06); the side
            return list(BAND_ORDER)  # rule still keeps Auto to the switch's side
        return list(b)

    def plan_rows(self, now, mode=None):
        mode = mode or self.conf["mode"]
        return [r for r in self.profile_rows(now)
                if r.get("plan") and r.get("decoder") == mode and r.get("band")]

    @staticmethod
    def why_not(r, en, pos):
        """Why Auto may not pick row r (None: it may). en: the bands enabled;
        pos: the switch's confirmed position, or None when there's no switch.
        A band on the other side of a switch only a person can flip is never
        Auto's: rxd can't flip it, and listening there hears nothing."""
        if r["band"] not in en:
            return "not enabled"
        if pos == "unknown":
            return "the %s's switch isn't confirmed" % upconverter_name()
        if pos is not None and station_conf.side(r.get("upconvert")) != pos:
            return "needs the %s on %s" % (upconverter_name(),
                                           station_conf.side_word(station_conf.side(r.get("upconvert"))))
        return None

    def candidates(self, now):
        """(the profiles Auto may pick from, {band: why not} for the others)."""
        en = self.enabled(self.side_up())
        pos = self.position()
        out, why = [], {}
        for r in self.plan_rows(now):
            w = self.why_not(r, en, pos)
            if w:
                why[r["band"]] = w
            else:
                out.append(r)
        return out, why

    def learning(self):
        """Whether what's heard now says anything about the band: not while the
        switch's position is unknown, nor when the tuning needs the other side
        from the one confirmed (then nothing is heard, whatever the band)."""
        pos = self.position()
        return pos is None or pos == station_conf.side(self.side_up())

    def side_limit(self, now, pos):
        """"Only BYPASS bands: 6 m, 2 m", when a switch keeps Auto to one side."""
        if pos not in station_conf.POSITIONS:
            return None
        cands = [r["band"] for r in self.candidates(now)[0]]
        bands = [b for b in BAND_ORDER if b in cands]
        if not bands:
            return None
        words = [band_label(b) for b in bands]
        return "Only %s bands: %s" % (station_conf.side_word(pos), ", ".join(words) if len(words) <= 4
                                      else "%s to %s" % (words[0], words[-1]))

    def current_row(self, now):
        name = self.rx.s.name
        return next((r for r in self.profile_rows(now) if r.get("name") == name), None)

    # ------------------------------------------------------------ learning

    def sample(self, now):
        """Count what was heard on this band since the last tick."""
        v = self.visit
        row = self.current_row(now)
        if not row or not row.get("band") or not row.get("plan"):
            return
        snap = self.rx.s.snapshot()
        if abs(snap["dial"] - float(row.get("freq") or 0)) > 5000:
            return  # retuned by hand within the profile: not this band's dial
        chain = self.rx.chain
        if chain is not None and snap.get("gain_db") is not None:
            v["levels"].append(chain.level_db)
            del v["levels"][:-240]
        if not self.synced():
            return  # with the clock off nothing decodes; that says nothing of the band
        learn = self.learning()
        w = self.rx.wspr
        if row.get("decoder") == "wspr" and w is not None:
            last = w.last
            if last and last != v["wspr_last"]:
                v["wspr_last"] = last
                got = w.since(v["wspr_seq"])
                v["wspr_seq"] = got["seq"]
                if not learn:
                    return  # the switch unknown, or the wrong way: nothing to learn
                calls = {x.get("call") for x in got["lines"] if x.get("call")}
                try:
                    import calendar
                    t = calendar.timegm(time.strptime(last["slot"], "%Y-%m-%dT%H:%M:00Z"))
                except (ValueError, KeyError, TypeError):
                    t = now
                v["slots"] += 1
                v["units"] += 1
                v["count"] += int(last.get("spots") or 0)
                self.history.add(row["name"], t, 1, int(last.get("spots") or 0), len(calls),
                                 v["id"], self.level())
        elif row.get("decoder") == "js8" and self.js8 is not None:
            if v["js8_seq"] is None:
                v["js8_seq"] = self.js8.since(0)["seq"]
                v["js8_at"] = now
                return
            if now - v["js8_at"] < 60:
                return
            minutes = (now - v["js8_at"]) / 60.0
            got = self.js8.since(v["js8_seq"])
            v["js8_seq"], v["js8_at"] = got["seq"], now
            if not self.js8_alive() or not learn:
                return
            dial = snap["dial"]
            lines = [x for x in got["lines"]
                     if abs(float(x.get("freq") or 0) - dial) < 3000]
            calls = {x.get("from") for x in lines if x.get("from")}
            v["units"] += minutes
            v["count"] += len(lines)
            self.history.add(row["name"], now, round(minutes, 2), len(lines), len(calls),
                             v["id"], self.level())

    def level(self):
        lv = sorted(self.visit["levels"])
        return lv[len(lv) // 2] if lv else None

    def heard(self, name, mode, now):
        return self.history.heard(name, now, HEARD_SCALE.get(mode, 3.0),
                                  HEARD_PER.get(mode, 1.0))

    def visit_done(self, now):
        v = self.visit
        dwell = max(float(self.conf["dwell_min"]), 2.0) * 60
        if now - v["t"] < dwell:
            return False
        if self.conf["mode"] == "wspr" and v["slots"] < self.SCAN_SLOTS:
            # no slots at all for long past the dwell: wsprd or the audio is
            # broken here; move on rather than wait forever
            return now - v["t"] > dwell + 6 * 60
        return True

    def quiet(self, now):
        """Not in the middle of decoding a WSPR slot, whose spots a switch would lose."""
        w = self.rx.wspr
        if w is None:
            return True
        if w.decoding is not None or not w.jobs.empty():
            return False
        return w.slot is None or now - w.slot < 60 or self.visit["slots"] == 0

    # ------------------------------------------------------------ deciding

    def part(self, now):
        return day_part(now, self.latlon)

    def score_all(self, rows, now, cond):
        part = self.part(now)
        out = {}
        for r in rows:
            h, n, rate = self.heard(r["name"], r["decoder"], now)
            s, basis, w = band_score(r["band"], part, cond, (h, n))
            out[r["name"]] = {"score": s, "basis": basis, "heard_w": w, "visits": round(n, 2),
                              "rate": round(rate, 2) if rate is not None else None}
        return out

    def because(self, row, sc, cond, now, stay=False, rival=None):
        """Why row is the one, in words. rival: the better-scoring band stayed off."""
        b = band_label(row["band"])
        if rival is not None:
            return "%s: staying; about as good as %s %s" % (
                b, band_label(rival["band"]),
                ("by conditions (SFI %s, K %s, %s)" % (cond.get("sfi"), cond.get("k"),
                                                       PART_WORDS[self.part(now)]))
                if cond else "by what rxd has heard at this hour")
        part = PART_WORDS[self.part(now)]
        unit = "spots a slot" if row["decoder"] == "wspr" else "decodes a minute"
        heard = sc.get("heard_w", 0) > 0 and sc.get("rate") is not None
        if cond:
            idx = "SFI %s, K %s, %s" % (cond.get("sfi"), cond.get("k"), part)
            what = "conditions and what rxd has heard here" if heard else "conditions"
            return "%s: %s by %s (%s)" % (b, "still best" if stay else "best", what, idx)
        if heard:
            return "%s: %s heard at this hour (%.1f %s); no band conditions" % (
                b, "still best" if stay else "best", sc["rate"], unit)
        return "%s: usually best by %s; no band conditions and nothing heard yet" % (b, part)

    def switch(self, row, reason, now):
        st = self.state
        st["reason"] = reason
        if row["name"] == self.rx.s.name:
            self.save_state()
            return
        if st.get("requested") == row["name"] and now - (st.get("requested_at") or 0) < self.SETTLE:
            return  # asked already; radio is on its way
        if now - self.tried_at < 60:
            return
        self.tried_at = now
        st["requested"], st["requested_at"] = row["name"], now
        self.save_state()
        log("band plan: switching to %s: %s" % (row["name"], reason))
        try:
            self.switch_fn(row["name"])
        except OSError as e:
            st["reason"] = "Can't switch to %s: %s" % (row["name"], e)
            self.save_state()

    def start_scan(self, rows, now, why):
        cur = self.rx.s.name
        part = self.part(now)
        order = sorted(rows, key=lambda r: (r["name"] != cur, -BAND_PRIOR[part].get(r["band"], 0)))
        st = self.state
        st.update(phase="scan", scan=[r["name"] for r in order], scan_i=0, scan_why=why,
                  next_eval=None)
        self.scan_step(order[0], now)

    def scan_step(self, row, now):
        st = self.state
        n, i = len(st["scan"]), st["scan_i"]
        self.switch(row, "Scanning: %s, %d of %d (%s)" % (band_label(row["band"]), i + 1, n,
                                                          st.get("scan_why") or "learning"),
                    now)

    def evaluate(self, now, cands, fresh=False):
        """Choose among cands. Staying put wins a near tie (a switch costs a slot),
        except straight after a scan, whose point was to compare them."""
        st = self.state
        cond = self.cond.current(now)
        sc = self.score_all(cands, now, cond)
        self.scores = sc
        if cond is None and self.synced():
            scanned = st.setdefault("scanned", {})
            hour = time.gmtime(now).tm_hour
            unknown = [r for r in cands if sc[r["name"]]["visits"] < 0.5 and
                       now - scanned.get("%s@%02d" % (r["name"], hour), 0) > self.RESCAN]
            if unknown:
                self.start_scan(unknown, now, "no band conditions; learning this hour")
                return
        best = max(cands, key=lambda r: sc[r["name"]]["score"])
        cur = next((r for r in cands if r["name"] == self.rx.s.name), None)
        st.update(phase="hold", scan=None, scan_i=None,
                  next_eval=now + float(self.conf["every_min"]) * 60)
        stay = sc[best["name"]]["score"] * (1.0 if fresh else self.STAY)
        if cur is not None and sc[cur["name"]]["score"] >= stay:
            rival = None if sc[cur["name"]]["score"] >= sc[best["name"]]["score"] else best
            self.switch(cur, self.because(cur, sc[cur["name"]], cond, now, stay=True,
                                          rival=rival), now)
        else:
            self.switch(best, self.because(best, sc[best["name"]], cond, now), now)

    def decide(self, now):
        st = self.state
        cur = self.rx.s.name
        pos = self.position()
        if st.get("position") != pos:
            # confirmed (or flipped, or forgotten at a start-up): choose afresh
            st.update(position=pos, phase=None, scan=None, scan_i=None, next_eval=None)
            if (st.get("reason") or "").startswith("Paused"):
                st["reason"] = None
        if self.conf["plan"] != "auto":
            st["phase"] = "manual"
            if not (st.get("reason") or "").startswith("Manual"):
                st["reason"] = "Manual: staying on %s" % cur
            return
        if st.get("phase") == "manual":
            st["phase"] = None
            st["reason"] = None
        if pos == "unknown":
            # nobody has said which way the switch is: no scanning, no hopping
            st.update(phase="paused", reason="Paused: confirm the %s's switch" % upconverter_name())
            return
        if st.get("phase") == "paused":
            st.update(phase=None, reason=None)
        cands, _ = self.candidates(now)
        if not cands:
            st.update(phase="idle", reason="Auto: no %s bands enabled on the %s's %s side" % (
                "WSPR" if self.conf["mode"] == "wspr" else "JS8", upconverter_name(),
                station_conf.side_word(pos) if pos else
                "UPCONVERT" if self.side_up() else "BYPASS") if not self.rows_error else
                "Auto: can't list profiles (%s)" % self.rows_error)
            return
        names = [r["name"] for r in cands]
        if st.get("phase") == "scan" and (st.get("scan_why") or "").startswith("no band") and \
                self.cond.current(now) and self.quiet(now):
            st["phase"] = None  # scanning for want of conditions, and now there are some
        if st.get("phase") == "scan" and st.get("scan"):
            scan = [n for n in st["scan"] if n in names]
            if not scan:
                st["phase"] = None
            else:
                if scan != st["scan"]:
                    i = st.get("scan_i") or 0
                    keep = st["scan"][i] if i < len(st["scan"]) else None
                    st["scan"] = scan
                    st["scan_i"] = scan.index(keep) if keep in scan else min(i, len(scan) - 1)
                i = st["scan_i"]
                target = next(r for r in cands if r["name"] == st["scan"][i])
                if cur != target["name"]:
                    self.scan_step(target, now)
                    return
                if not self.visit_done(now) or not self.quiet(now):
                    v = self.visit
                    extra = " · slot %d of %d" % (min(v["slots"] + 1, self.SCAN_SLOTS),
                                                   self.SCAN_SLOTS) \
                        if self.conf["mode"] == "wspr" else ""
                    st["reason"] = "Scanning: %s, %d of %d (%s)%s" % (
                        band_label(target["band"]), i + 1, len(st["scan"]),
                        st.get("scan_why") or "learning", extra)
                    return
                scanned = st.setdefault("scanned", {})
                scanned["%s@%02d" % (cur, time.gmtime(now).tm_hour)] = now
                for k in [k for k, t in scanned.items() if now - t > self.RESCAN]:
                    del scanned[k]
                if i + 1 < len(st["scan"]):
                    st["scan_i"] = i + 1
                    nxt = next(r for r in cands if r["name"] == st["scan"][i + 1])
                    self.scan_step(nxt, now)
                    return
                st["phase"], st["after_scan"] = None, True  # the scan is done: choose
        due = st.get("phase") != "hold" or cur not in names or \
            now >= (st.get("next_eval") or 0)
        if due and self.quiet(now):
            self.evaluate(now, cands, fresh=bool(st.pop("after_scan", False)))

    # ---------------------------------------------------------- the loop

    def tick(self, now=None):
        now = self.clock() if now is None else now
        if self.cond.due(now):
            self.cond.refresh(now)  # outside the lock: it can take seconds
        with self.lock:
            self.sample(now)
            self.decide(now)
            self.save_state()
            self.doc = self.build_status(now)

    def run(self):
        while not self.rx.stop.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - the plan must never take rxd down
                log("band plan: %s: %s" % (type(e).__name__, e))
            self.wake.wait(self.TICK)
            self.wake.clear()

    def start(self):
        threading.Thread(target=self.run, name="bands", daemon=True).start()

    # --------------------------------------------------------------- API

    def flip_for(self, now, mode, pos):
        """Turning Auto on for mode with the switch at pos (a position, or
        "unknown"): None if the best band is on this side, else what the
        person has to do first: {"needs", "band", "profile", "position",
        "stay"}, stay being the best band on the side it's on now (or None)."""
        en = self.enabled(self.side_up())
        rows = [r for r in self.plan_rows(now, mode) if r["band"] in en]
        if not rows:
            return None
        sc = self.score_all(rows, now, self.cond.current(now))
        best = max(rows, key=lambda r: sc[r["name"]]["score"])
        needs = station_conf.side(best.get("upconvert"))
        if needs == pos:
            return None
        here = [r for r in rows if station_conf.side(r.get("upconvert")) == pos]
        stay = max(here, key=lambda r: sc[r["name"]]["score"]) if here else None
        return {"mode": mode, "needs": needs, "band": best["band"], "profile": best["name"],
                "position": pos, "stay": stay["band"] if stay else None}

    def configure(self, doc):
        """POST /api/bands: settings, {"scan": true} to scan now, and "switch"
        to confirm the upconverter's switch on the way to Auto."""
        if not isinstance(doc, dict):
            raise ValueError("body must be a JSON object")
        unknown = set(doc) - set(PLAN_DEFAULTS) - {"scan", "switch"}
        if unknown:
            raise ValueError("unknown field(s): " + ", ".join(sorted(unknown)))
        new = self.check(doc)
        if "scan" in doc and not isinstance(doc["scan"], bool):
            raise ValueError("scan must be true or false")
        confirm = doc.get("switch")
        if confirm is not None and confirm not in station_conf.POSITIONS:
            raise ValueError('switch must be "upconvert" or "bypass"')
        now = self.clock()
        with self.lock:
            # Turning Auto on (or changing what it listens for) from anywhere,
            # an FM station included: Auto goes to the best band, and if that's
            # across a switch only a person can flip, the person flips it and
            # says so ("switch"), or keeps it where it is and says that.
            plan = new.get("plan", self.conf["plan"])
            mode = new.get("mode", self.conf["mode"])
            going = plan == "auto" and (self.conf["plan"] != "auto" or mode != self.conf["mode"]
                                        or confirm is not None)
            pos = self.position()
            if confirm is not None and pos is None:
                raise ValueError("this station has no upconverter switch to confirm")
            if going and pos is not None:
                if confirm is None:
                    flip = self.flip_for(now, mode, pos)
                    if flip:
                        raise NeedsFlip(flip)
                else:
                    try:
                        station_conf.confirm_switch(confirm)
                    except OSError as e:
                        raise NeedsFlip({"error": "can't keep the switch's position: %s" % e},
                                        503)
                    log("the %s's switch confirmed on %s, for the band plan" % (
                        upconverter_name(), station_conf.side_word(confirm)))
            old = dict(self.conf)
            self.conf.update(new)
            if doc.get("scan"):
                self.conf["plan"] = "auto"
            self.save_conf()
            st = self.state
            changed = any(old.get(k) != self.conf.get(k) for k in ("plan", "mode", "bands"))
            if doc.get("scan"):
                cands, _ = self.candidates(now)
                if cands:
                    self.start_scan(cands, now, "asked for")
            elif changed and self.conf["plan"] == "auto":
                st.update(phase=None, scan=None, scan_i=None, next_eval=None)
            elif self.conf["plan"] == "auto" and old.get("every_min") != self.conf["every_min"] \
                    and st.get("phase") == "hold":
                st["next_eval"] = now + float(self.conf["every_min"]) * 60
            if self.conf["plan"] == "manual":
                st["reason"] = "Manual: staying on %s" % self.rx.s.name
            self.save_state()
            self.doc = self.build_status(now)
        self.wake.set()
        return self.describe()

    def manual_pick(self, name):
        """A profile picked by hand (POST /api/profile): the plan goes Manual."""
        with self.lock:
            if self.conf["plan"] == "auto":
                self.conf["plan"] = "manual"
                self.save_conf()
            self.state["reason"] = "Manual: %s picked by hand" % name
            self.state["on"] = name  # so the next rxd doesn't take it for a surprise
            self.save_state()
            self.doc = self.build_status(self.clock())

    def hand_tuned(self):
        """The dial or mode set by hand (POST /api/tune): as with a profile
        picked by hand, the plan goes Manual, or it would take the radio back
        at its next change of band."""
        with self.lock:
            if self.conf["plan"] != "auto":
                return
            self.conf["plan"] = "manual"
            self.save_conf()
            self.state.update(phase="manual", reason="Manual: tuned by hand")
            self.save_state()
            self.doc = self.build_status(self.clock())
        log("band plan: Manual, since the radio was tuned by hand")

    def build_status(self, now):
        st = self.state
        cond = self.cond.current(now)
        up = self.side_up()
        pos = self.position()
        row = self.current_row(now)
        scan = None
        if st.get("phase") == "scan" and st.get("scan"):
            i = st.get("scan_i") or 0
            nm = st["scan"][min(i, len(st["scan"]) - 1)]
            r = next((x for x in self.profile_rows(now) if x.get("name") == nm), None)
            scan = {"i": i + 1, "n": len(st["scan"]), "profile": nm,
                    "band": r.get("band") if r else None}
        rise, sset = sun_times(now, self.latlon)
        part = self.part(now)
        return {"plan": self.conf["plan"], "mode": self.conf["mode"],
                "phase": st.get("phase") or ("manual" if self.conf["plan"] != "auto" else "idle"),
                "profile": self.rx.s.name, "band": row.get("band") if row else None,
                "reason": st.get("reason") or ("Auto: choosing a band" if
                                               self.conf["plan"] == "auto" else
                                               "Manual: staying on %s" % self.rx.s.name),
                "scan": scan, "next_at": st.get("next_eval") if st.get("phase") == "hold" else None,
                "switching_to": st.get("requested"),
                "bands": self.enabled(up), "default_bands": self.conf.get("bands") is None,
                "dwell_min": self.conf["dwell_min"], "every_min": self.conf["every_min"],
                "cross_side": self.conf["cross_side"],
                # the side Auto keeps to: the switch's confirmed position (null
                # until it's confirmed), or with no switch the tuning's side
                "side": (station_conf.side_word(pos) if pos in station_conf.POSITIONS else None)
                if pos else "UPCONVERT" if up else "BYPASS",
                "side_limit": self.side_limit(now, pos) if self.conf["plan"] == "auto" else None,
                "sun": {"part": part, "words": PART_WORDS[part], "sunrise": rise, "sunset": sset,
                        "located": bool(self.latlon)},
                "conditions": None if not cond else {
                    "source": cond.get("source"), "sfi": cond.get("sfi"), "a": cond.get("a"),
                    "k": cond.get("k"), "updated": cond.get("updated"),
                    "fetched": self.cond.doc.get("fetched"), "bands": cond.get("bands"),
                    "credit": CREDITS.get(cond.get("source"), "")},
                "conditions_error": None if cond else self.cond.error()}

    def status(self):
        doc = self.doc
        if doc is None:
            with self.lock:
                doc = self.doc = self.build_status(self.clock())
        return doc

    def describe(self):
        """GET /api/bands: settings, status, and every band profile with how it scores."""
        now = self.clock()
        with self.lock:
            cond = self.cond.current(now)
            up = self.side_up()
            en = self.enabled(up)
            pos = self.position()
            rows = []
            for mode in PLAN_MODES:
                prs = self.plan_rows(now, mode)
                sc = self.score_all(prs, now, cond)
                for r in sorted(prs, key=lambda r: BAND_ORDER.index(r["band"])
                                if r["band"] in BAND_ORDER else 99):
                    why = self.why_not(r, en, pos)
                    s = sc[r["name"]]
                    rows.append({"name": r["name"], "mode": mode, "band": r["band"],
                                 "freq": r.get("freq"), "upconvert": bool(r.get("upconvert")),
                                 "enabled": r["band"] in en, "eligible": why is None,
                                 "why_not": why, "score": s["score"], "basis": s["basis"],
                                 "heard": {"rate": s["rate"], "visits": s["visits"]}})
            return {"config": dict(self.conf), "status": self.build_status(now),
                    "all_bands": list(BAND_ORDER), "profiles": rows}


def make_bands(rx, js8):
    """The band plan for a live rxd, or None (RXD_BANDS=off, or not the dongle)."""
    env = os.environ.get("RXD_BANDS", "")
    if env == "off" or (env != "on" and not isinstance(rx.src, RtlSource)):
        return None
    if getattr(rx.src, "fallback", False):
        # Another radio and antenna: what it hears would teach the plan wrong.
        log("band plan off: on the fallback dongle")
        return None
    try:
        bp = BandPlanner(rx, js8)
    except Exception as e:  # noqa: BLE001 - never stop rxd for the plan
        log("band plan off: %s" % e)
        return None
    bp.start()
    return bp


# ---------------------------------------------------------------------- map
# The web UI's station map. Two endpoints, both read-only:
#   GET /api/v1/tiles/Z/X/Y.png  offline raster tiles (z/x/y, Web Mercator),
#                         from $RXD_TILES or the tree meshtastic-ui keeps
#                         (rx installs one): ~/.portduino/default/maps/<style>/
#                         (OSM standard style, zoom 1-6 worldwide). Nothing
#                         is ever fetched from the internet.
#   GET /api/v1/tiles/info.json  whether there are tiles, and which zooms
#   GET /api/v1/stations  stations heard by JS8 and WSPR that have a grid,
#                         one per mode and call, at their grid square's centre
# Grids for JS8 stations come from their own heartbeats and CQs ("Q1ABC: @HB
# HEARTBEAT FN31"), in rxd's JS8 logs: DIRECTED.TXT keeps the grid of those,
# and ALL.TXT beside it has every frame, including those of messages that
# never finished. Learned grids are kept in $RXD_GRIDS
# (~/.local/share/rxd/grids.json) so a station that heartbeats once stays on
# the map when it's heard again later. No online callsign lookups.

TILE_DIRS = (os.environ.get("RXD_TILES", ""), "~/.portduino/default/maps", "/maps")
TILE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}
TILE_PATH = re.compile(r"^/tiles/(\d{1,2})/(\d{1,7})/(\d{1,7})\.(png|jpg|jpeg|webp)$")
GRIDS_FILE = os.path.expanduser(os.environ.get("RXD_GRIDS", "~/.local/share/rxd/grids.json"))
TILE_ATTRIBUTION = "\u00a9 OpenStreetMap contributors"


def tile_root(dirs=TILE_DIRS):
    """The first directory holding a z/x/y tree, as (path, sorted zooms), else (None, [])."""
    for d in dirs:
        if not d:
            continue
        d = os.path.expanduser(d)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        zooms = sorted(int(n) for n in names if n.isdigit() and os.path.isdir(os.path.join(d, n)))
        if zooms:
            return os.path.realpath(d), zooms
        # meshtastic-ui's layout: maps/<style>/z/x/y, OSM's style first
        for style in sorted(names, key=lambda n: (n not in ("openstreetmap", "osm"), n)):
            sub = os.path.join(d, style)
            try:
                zs = sorted(int(n) for n in os.listdir(sub) if n.isdigit())
            except OSError:
                continue
            if zs:
                return os.path.realpath(sub), zs
    return None, []


def tile_file(root, path):
    """The file for /tiles/Z/X/Y.ext under root, or None for anything else."""
    m = TILE_PATH.match(path)
    if not root or not m:
        return None, None
    z, x, y = int(m[1]), int(m[2]), int(m[3])
    if z > 22 or x >= 1 << z or y >= 1 << z:
        return None, None
    f = os.path.realpath(os.path.join(root, str(z), str(x), "%d.%s" % (y, m[4])))
    if not f.startswith(root + os.sep) or not os.path.isfile(f):
        return None, None
    return f, TILE_TYPES[m[4]]


# GET /api/v1/tiles/LAYER/Z/X/Y: the layers someone preloaded (maps.py), and
# "default", the tree above by that name. "overview" is what's behind the area
# picker, for the places someone has looked at there.
LAYER_PATH = re.compile(r"^/tiles/(default|overview|street|terrain|satellite)/(\d{1,2})/(\d{1,7})/(\d{1,7})"
                        r"(?:\.(?:png|jpg|jpeg|webp|mvt))?$")


def default_layer(root=None):
    """The default layer, as maps.py describes one."""
    path, zooms = root or tile_root()
    return {"available": bool(path), "min": zooms[0] if zooms else None,
            "max": zooms[-1] if zooms else None}


def serve_layer(h, m):
    layer, (z, x, y) = m[1], (int(v) for v in m.groups()[1:])
    data = None
    if layer == "default":
        root, _ = getattr(h.server, "tile_root", None) or tile_root()
        for ext in TILE_TYPES:
            f, _ = tile_file(root, "/tiles/%d/%d/%d.%s" % (z, x, y, ext))
            if f:
                with open(f, "rb") as fh:
                    data = fh.read()
                break
    elif getattr(h.server, "maps", None) is not None:
        data = h.server.maps.tile(layer, z, x, y)
    if data is None:
        return h.send(404, {"error": "no such tile"})
    ctype, packed = maps_mod.kind_of(data)
    if packed and "gzip" not in h.headers.get("Accept-Encoding", ""):
        data, packed = gzip.decompress(data), False
    h.send_response(200)
    h.send_header("Content-Type", ctype)
    if packed:
        h.send_header("Content-Encoding", "gzip")
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Vary", "Accept-Encoding")
    h.send_header("Cache-Control", "max-age=86400")
    h.end_headers()
    h.wfile.write(data)


def serve_tile(h, path):
    m = LAYER_PATH.match(path)
    if m:
        return serve_layer(h, m)
    root, zooms = getattr(h.server, "tile_root", None) or tile_root()
    if path == "/tiles/info.json":
        return h.send(200, {"available": bool(root), "zooms": zooms,
                            "min": zooms[0] if zooms else None, "max": zooms[-1] if zooms else None,
                            "attribution": TILE_ATTRIBUTION if root else None})
    f, ctype = tile_file(root, path)
    if not f:
        return h.send(404, {"error": "no such tile"})
    with open(f, "rb") as fh:
        body = fh.read()
    h.send_response(200)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Cache-Control", "max-age=86400")
    h.end_headers()
    h.wfile.write(body)


def js8_grid(text):
    """(call, grid) from a JS8 heartbeat or CQ that carries one, else None."""
    frm, _, body = (text or "").replace("\u2662", "").partition(":")
    frm, words = frm.strip(), body.split()
    if len(words) < 2 or not CALLSIGN.match(frm) or not GRID.match(words[-1]):
        return None
    if not {"HEARTBEAT", "CQ", "GRID"} & set(words[:-1]):
        return None
    g = words[-1]
    return frm, g[:4].upper() + g[4:].lower()


# ALL.TXT, one line per JS8 frame:
# "2026-11-06 10:47:00-11  0.3  605 B  3+pVJzNoOkJW         3    WD4UQ: @HB HEARTBEAT EM88"
JS8_ALL_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s*([+-]?\d+)\s+[+-]?\d+\.\d+\s+\d+\s+"
                          r"\S\s+\S+\s+\d+\s+(.*\S)\s*$")


def iso_utc(t):
    """'2026-11-06 10:47:03' or '2026-11-06T12:20:00Z' (both UTC) -> '2026-11-06T10:47:03Z'."""
    m = re.match(r"^(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d)(:\d\d)?", t or "")
    return "%sT%s%sZ" % (m[1], m[2], m[3] or ":00") if m else None


# The offline callsign database rxd/callsign_db.py builds (FCC licences
# geocoded to 6-character grids, ZIP centroids, and cty.dat prefixes for
# everyone else). Read-only here; reopened when the updater replaces it.
CALLSIGNS_DB = os.path.expanduser(os.environ.get("RXD_CALLSIGNS", "~/.local/share/rxd/callsigns.sqlite"))
# call suffixes that say how, not where: /P portable, /M mobile, /QRP ...
CALL_SUFFIXES = {"P", "M", "QRP", "QRPP", "A", "LH", "R", "B", "J", "Y"}


class CallBook:
    """call -> {"grid", "prec": "addr" | "zip" | "country", "region"}, or None."""

    def __init__(self, path=None):
        self.path = path or CALLSIGNS_DB
        self.con = self.stamp = None
        self.memo = {}

    def db(self):
        try:
            st = os.stat(self.path)
        except OSError:
            st = None
        stamp = st and (st.st_ino, st.st_mtime_ns)
        if stamp != self.stamp:
            if self.con:
                self.con.close()
            self.con, self.stamp, self.memo = None, stamp, {}
            if st:
                try:
                    self.con = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(self.path),
                                               uri=True, check_same_thread=False)
                    self.con.execute("SELECT 1 FROM calls LIMIT 1")
                except sqlite3.Error as e:
                    log("callsign database %s unusable: %s" % (self.path, e))
                    self.con = None
        return self.con

    def country(self, con, s):
        keys = ["=" + s] + [s[:n] for n in range(len(s), 0, -1)]
        rows = dict((k, (g, e)) for k, g, e in con.execute(
            "SELECT prefix, grid, entity FROM prefixes WHERE prefix IN (%s)" % ",".join("?" * len(keys)),
            keys))
        for k in keys:
            if k in rows:
                return {"grid": rows[k][0], "prec": "country", "region": rows[k][1]}
        return None

    def lookup(self, call):
        con = self.db()
        call = (call or "").strip().upper()
        if not con or not call:
            return None
        if call in self.memo:
            return self.memo[call]
        try:
            self.memo[call] = r = self.find(con, call)
        except sqlite3.Error:
            r = None
        return r

    def find(self, con, call):
        parts = [p for p in call.split("/") if p]
        if not parts or any(p in ("MM", "AM") for p in parts[1:]):
            return None  # at sea or in the air
        r = con.execute("SELECT grid, entity FROM prefixes WHERE prefix=?", ("=" + call,)).fetchone()
        if r:
            return {"grid": r[0], "prec": "country", "region": r[1]}
        full = [p for p in parts if CALLSIGN.match(p)]
        home = max(full, key=len) if full else parts[0]
        rest = [p for p in parts if p != home and p not in CALL_SUFFIXES]
        if rest:  # VE3/KA1PID, EA8/K1ABC, KA1PID/4: operating away from home
            where = rest[0]
            if where.isdigit():
                where = home
            return self.country(con, where)
        r = con.execute("SELECT grid, prec, region FROM calls WHERE call=?", (home,)).fetchone()
        if r:
            return {"grid": r[0], "prec": r[1], "region": r[2]}
        return self.country(con, home)


class StationMap:
    """Heard stations with a grid, merged per mode and call, for /api/stations."""

    ALL_TAIL = 262144

    def __init__(self, js8=None, wspr=None, all_path=None, grids_path=None, clock=time.time,
                 me=None, book=None):
        self.js8 = js8                # a Js8Feed (or anything with since())
        self.book = book if book is not None else CallBook()  # the offline callsign database
        self.wspr = wspr              # a callable returning the WsprDecoder or None
        self.all_path = all_path if all_path is not None else \
            os.path.join(os.path.dirname(JS8_LOG), "ALL.TXT")
        self.grids_path = grids_path if grids_path is not None else GRIDS_FILE
        self.clock = clock
        self._me = me                 # (call, grid), or None: this station, read live
        self.lock = threading.Lock()
        self.grids = {}               # call -> {"grid", "time"}
        self.heard = {}               # call -> JS8 frames from ALL.TXT: {"time", "snr", "freq"}
        self.all_pos = self.all_inode = None
        self.dirty = False
        try:
            with open(self.grids_path, encoding="utf-8") as fh:
                doc = json.load(fh)
            self.grids = {c: v for c, v in doc.items()
                          if isinstance(v, dict) and GRID.match(str(v.get("grid", "")))}
        except (OSError, ValueError, AttributeError):
            pass

    @staticmethod
    def lines(src):
        if src is None:
            return []
        lk = getattr(src, "lock", None)
        if isinstance(getattr(src, "lines", None), collections.deque) and lk is not None:
            if hasattr(src, "refresh"):
                src.since(1 << 62)  # reads anything new in the log
            with lk:
                return list(src.lines)
        return src.since(0).get("lines", [])

    @property
    def me(self):
        return self._me if self._me is not None else station_id()

    def learn(self, call, grid, t):
        old = self.grids.get(call)
        if old and (t or "") < (old.get("time") or ""):
            return  # an older frame: keep the newer grid
        if not old or old["grid"] != grid:
            self.dirty = True
        self.grids[call] = {"grid": grid, "time": t}

    def read_all(self):
        """New heartbeat and CQ frames with grids from ALL.TXT."""
        try:
            st = os.stat(self.all_path)
        except OSError:
            return
        if self.all_inode != st.st_ino or (self.all_pos or 0) > st.st_size:
            self.all_inode, self.all_pos = st.st_ino, max(st.st_size - self.ALL_TAIL, 0)
        if self.all_pos == st.st_size:
            return
        with open(self.all_path, "rb") as fh:
            fh.seek(self.all_pos)
            data = fh.read()
        cut = data.rfind(b"\n") + 1
        self.all_pos += cut
        for raw in data[:cut].decode("utf-8", "replace").split("\n"):
            m = JS8_ALL_LINE.match(raw)
            cg = m and js8_grid(m[3])
            if cg:
                t = iso_utc(m[1])
                self.learn(cg[0], cg[1], t)
                self.heard.setdefault(cg[0], []).append({"time": t, "snr": int(m[2])})
                del self.heard[cg[0]][:-50]

    def save(self):
        if not self.dirty:
            return
        self.dirty = False
        try:
            os.makedirs(os.path.dirname(self.grids_path), exist_ok=True)
            tmp = self.grids_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.grids, fh, sort_keys=True)
            os.replace(tmp, self.grids_path)
        except OSError as e:
            log("can't save grids to %s: %s" % (self.grids_path, e))

    def snapshot(self, hours=24.0):
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock() - hours * 3600))
        out, nogrid = {}, set()
        me_call, me_grid = self.me     # once, so every distance uses the same grid

        def add(mode, call, grid, t, snr, freq=None, dbm=None):
            if not t or t < cutoff:
                return
            src, region = "heard", None
            if not grid:
                # never heard with a grid: the callsign database, if it knows
                found = self.book.lookup(call) if self.book else None
                if not found:
                    nogrid.add((mode, call))
                    return
                grid, src, region = found["grid"], found["prec"], found.get("region")
            k = (mode, call)
            s = out.get(k)
            if s is None:
                ll = grid_latlon(grid)
                s = out[k] = {"call": call, "mode": mode, "grid": grid, "lat": round(ll[0], 4),
                              "lon": round(ll[1], 4),
                              "km": grid_km(me_grid, grid) if src != "country" else None,
                              "snr": snr, "last": t, "last_snr": snr, "freq": freq, "dbm": dbm,
                              "src": src, "region": region}
            if snr is not None and (s["snr"] is None or snr > s["snr"]):
                s["snr"] = snr
            if t >= s["last"]:
                s["last"], s["last_snr"] = t, snr
                if freq is not None:
                    s["freq"] = freq
                if dbm is not None:
                    s["dbm"] = dbm
                if grid != s["grid"] and src == "heard" == s["src"]:  # moved: plot it where it is now
                    ll = grid_latlon(grid)
                    s.update(grid=grid, lat=round(ll[0], 4), lon=round(ll[1], 4),
                             km=grid_km(me_grid, grid))

        with self.lock:
            self.read_all()
            js8 = self.lines(self.js8)
            for ln in js8:
                cg = js8_grid(ln.get("text"))
                if cg:
                    self.learn(cg[0], cg[1], iso_utc(ln.get("time")))
            wspr = self.wspr() if self.wspr else None
            spots = self.lines(wspr)
            for sp in spots:
                if sp.get("grid") and sp.get("call"):
                    self.learn(sp["call"], sp["grid"], sp.get("time"))
            self.save()
            grids = self.grids
            for call, frames in self.heard.items():
                for f in frames:
                    add("js8", call, grids[call]["grid"], f["time"], f["snr"])
            for ln in js8:
                call = ln.get("from")
                t = iso_utc(ln.get("time"))
                if not call or not CALLSIGN.match(call):
                    continue
                g = grids.get(call)
                add("js8", call, g and g["grid"], t, ln.get("snr"), ln.get("freq"))
            for sp in spots:
                call = sp.get("call")
                g = sp.get("grid") or (grids.get(call) or {}).get("grid")
                add("wspr", call, g, sp.get("time"), sp.get("snr"), sp.get("freq"), sp.get("dbm"))
        stations = sorted(out.values(), key=lambda s: s["last"], reverse=True)
        ll = grid_latlon(me_grid)
        me = {"call": me_call, "grid": me_grid, "lat": ll[0], "lon": ll[1]} if ll else None
        return {"me": me, "hours": hours, "stations": stations,
                "no_grid": {m: sum(1 for x in nogrid if x[0] == m and x not in out)
                            for m in ("js8", "wspr")}}


def serve_stations(h):
    srv = h.server
    if getattr(srv, "stations", None) is None:
        srv.stations = StationMap(js8=getattr(srv, "js8", None), wspr=lambda: srv.rx.wspr)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query)
    try:
        hours = float(q.get("hours", ["24"])[0])
        if not 0 < hours <= 24 * 30:
            raise ValueError
    except ValueError:
        return h.send(400, {"error": "hours must be a number from 0 to 720"})
    doc = srv.stations.snapshot(hours)
    doc["decoder"] = srv.rx.s.decoder
    return h.send(200, doc)


# The browser UI: $RXD_WEB, where install.py puts it (beside this file, which
# bin/rxd links to), or clients/web/ in a checkout. Read on every request so a
# reinstall needs no restart.
WEB_PATHS = (os.environ.get("RXD_WEB", ""), os.path.join(HERE, "web", "index.html"),
             os.path.join(os.path.dirname(HERE), "clients", "web", "index.html"))


def web_page():
    for path in WEB_PATHS:
        if path and os.path.isfile(path):
            with open(path, "rb") as fh:
                return fh.read()
    return None


API_PREFIX = "/api/v%d/" % API_VERSION


def route(path):
    """The handler's name for a request path: /api/v1/X is /api/X, and so is
    the old unversioned /api/X, kept as an alias; /api/v1/tiles/... is
    /tiles/.... None for another API version."""
    if path.startswith(API_PREFIX):
        rest = path[len(API_PREFIX) - 1:]
        return rest if rest.startswith("/tiles/") else "/api" + rest
    if re.match(r"^/api/v[0-9]+/", path):
        return None
    return path


class Api(BaseHTTPRequestHandler):
    server_version = "rxd/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def send(self, code, doc):
        body = (json.dumps(doc) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def no_version(self):
        return self.send(404, {"error": "this rxd speaks API version %d (%s)"
                                        % (API_VERSION, API_PREFIX), "api_version": API_VERSION})

    def do_GET(self):
        path = route(self.path.split("?", 1)[0])
        if path is None:
            return self.no_version()
        if path == "/api/status":
            return self.send(200, self.server.rx.status())
        if path == "/api/spectrum":
            spec = self.server.rx.spectrum
            return self.send(200, spec) if spec else self.send(503, {"error": "no spectrum yet"})
        if path == "/api/profiles":
            try:
                return self.send(200, list_profiles())
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                return self.send(503, {"error": "can't list profiles: %s" % e})
        if path == "/api/js8":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                after = int(q.get("after", ["0"])[0])
            except ValueError:
                return self.send(400, {"error": "after must be a number"})
            return self.send(200, self.server.js8.since(after))
        if path == "/api/wspr":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                after = int(q.get("after", ["0"])[0])
            except ValueError:
                return self.send(400, {"error": "after must be a number"})
            wspr = self.server.rx.wspr
            if wspr is None:
                return self.send(200, {"seq": 0, "lines": [], "decoder": self.server.rx.s.decoder})
            return self.send(200, wspr.since(after))
        if path == "/api/audio":
            return self.audio()
        if path in ("/api/find", "/api/find/track", "/api/find/export"):
            return self.find_get(path)
        if path == "/api/bands":
            return self.bands_get()
        if path.startswith("/tiles/"):
            return serve_tile(self, path)
        if path == "/api/maps":
            return self.maps_get()
        if path == "/api/stations":
            return serve_stations(self)
        if path in ("/", "/index.html"):
            page = web_page()
            if page is None:
                return self.send(404, {"error": "no web UI at " + ", ".join(p for p in WEB_PATHS if p)})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
            return
        self.send(404, {"error": "not found"})

    def audio(self):
        rx = self.server.rx
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            rate = int(q.get("rate", ["24000"])[0])
        except ValueError:
            rate = 0
        if rate not in rx.STREAM_RATES:
            return self.send(400, {"error": "rate must be one of %s" % (rx.STREAM_RATES,)})
        chunks = rx.listen(rate)
        # A client that stops reading without closing (a phone off the Wi-Fi)
        # would block the write forever and hold a listener slot: give up.
        self.connection.settimeout(10)
        if chunks is None:
            return self.send(429, {"error": "%d clients are already listening" % rx.MAX_LISTENERS})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("X-Audio-Rate", str(rate))
            self.send_header("X-Audio-Format", "s16le; channels=1")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Expose-Headers", "X-Audio-Rate")
            self.end_headers()
            # HTTP/1.0: the stream simply runs until either side closes it.
            while not rx.stop.is_set():
                try:
                    data = chunks.get(timeout=5)
                except queue.Empty:
                    continue
                self.wfile.write(data)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            rx.unlisten(chunks)

    def do_POST(self):
        path = route(self.path.split("?", 1)[0])
        if path is None:
            return self.no_version()
        if path == "/api/profile":
            return self.switch()
        if path == "/api/switch":
            return self.switch_confirm()
        if path == "/api/bands":
            return self.bands_post()
        if path == "/api/find":
            return self.find_post()
        if path == "/api/maps":
            return self.maps_post()
        if path != "/api/tune":
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            doc = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(doc, dict):
                raise ValueError("body must be a JSON object")
            unknown = set(doc) - {"freq", "mode", "bandwidth", "gain_db", "volume", "squelch",
                                  "wspr_report", "gain_auto", "hd_program", "hd_enabled",
                                  "view"} - \
                {"audio_" + k for k in AUDIO_KEYS}
            if unknown:
                raise ValueError("unknown field(s): " + ", ".join(sorted(unknown)))
            self.server.rx.s.update(**doc)
        except (ValueError, TypeError, AttributeError) as e:
            return self.send(400, {"error": str(e)})
        if self.server.rx.bands is not None and (doc.get("freq") is not None or doc.get("mode")):
            self.server.rx.bands.hand_tuned()
        self.send(200, self.server.rx.status())

    def body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def switch(self):
        try:
            doc = self.body()
            name = doc.get("name") if isinstance(doc, dict) else None
            if not isinstance(name, str):
                raise ValueError('body must be {"name": PROFILE}')
            unknown = set(doc) - {"name", "switch"}
            if unknown:
                raise ValueError("unknown field(s): " + ", ".join(sorted(unknown)))
            rows = list_profiles()["profiles"]
            row = next((p for p in rows if p["name"] == name), None)
            if row is None:
                raise ValueError("no profile '%s' (have: %s)" % (
                    name, ", ".join(p["name"] for p in rows)))
            confirm = doc.get("switch")
            if confirm is not None and confirm not in station_conf.POSITIONS:
                raise ValueError('switch must be "upconvert" or "bypass"')
        except (ValueError, TypeError) as e:
            return self.send(400, {"error": str(e)})
        except (OSError, subprocess.SubprocessError) as e:
            return self.send(503, {"error": "can't list profiles: %s" % e})
        # A profile on the other side of a switch only a person can flip: the
        # person flips it and says so ("switch"), or rxd doesn't switch, since
        # it would hear nothing there.
        pos, needs = switch_position(), station_conf.side(row.get("upconvert"))
        if pos is not None and name != self.server.rx.s.name:
            if confirm is None and pos != needs:
                return self.send(409, {
                    "error": "%s needs the %s on %s, and it's %s. Flip the switch, then send "
                             '"switch": "%s" to confirm it.' % (
                                 name, upconverter_name(), station_conf.side_word(needs),
                                 "on " + station_conf.side_word(pos) if pos != "unknown"
                                 else "not confirmed", needs),
                    "needs": needs, "position": pos})
            if confirm is not None and confirm != needs:
                return self.send(400, {"error": 'switch must be "%s": %s needs the %s on %s' % (
                    needs, name, upconverter_name(), station_conf.side_word(needs))})
            if confirm is not None:
                try:
                    station_conf.confirm_switch(confirm)
                except OSError as e:
                    return self.send(503, {"error": "can't keep the switch's position: %s" % e})
                log("the %s's switch confirmed on %s, for %s" % (
                    upconverter_name(), station_conf.side_word(confirm), name))
        # The profile already running, tuned away from by hand: back to its own
        # tuning, live. `radio NAME` would change nothing (it keeps live tuning
        # on purpose), and a restart isn't needed.
        rx = self.server.rx
        if name == rx.s.name:
            try:
                rx.s.update(freq=row["freq"], mode=row["mode"], bandwidth=row.get("bandwidth"))
            except (ValueError, TypeError) as e:
                return self.send(400, {"error": str(e)})
            log("back on %s's own tuning for an HTTP client" % name)
            if rx.bands is not None:
                rx.bands.manual_pick(name)
            return self.send(200, dict(rx.status(), retuned=name))
        try:
            spawn_switch(name)
        except OSError as e:
            return self.send(503, {"error": "can't run radio: %s" % e})
        log("switching to %s for an HTTP client" % name)
        if self.server.rx.bands is not None:
            self.server.rx.bands.manual_pick(name)
        self.send(202, {"switching": name})

    def switch_confirm(self):
        """POST /api/switch {"position": "upconvert" | "bypass"}: a person says
        which way the upconverter's switch is."""
        try:
            doc = self.body()
            if not isinstance(doc, dict) or set(doc) != {"position"}:
                raise ValueError('body must be {"position": "upconvert" or "bypass"}')
            if doc["position"] not in station_conf.POSITIONS:
                raise ValueError('position must be "upconvert" or "bypass"')
        except (ValueError, TypeError) as e:
            return self.send(400, {"error": str(e)})
        if switch_position() is None:
            return self.send(409, {"error": "this station's upconverter has no switch to confirm"
                                            if station().upconverter else
                                            "this station has no upconverter (station.json)"})
        try:
            station_conf.confirm_switch(doc["position"])
        except OSError as e:
            return self.send(503, {"error": "can't keep the switch's position: %s" % e})
        log("the %s's switch confirmed on %s" % (upconverter_name(),
                                                  station_conf.side_word(doc["position"])))
        if self.server.rx.bands is not None:
            self.server.rx.bands.wake.set()
        self.send(200, self.server.rx.status())

    def small_body(self, known):
        """The JSON object in the body, with no fields but known. ValueError
        for anything else, or a body no request of ours could need."""
        n = int(self.headers.get("Content-Length", 0))
        if not 0 <= n <= 65536:
            raise ValueError("the body is too long")
        doc = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(doc, dict):
            raise ValueError("body must be a JSON object")
        unknown = set(doc) - set(known)
        if unknown:
            raise ValueError("unknown field(s): " + ", ".join(sorted(unknown)))
        return doc

    # the search for a transmitter (find.py)
    def find_get(self, path):
        f = self.server.rx.find
        if f is None:
            return self.send(503, {"error": "Find isn't running in this rxd"})
        if path == "/api/find":
            return self.send(200, f.status())
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if path == "/api/find/track":
            try:
                after = int(q.get("after", ["0"])[0])
            except ValueError:
                return self.send(400, {"error": "after must be a number"})
            return self.send(200, f.track(after))
        kind = q.get("format", ["geojson"])[0]
        if kind not in ("geojson", "gpx"):
            return self.send(400, {"error": "format must be geojson or gpx"})
        try:
            ctype, name, text = f.export(kind)
        except find_mod.Conflict as e:
            return self.send(409, {"error": str(e)})
        body = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def find_post(self):
        f = self.server.rx.find
        if f is None:
            return self.send(503, {"error": "Find isn't running in this rxd"})
        try:
            f.act(self.small_body(("action",)).get("action"))
        except find_mod.Conflict as e:
            return self.send(409, {"error": str(e)})
        except (ValueError, TypeError) as e:
            return self.send(400, {"error": str(e)})
        except OSError as e:
            return self.send(503, {"error": "can't save the search: %s" % e})
        self.send(200, f.status())

    # map layers kept here (maps.py)
    NO_MAPS = {"error": "this rxd keeps no maps"}

    def maps_get(self):
        m = getattr(self.server, "maps", None)
        return self.send(200, m.status()) if m is not None else self.send(503, self.NO_MAPS)

    def maps_post(self):
        m = getattr(self.server, "maps", None)
        if m is None:
            return self.send(503, self.NO_MAPS)
        try:
            doc = self.small_body(("action", "name", "center", "km", "height_km", "layers",
                                   "estimate", "keep", "bbox", "zoom"))
            action, code = doc.get("action"), 200
            estimate = doc.get("estimate", False)
            fields = {"preload": {"name", "center", "km", "height_km", "layers", "estimate"},
                      "cancel": {"keep"}, "delete": {"name"}, "overview": {"bbox", "zoom"}}
            if not isinstance(action, str) or action not in fields:
                raise ValueError("action must be preload, cancel, delete or overview")
            extra = set(doc) - fields[action] - {"action"}
            if extra:
                raise ValueError("%s takes no %s" % (action, ", ".join(sorted(extra))))
            if not isinstance(estimate, bool):
                raise ValueError("estimate must be true or false")
            if action == "preload" and estimate:
                return self.send(200, {"estimate": m.estimate(doc)})
            if action == "overview":
                return self.send(200, {"overview": m.overview(doc)})
            if action == "preload":
                m.preload(doc)
                code = 202
            elif action == "cancel":
                m.cancel(doc.get("keep", False))
            else:
                m.delete(doc.get("name"))
        except maps_mod.Conflict as e:
            return self.send(409, {"error": str(e)})
        except (ValueError, TypeError) as e:
            return self.send(400, {"error": str(e)})
        except OSError as e:
            return self.send(503, {"error": "can't keep maps here: %s" % e})
        self.send(code, m.status())

    # the band plan (BandPlanner)
    def bands_get(self):
        bp = self.server.rx.bands
        if bp is None:
            return self.send(503, {"error": "no band plan: this rxd isn't on the radio "
                                            "(or it's on the fallback dongle, or RXD_BANDS=off)"})
        return self.send(200, bp.describe())

    def bands_post(self):
        bp = self.server.rx.bands
        if bp is None:
            return self.send(503, {"error": "no band plan: this rxd isn't on the radio "
                                            "(or it's on the fallback dongle, or RXD_BANDS=off)"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            doc = json.loads(self.rfile.read(n) or b"{}")
            return self.send(200, bp.configure(doc))
        except NeedsFlip as e:
            return self.send(e.code, e.doc)
        except (ValueError, TypeError) as e:
            return self.send(400, {"error": str(e)})


# ---------------------------------------------------------------------- main

def make_wspr(settings):
    if not os.path.isfile(WSPRD):
        log("no wsprd at %s (sudo apt install wsjtx): WSPR won't decode" % WSPRD)
    # Always a reporter: it reports only while there's a call and a grid,
    # read at each slot, so a GPS fix or an edited station file takes effect
    # without a restart.
    return WsprDecoder(settings, reporter=WsprNet(ident=station_id))


def hostport(text, default_port):
    host, _, port = text.rpartition(":")
    return (host or "127.0.0.1", int(port or default_port))


def parse_args(argv=None):
    ap = argparse.ArgumentParser(prog="rxd", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version="rxd " + VERSION)
    ap.add_argument("profile")
    ap.add_argument("--iq", help="cu8 file, - for stdin, synth, or synth:walk or synth:drive with "
                         ",seed=N and ,pace=N (default: the dongle)")
    ap.add_argument("--iq-center", type=float,
                    help="tuner frequency the IQ file was recorded at")
    ap.add_argument("--audio", default="pulse",
                    help="pulse, pulse:SINK, stdout or null (default: the profile's sink)")
    # From the environment by default, so the systemd unit's EnvironmentFile
    # (/etc/rxd/rxd.env) can open HTTP to the LAN without editing the unit.
    ap.add_argument("--http", default=os.environ.get("RXD_HTTP", "127.0.0.1:8073"),
                    help="HOST:PORT, or off (default $RXD_HTTP or 127.0.0.1:8073)")
    return ap.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    p, path = load_profile(a.profile)
    try:
        settings = Settings(p, os.path.basename(path)[:-5])
    except ValueError as e:
        sys.exit("rxd: " + str(e))
    snap = settings.snapshot()

    walk = None
    if a.iq and a.iq.startswith("synth:"):
        # on the dial, where the mode hears it
        tone = {"USB": 1500, "LSB": -1500}.get(snap["mode"], 0)
        try:
            src = walk = simwalk.SimWalk(snap["dial"] + snap["upconverter"] + tone, log=log,
                                         **simwalk.parse(a.iq))
        except ValueError as e:
            sys.exit("rxd: --iq: %s" % e)
    elif a.iq == "synth":
        src = SynthSource(snap["dial"] + snap["upconverter"] + 1500)
    elif a.iq:
        src = FileSource(a.iq, a.iq_center)
    else:
        st = station()
        # A profile that names a dongle of its own gets that one or nothing.
        src = RtlSource(settings.serial, st.fallback_serial if settings.serial == st.serial else "")
        if src.fallback:
            use_fallback()
            settings.apply_profile(p)   # again, without the upconverter

    if a.audio == "stdout":
        sink = StdoutSink()
    elif a.audio == "null":
        sink = NullSink()
    elif a.audio.startswith("pulse"):
        sink = PulseSink(a.audio.partition(":")[2] or settings.sink)
    else:
        sys.exit("rxd: --audio must be pulse, pulse:SINK, stdout or null")

    rx = Receiver(settings, src, sink)
    if settings.decoder == "wspr":
        rx.wspr = make_wspr(settings)
    try:
        if settings.decoder == "js8":
            rx.js8dec = make_js8(settings, p)
    except ValueError as e:
        sys.exit("rxd: " + str(e))
    if walk is not None:
        location().attach(walk.gps)
    else:
        start_gps()
    if not all(station_id()):
        log("no station identity: " + station_missing())
    rx.start()
    servers = []
    if a.http != "off":
        hs = ThreadingHTTPServer(hostport(a.http, 8073), Api)
        hs.daemon_threads = True
        hs.rx = rx
        hs.js8 = Js8Feed(rx.js8dec.directed_path if rx.js8dec is not None else None)
        hs.maps = maps_mod.Maps(default=lambda: default_layer(getattr(hs, "tile_root", None)),
                                busy=rx.searching, log=log)
        servers.append(hs)
        rx.bands = make_bands(rx, hs.js8)
    # a simulated search never takes the place of a real one
    rx.find = find_mod.Finder(rx, location(), log=log,
                              top=find_mod.search_dir() + "-synth" if walk is not None else None,
                              synced=lambda: clock_status().get("synced") is not False)
    rx.find.recover()       # a search the battery or a crash cut short
    rx.find.start()
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    def reload(*_):
        try:
            settings.apply_profile(load_profile(path)[0])
            log("reloaded %s" % path)
        except (OSError, ValueError, KeyError) as e:
            log("reload failed: %s" % e)

    signal.signal(signal.SIGHUP, reload)
    signal.signal(signal.SIGTERM, lambda *_: rx.stop.set())
    st = rx.status()
    log("%s %.4f MHz %s, tuner %.4f MHz, http %s"
        % (os.path.basename(path), st["freq"] / 1e6, st["mode"],
           (st["tuner_hz"] or 0) / 1e6, a.http))
    try:
        while not rx.stop.wait(0.5):
            pass
    except KeyboardInterrupt:
        rx.stop.set()
    for srv in servers:
        srv.shutdown()
        srv.maps.close()
    rx.find.close()
    rx.close()
    src.close()
    sink.close()
    return 1 if rx.error else 0


if __name__ == "__main__":
    sys.exit(main())
