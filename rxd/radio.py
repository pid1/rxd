#!/usr/bin/env python3
"""radio: switchable, resumable receiver profiles for rxd.

  radio                list profiles; * marks the active one. The weather,
                       GMRS/FRS and CB channels take a line per group.
  radio --all          the same, every channel on its own line
  radio NAME           switch to NAME. rxd, the receiver, restarts on NAME; on
                       a JS8 or WSPR profile it decodes that mode itself.
                       The profile being left is saved first, so coming back
                       to it resumes where it was. NAME when it is already up
                       changes nothing.
  radio off            save the active profile and stop rxd
  radio resume         bring the active profile back up (run it at login)
  radio save [NAME]    save rxd's current tuning as NAME (default: active)
  radio reset NAME     forget your saved state for NAME; back to its default
  radio show NAME      print a profile as JSON
  radio find           Find: how the search for a transmitter is going. Also
                       radio find start, stop, resume, discard, and
                       radio find export FILE.gpx (or FILE.geojson)
  radio maps           the map areas kept on this machine. Also
                       radio maps add NAME --center LAT,LON --miles N
                         [--layers street,terrain,satellite] [--estimate]
                       and radio maps remove NAME
  radio help           this text
  radio CMD ARGS...    run radio-CMD ARGS... when CMD is not a profile and a
                       radio-CMD is on PATH: how a machine adds commands of its
                       own (rx adds 'radio mesh' this way)

  --no-focus           passed on to a radio-CMD (it may open a window and
                       focus it otherwise)

Tab completes profile names (share/bash-completion/completions/radio).

Every amateur band has a JS8 and a WSPR profile on its standard dial:
js8-160m ... js8-2m and wspr-2190m ... wspr-2m. On 40 m they keep their old
names, js8 and wspr (js8-40m and wspr-40m mean the same). With an
upconverter that has a switch (a Ham It Up), 6 m and 2 m need it on BYPASS.

Channels: NOAA weather wx1 ... wx7 (wx1 is noaa), GMRS/FRS gmrs1 ... gmrs22
(NFM) and CB cb1 ... cb40 (AM; cb9 emergency, cb19 highway). CB is below
30 MHz, so through an upconverter it needs UPCONVERT.

Such a switch only a person can flip, so radio asks: switching to a profile
on the other side from the one last confirmed (or with none confirmed since
the machine started) says which way to flip it and waits for a yes, which
confirms the new position. Without a terminal to ask at, it doesn't switch.
rxd's band plan (Auto in its Digital view) picks among them by band
conditions, time of day and what it has heard.

The station file (/etc/rxd/station.json, or $RXD_STATION; see
docs/station.md) says which RTL-SDR to open, the upconverter, the audio
sink, and any profiles of this station's own (local repeaters, broadcast
stations). Without one, radio uses the first RTL-SDR, no upconverter and the
default sink.

A profile is tuning only: the dial frequency, offset mode, demodulator and
its settings, audio sink, the RTL-SDR's settings, and what rxd decodes
("decoder": "js8" or "wspr"). A WSPR profile also says whether rxd reports
its spots to WSPRnet ("wspr_report", on by default). No profile carries the
speaker's volume: rxd starts with its speaker muted every time, and the
audio is for the browser or rxd-tui listening over the network (that
stream, and both decoders, take the audio before the volume).
The defaults below are starting points; saved state lives in
~/.config/rxd/radio/ and wins.

rxd (systemd user unit rxd@NAME) reads only ~/.config/rxd/radio/NAME.json, so
the merged profile is written there before it starts. Its HTTP status on
127.0.0.1:8073 is where the tuning is saved from. One rxd runs at a time: it
holds the dongle. Edit NAME.json while it plays and
'systemctl --user kill -s HUP rxd@NAME' makes it re-read the file.
"""
import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import station as station_conf  # noqa: E402

HOME = os.path.expanduser("~")
STATE = os.path.join(HOME, ".config", "rxd", "radio")
ACTIVE = os.path.join(STATE, "active")

# rxd's HTTP control port; module-level so the tests can point it elsewhere.
RXD_URL = "http://127.0.0.1:8073"
RXD_START_SECS = 15

# This station's hardware (docs/station.md); generic when there is no file.
STATION = station_conf.load()
for _p in STATION.problems:
    print("radio: station: " + _p, file=sys.stderr)


def rtl(gain):
    # gain is an index into the tuner's gain table, not dB. On the R820T:
    # 4 = 3.7 dB, 10 = 16.6 dB, 20 = 37.2 dB. A saved gain_db wins over it.
    # No serial: rxd opens the first RTL-SDR it finds.
    out = {"gain": gain, "biasT": False, "ppm": 0}
    if STATION.serial:
        out = dict({"serial": STATION.serial}, **out)
    return out


def speaker(p):
    """p with the station's audio sink, when it names one (otherwise rxd
    plays to the default sink)."""
    if STATION.sink and "sink" not in p:
        p = dict(p)
        keys = list(p)
        at = keys.index("rtl") if "rtl" in keys else len(keys)
        p = dict(list(p.items())[:at] + [("sink", STATION.sink)] + list(p.items())[at:])
    return p


# USB as set by hand for JS8 on 2026-11-04.
USB_JS8 = {"bandwidth": 3000.0, "agcAttack": 47.916229248046875,
           "agcDecay": 4.896891117095947}
NFM = {"bandwidth": 12500.0}
WFM = {"bandwidth": 150000.0}
AM = {"bandwidth": 10000.0}


def js8(desc, dial):
    # rxd decodes each slot itself, from the audio before the volume; the
    # browser and rxd-tui can listen too.
    return speaker({"description": desc, "frequency": float(dial), "offset": "auto",
                    "demod": "USB", "demod_settings": USB_JS8,
                    "rtl": rtl(4), "decoder": "js8"})


def wspr(desc, dial):
    # rxd records each two-minute slot and decodes it with wsprd; the
    # browser and rxd-tui can listen.
    return speaker({"description": desc, "frequency": dial, "offset": "auto",
                    "demod": "USB", "demod_settings": {"bandwidth": 2800.0},
                    "rtl": rtl(4),
                    "decoder": "wspr", "wspr_report": True})


def vhf(desc, hz, demod="FM", settings=NFM, gain=20):
    return speaker({"description": desc, "frequency": hz,
                    "offset": "auto", "demod": demod, "demod_settings": settings,
                    "rtl": rtl(gain)})


def station_profile(p):
    """One of the station file's own profiles, filled out like the built-in
    ones: offset auto, the station's dongle and sink."""
    out = speaker(dict({"offset": "auto"}, **p))
    out.pop("volume", None)  # rxd starts its speaker muted; see capture()
    out["rtl"] = dict(rtl(20), **(p.get("rtl") or {}))
    return out


# Amateur bands, ITU Region 2 edges in Hz, lowest first: what band a
# frequency is in, for `radio --json` and rxd's band plan.
BANDS = (("2190m", 135700, 137800), ("630m", 472000, 479000),
         ("160m", 1800000, 2000000), ("80m", 3500000, 4000000),
         ("60m", 5250000, 5450000), ("40m", 7000000, 7300000),
         ("30m", 10100000, 10150000), ("20m", 14000000, 14350000),
         ("17m", 18068000, 18168000), ("15m", 21000000, 21450000),
         ("12m", 24890000, 24990000), ("10m", 28000000, 29700000),
         ("6m", 50000000, 54000000), ("2m", 144000000, 148000000),
         ("1.25m", 222000000, 225000000), ("70cm", 420000000, 450000000))

# Standard dial frequencies (USB), checked 2026-11-06. JS8: JS8Call's default
# list (JS8Call-improved 3.0.3, JS8_Main/FrequencyList.cpp; the original
# JS8Call 2.2 had 1842 kHz on 160 m and nothing on 60 m). WSPR: WSJT-X's
# default list (models/FrequencyList.cpp), which has no 60 m; 5364.7 kHz is
# where WSPRnet's 60 m spots are (wspr.live, 552,000 a week there against
# 190,000 on the older 5287.2).
JS8_DIALS = (("160m", 1843500), ("80m", 3578000), ("60m", 5363000), ("40m", 7078000),
             ("30m", 10130000), ("20m", 14078000), ("17m", 18104000), ("15m", 21078000),
             ("12m", 24922000), ("10m", 28078000), ("6m", 50318000), ("2m", 144178000))
WSPR_DIALS = (("2190m", 136000), ("630m", 474200), ("160m", 1836600), ("80m", 3568600),
              ("60m", 5364700), ("40m", 7038600), ("30m", 10138700), ("20m", 14095600),
              ("17m", 18104600), ("15m", 21094600), ("12m", 24924600), ("10m", 28124600),
              ("6m", 50293000), ("2m", 144489000))
# 40 m keeps the names it always had; js8-40m and wspr-40m are aliases.
BAND_NAMES = {("js8", "40m"): "js8", ("wspr", "40m"): "wspr"}


def band_profile_name(mode, band):
    return BAND_NAMES.get((mode, band), "%s-%s" % (mode, band))


ALIASES = {"%s-40m" % m: n for (m, _), n in BAND_NAMES.items()}


def band_of(hz):
    """The amateur band hz is in ("20m"), or None."""
    for name, lo, hi in BANDS:
        if lo <= hz <= hi:
            return name
    return None


def band_label(band):
    return band[:-1] + " m" if band.endswith("m") and not band.endswith("cm") else band


def band_profiles():
    """The band plan's profiles, one per mode and band: {name: profile}."""
    out = {}
    for mode, dials, make, title in (("js8", JS8_DIALS, js8, "JS8"),
                                     ("wspr", WSPR_DIALS, wspr, "WSPR")):
        for band, dial in dials:
            out[band_profile_name(mode, band)] = make(
                "%s, %s" % (title, band_label(band)), float(dial))
    return out


BAND_PLAN = band_profiles()

# NOAA Weather Radio's seven US channels, WX1 to WX7 (NFM, 12.5 kHz). WX1 keeps
# the name it always had, noaa; wx1 is an alias.
WX_CHANNELS = (162550000, 162400000, 162475000, 162425000, 162450000, 162500000,
               162525000)
# GMRS and FRS share channels 1-22 (FCC Part 95): 1-7 at 462.5625-462.7125 MHz,
# 8-14 (FRS only) at 467.5625-467.7125, 15-22 at 462.5500-462.7250. NFM.
GMRS_CHANNELS = tuple(462562500 + 25000 * i for i in range(7)) + \
    tuple(467562500 + 25000 * i for i in range(7)) + \
    tuple(462550000 + 25000 * i for i in range(8))
# CB's 40 channels (AM, 10 kHz), on the irregular plan: the gaps at 3/4, 7/8,
# 11/12, 15/16 and 19/20 were radio-control channels, and 23 sits above 24 and 25.
CB_CHANNELS = (26965000, 26975000, 26985000, 27005000, 27015000, 27025000, 27035000,
               27055000, 27065000, 27075000, 27085000, 27105000, 27115000, 27125000,
               27135000, 27155000, 27165000, 27175000, 27185000, 27205000, 27215000,
               27225000, 27255000, 27235000, 27245000) + \
    tuple(27265000 + 10000 * i for i in range(15))
CB_NOTES = {9: "emergency", 19: "highway"}


def channel_profiles():
    """Weather, GMRS/FRS and CB channels: {name: profile}."""
    out = {}
    for i, hz in enumerate(WX_CHANNELS[1:], 2):
        out["wx%d" % i] = vhf("NOAA weather WX%d" % i, float(hz))
    for i, hz in enumerate(GMRS_CHANNELS, 1):
        out["gmrs%d" % i] = vhf(("FRS %d" if 8 <= i <= 14 else "GMRS/FRS %d") % i, float(hz))
    for i, hz in enumerate(CB_CHANNELS, 1):
        note = CB_NOTES.get(i)
        out["cb%d" % i] = vhf("CB %d%s" % (i, " (%s)" % note if note else ""),
                              float(hz), demod="AM", settings=AM)
    return out


CHANNELS = channel_profiles()

# Built in: the band plan, the calling frequencies every station shares and the
# weather, GMRS/FRS and CB channels. Local repeaters and broadcast stations
# come from the station file.
PROFILES = {
    "ghostnet": js8("JS8 GhostNet, 40 m", 7107000),
    **BAND_PLAN,
    "vhf":      vhf("2 m calling", 146520000.0),
    "uhf":      vhf("70 cm calling", 446000000.0),
    "noaa":     vhf("NOAA weather WX1", float(WX_CHANNELS[0])),
    **CHANNELS,
    **{n: station_profile(p) for n, p in STATION.profiles.items()},
}
ALIASES["wx1"] = "noaa"
# Profiles that are a frequency: the CB, GMRS/FRS and weather channels, the
# station file's own stations, and the JS8 and WSPR bands (which decode nothing
# anywhere else). They keep their frequency and mode whatever was tuned while
# they ran; other settings (gain, squelch, audio) are saved as any profile's
# are, while on it. vhf, uhf and profiles saved by hand go where they're tuned.
FIXED = frozenset(n for n in PROFILES if n not in ("vhf", "uhf") or n in STATION.profiles)
JS8_REACH = 20e3   # a JS8 net a little off the band's usual dial is still that band

# Where each built-in profile is listed (`radio --json`'s "group", the
# browser's Listen view).
GROUP_OF = {"vhf": "Ham calling", "uhf": "Ham calling", "noaa": "Weather",
            **{n: "Weather" for n in CHANNELS if n.startswith("wx")},
            **{n: "GMRS and FRS" for n in CHANNELS if n.startswith("gmrs")},
            **{n: "CB" for n in CHANNELS if n.startswith("cb")}}
# The groups the plain `radio` list folds into one line each (a member that is
# active or saved still gets its own): runs of channels, not stations.
FOLDED = ("Weather", "GMRS and FRS", "CB")


def group(name, p):
    """The group a profile is listed under: "Favorites" for the station file's
    own, the built-in groups above, "JS8" or "WSPR" by decoder, and for one
    saved under a new name, by its mode ("Broadcast FM", "AM") or "Favorites"."""
    if name in STATION.profiles:
        return "Favorites"
    if name in GROUP_OF:
        return GROUP_OF[name]
    dec = p.get("decoder")
    if dec:
        return {"js8": "JS8", "wspr": "WSPR"}.get(dec, dec.upper())
    return {"WFM": "Broadcast FM", "AM": "AM"}.get(p.get("demod"), "Favorites")


def say(msg, kind=None):
    print("radio: " + msg, file=sys.stderr)
    # From dmenu or a launcher there is no terminal; surface what matters.
    if kind and os.environ.get("DISPLAY") and shutil.which("i3-nagbar"):
        subprocess.Popen(["i3-nagbar", "-t", kind, "-m", "radio: " + msg],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)


def die(msg):
    say(msg, "error")
    sys.exit(1)


# ------------------------------------------------------------------ files

def dump(path, doc):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=4)
    os.replace(tmp, path)


# --------------------------------------------------------------- profiles

def known():
    saved = []
    if os.path.isdir(STATE):
        saved = sorted(f[:-5] for f in os.listdir(STATE) if f.endswith(".json"))
    return list(PROFILES) + [n for n in saved if n not in PROFILES]


def profile(name):
    p = copy.deepcopy(PROFILES.get(name, {}))
    path = os.path.join(STATE, name + ".json")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            p.update(json.load(fh))
    p.pop("volume", None)  # rxd starts its speaker muted; see capture()
    if not p:
        die("no profile '%s' (have: %s)" % (name, ", ".join(known())))
    if name in FIXED and not on_channel(name, {"freq": p.get("frequency"), "mode": p.get("demod")}):
        ch = PROFILES[name]     # saved off its frequency (before 0.7.2): itself again
        if p.get("demod") != ch["demod"]:   # and its bandwidth was the other mode's
            bw = (ch.get("demod_settings") or {}).get("bandwidth")
            p["demod_settings"] = dict(p.get("demod_settings") or {})
            p["demod_settings"].pop("bandwidth", None)
            if bw is not None:
                p["demod_settings"]["bandwidth"] = bw
        p["frequency"], p["demod"] = ch["frequency"], ch["demod"]
    return p


def store(name, p):
    os.makedirs(STATE, exist_ok=True)
    dump(os.path.join(STATE, name + ".json"), p)


def ensure_stored(name, p):
    # rxd knows nothing of PROFILES: it reads only NAME.json, so a default
    # that was never saved has to be written out before rxd can play it.
    path = os.path.join(STATE, name + ".json")
    try:
        with open(path, encoding="utf-8") as fh:
            if json.load(fh) == p:
                return
    except (OSError, ValueError):
        pass
    store(name, p)


def active():
    try:
        with open(ACTIVE, encoding="utf-8") as fh:
            name = fh.read().strip()
    except OSError:
        return None
    return name if name in known() else None


def set_active(name):
    os.makedirs(STATE, exist_ok=True)
    with open(ACTIVE, "w", encoding="utf-8") as fh:
        fh.write(name + "\n")


def upconverting(p):
    """Whether rxd puts p through the station's upconverter (station.json)."""
    # "auto" (the default) follows the frequency, as rxd does: the R820T
    # cannot tune below about 24 MHz, so HF and AM broadcast go through the
    # upconverter. "Ham-It-Up" and "None" pin it on or off. A station with no
    # upconverter never upconverts.
    if not float(p.get("upconverter_hz", STATION.upconverter_hz)):
        return False
    mode = p.get("offset", "auto")
    if mode == "auto":
        return float(p["frequency"]) < float(p.get("upconvert_below_hz",
                                                   STATION.upconvert_below_hz))
    return mode not in ("None", "Manual")


def decoder(p):
    return p.get("decoder")


def summary(name, p, mhz=None, desc=None, fallback=False):
    if fallback:
        path = "fallback radio"
    elif STATION.upconverter_name:
        path = "%s %s" % (STATION.upconverter_name,
                          "upconvert" if upconverting(p) else "bypass")
    else:
        path = "direct"
    return "%-10s %15s %-4s %-19s %s" % (
        name, mhz or "%.4f MHz" % (p["frequency"] / 1e6), p["demod"], path,
        p.get("description", "") if desc is None else desc)


FOLD_LABELS = {"Weather": ("wx1-7", "radio wx1 (or noaa) ... radio wx7"),
               "GMRS and FRS": ("gmrs1-22", "radio gmrs1 ... radio gmrs22"),
               "CB": ("cb1-40", "radio cb1 ... radio cb40 (cb9 emergency, cb19 highway)")}


def listing(every=False):
    """The plain `radio` list, * on the active profile. The long runs of
    channels (FOLDED) take one line each unless every is set; a channel that
    is active or has saved state still gets its own line."""
    cur, done = active(), set()
    for n in known():
        p = profile(n)
        saved = os.path.isfile(os.path.join(STATE, n + ".json"))
        g = GROUP_OF.get(n)
        if not every and g in FOLDED and n != cur and not saved:
            if g not in done:
                done.add(g)
                label, words = FOLD_LABELS[g]
                members = [m for m in PROFILES if GROUP_OF.get(m) == g]
                lo = min(PROFILES[m]["frequency"] for m in members) / 1e6
                hi = max(PROFILES[m]["frequency"] for m in members) / 1e6
                print("  " + summary(label, p, "%d channels" % len(members),
                                     "%s, %g-%g MHz: %s" % (g, lo, hi, words)))
            continue
        print("%s %s%s" % ("*" if n == cur else " ", summary(n, p), "  (saved)" if saved else ""))


def unit_name(name):
    # The unit passes %i to rxd verbatim, so keep to characters that need no
    # systemd escaping; anything else would reach rxd mangled.
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        die("profile name '%s': use letters, digits, '.', '-' or '_'" % name)
    return "rxd@%s.service" % name


# ----------------------------------------------------------------- clock

def check_clock(mode):
    # JS8's 15 s and WSPR's 2 min slots tolerate about 2 s of clock error.
    # Outside that nothing decodes and nothing says why, so say it here.
    # Only chrony can say; without it there is nothing to check.
    try:
        out = subprocess.run(["chronyc", "-n", "tracking"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return
    if not re.search(r"^Leap status\s*: Normal", out, re.M):
        say("clock not synchronised (no GPS fix and no network?) — %s will "
            "not decode until it is. See: chronyc sources" % mode, "warning")


# ------------------------------------------------------------------- rxd

def systemctl(*args, **kw):
    return subprocess.run(["systemctl", "--user", *args], **kw)


def rxd_status():
    """rxd's /api/status as a dict, or None when nothing answers."""
    try:
        with urllib.request.urlopen(RXD_URL + "/api/status", timeout=1) as r:
            return json.load(r)
    except (OSError, ValueError):  # refused, timed out, HTTP error, not JSON
        return None


def rxd_stop():
    # Every instance, not just the active profile's: whichever one runs holds
    # the dongle. systemctl matches the pattern against loaded units.
    systemctl("stop", "rxd@*.service", stderr=subprocess.DEVNULL)


def rxd_fail(name, why):
    unit = unit_name(name)
    log = subprocess.run(["journalctl", "--user", "-u", unit, "-n", "15", "--no-pager"],
                         capture_output=True, text=True).stdout.rstrip()
    # Stopped so Restart=on-failure does not keep hammering a missing dongle.
    systemctl("stop", unit, stderr=subprocess.DEVNULL)
    if log:
        print(log, file=sys.stderr)
    # rxd says plainly when the dongle is missing or busy; put its own last
    # word in the message, which is all a nagbar shows.
    lines = [ln for ln in log.splitlines() if "rxd: " in ln] or log.splitlines() or [""]
    last = lines[-1].split("rxd: ", 1)[-1].strip()
    die("%s %s%s" % (unit, why, ": " + last if last else ""))


def rxd_start(name):
    unit = unit_name(name)
    # After a run of failures systemd refuses to start the unit again until
    # its counter is cleared; an explicit 'radio NAME' is a fresh attempt.
    systemctl("reset-failed", unit, stderr=subprocess.DEVNULL)
    if systemctl("start", unit).returncode != 0:
        rxd_fail(name, "did not start")
    deadline = time.monotonic() + RXD_START_SECS
    while time.monotonic() < deadline:
        if rxd_status() is not None:
            return
        state = systemctl("is-active", unit, capture_output=True, text=True).stdout.strip()
        if state in ("failed", "inactive"):
            rxd_fail(name, "exited")
        time.sleep(0.25)
    rxd_fail(name, "is not answering on %s" % RXD_URL)


# ------------------------------------------------------ capture and apply

def capture(p, st):
    """The profile p, updated with rxd's current tuning from status st."""
    p = copy.deepcopy(p)
    p.pop("vfo_offset", None)  # SDR++'s; rxd ignores it
    # offset is left as it was: status reports the upconverter now in
    # effect, and saving that would pin an "auto" profile to one side.
    if st.get("freq") is not None:
        p["frequency"] = float(st["freq"])  # the dial
    if st.get("mode"):
        p["demod"] = st["mode"]
    if st.get("bandwidth") is not None:
        p["demod_settings"] = dict(p.get("demod_settings") or {},
                                   bandwidth=float(st["bandwidth"]))
    # The speaker's volume is not saved, and one saved by an older radio is
    # dropped: rxd starts with its speaker muted on every start, switch and
    # resume, so turning it up lasts only until rxd next starts.
    p.pop("volume", None)
    if "squelch" in st:  # in SDR++'s keys, which rxd reads back
        ds = dict(p.get("demod_settings") or {}, squelchEnabled=st["squelch"] is not None)
        if st["squelch"] is not None:
            ds["squelchLevel"] = float(st["squelch"])
        p["demod_settings"] = ds
    if st.get("gain_db") is not None:
        p["rtl"] = dict(p.get("rtl") or {}, gain_db=float(st["gain_db"]))
    if "gain_auto" in st:  # with it on, gain_db is only where rxd starts
        p["rtl"] = dict(p.get("rtl") or {}, gain_auto=bool(st["gain_auto"]))
    au = st.get("audio")
    if isinstance(au, dict):
        saved = {k: au[k] for k in ("auto", "filter", "norm", "limit", "squelch") if k in au}
        if "nr_setting" in au:  # the setting (None: by mode), not whether it's on now
            saved["nr"] = au["nr_setting"]
        if saved:
            p["audio"] = saved
    hd = st.get("hd")
    if isinstance(hd, dict) and isinstance(hd.get("program"), int):
        # The profile's HD Radio choice: HD1, HD2 ... and whether HD is on for it.
        p["hd"] = {"enabled": hd.get("enabled") is not False, "program": hd["program"]}
    report = (st.get("wspr") or {}).get("report") or {}
    if p.get("decoder") == "wspr" and "reason" not in report and "enabled" in report:
        p["wspr_report"] = bool(report["enabled"])
    return p


def on_channel(name, st):
    """Whether rxd (status st) is still on channel name's frequency and mode."""
    ch = PROFILES[name]
    f = st.get("freq")
    reach = JS8_REACH if decoder(ch) == "js8" else 1
    return f is not None and abs(float(f) - ch["frequency"]) < reach and \
        st.get("mode", ch["demod"]) == ch["demod"]


def save_into(name, st):
    """Save rxd's tuning (status st) into profile name, when it belongs there:
    a channel, or a station from the station file, tuned off its frequency
    keeps what it had. "105.3 FM" left on 21.2 MHz is still 105.3 FM."""
    if name in FIXED and not on_channel(name, st):
        return False
    store(name, capture(profile(name), st))
    return True


def save_running(name):
    """Save rxd's tuning into name; False if no rxd answers to save from."""
    st = rxd_status()
    if st is None:
        return False
    save_into(name, st)
    return True


def on_fallback(st):
    """Whether rxd (status st) is on the station's fallback dongle."""
    return bool(((st or {}).get("sdr") or {}).get("fallback"))


def switch_side(name, target, prev, resume):
    """For a profile on the other side of a switch only a person can flip, ask
    the person to flip it and confirm (which records the new position), or
    stop. Resuming, or re-running the profile already up, asks nothing: that
    changes no side, and rxd's clients ask for a position nobody has confirmed."""
    if resume or name == prev or not STATION.manual_switch:
        return
    needs = station_conf.side(upconverting(target))
    pos = station_conf.read_switch()["position"]
    if pos == needs:
        return
    up, word = STATION.upconverter_name, station_conf.side_word(needs)
    was = "it's on %s" % station_conf.side_word(pos) if pos != "unknown" else \
        "its switch isn't confirmed"
    if not sys.stdin.isatty():
        die("not switched: %s needs the %s on %s, and %s. Run radio %s in a terminal, "
            "or pick it in rxd's web UI or rxd-tui, to confirm the switch" % (name, up, word, was, name))
    sys.stderr.write("radio: %s needs the %s on %s, and %s.\n"
                     "radio: flip it to %s, then press y and Enter (anything else cancels): "
                     % (name, up, word, was, word))
    sys.stderr.flush()
    answer = sys.stdin.readline().strip().lower()
    if answer not in ("y", "yes"):
        die("not switched; still on %s" % (prev or "nothing"))
    station_conf.confirm_switch(needs)
    say("the %s's switch confirmed on %s" % (up, word))


def switch(name, resume=False):
    prev = active()
    target = profile(name)
    unit_name(name)  # a name rxd cannot be started on fails before anything stops
    st = rxd_status()
    fallback = on_fallback(st)
    if not fallback:   # the fallback dongle has no upconverter, so no switch to flip
        switch_side(name, target, prev, resume)

    # Re-running the profile already playing changes nothing: a restart would
    # throw away tuning done live over HTTP. rxd's own idea of its profile
    # guards against an instance started for some other name. On the fallback
    # dongle it does restart: that's how rxd goes back to the usual one.
    same = prev == name and st is not None and st.get("profile", name) == name and not fallback

    # Save the profile being left, so coming back resumes it. Resuming at
    # login has nothing current to save, unless it's to leave the fallback.
    if prev and st is not None and (fallback or not resume) and not same:
        save_into(prev, st)
        target = profile(name)

    set_active(name)
    if not same:
        ensure_stored(name, target)
        rxd_stop()
        rxd_start(name)

    if decoder(target) == "js8":
        check_clock("JS8")
    elif decoder(target) == "wspr":
        check_clock("WSPR")

    st = rxd_status()
    if on_fallback(st):
        say(st["sdr"].get("reason") or "on the fallback dongle", "warning" if resume else None)
    print(summary(name, target, fallback=on_fallback(st)))


# ------------------------------------------------------------- extensions

def extensions():
    """The radio-CMD commands on PATH: {CMD: path}."""
    out = {}
    for d in os.environ.get("PATH", "").split(os.pathsep):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for f in names:
            cmd = f[len("radio-"):]
            if f.startswith("radio-") and re.fullmatch(r"[a-z][a-z0-9-]*", cmd) \
                    and cmd not in out and os.access(os.path.join(d, f), os.X_OK):
                out[cmd] = os.path.join(d, f)
    return out


BUILTINS = ("off", "resume", "save", "reset", "show", "help", "find", "maps")


# ------------------------------------------------------------ Find and maps

def rxd_ask(path, doc=None):
    """rxd's answer to GET path, or to POST path with doc. Dies saying why not."""
    req = urllib.request.Request(RXD_URL + path, headers={"Content-Type": "application/json"},
                                 data=None if doc is None else json.dumps(doc).encode())
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        with e:
            try:
                why = json.loads(e.read())["error"]
            except (ValueError, KeyError, TypeError):
                why = "rxd answered %d" % e.code
        die(why)
    except (OSError, ValueError) as e:
        die("can't reach rxd at %s (%s): start it with radio NAME" % (
            RXD_URL, getattr(e, "reason", e)))
    return body


def far(m):
    """A distance as it's said here: feet, then miles."""
    ft = m * 3.28084
    return "%d ft" % (round(ft / 10) * 10) if ft < 1000 else "%.1f mi" % (m / 1609.344)


def large(km2):
    acres = km2 * 247.105
    return "%.2g acres" % acres if acres < 100 else \
        "%d acres" % round(acres, -1) if acres < 640 else "%.3g square miles" % (km2 / 2.58999)


def compass(deg):
    return ("north", "northeast", "east", "southeast", "south", "southwest", "west",
            "northwest")[int(deg / 45 + 0.5) % 8]


def find_text(d):
    """GET /api/v1/find, in a few lines."""
    if d["state"] == "idle":
        return "No search. 'radio find start' looks for what rxd is tuned to: %.4f MHz %s" % (
            d["hz"] / 1e6, d["mode"])
    out = ["Find: %s, %.4f MHz %s" % (d["state"], d["hz"] / 1e6, d["mode"]),
           "  %d min, %s covered, %d readings" % (d["elapsed_s"] // 60, far(d["distance_m"]),
                                                  d["readings"])]
    sig = d["signal"]
    if d["target_on_air"] is False:
        out.append("  the target isn't being heard")
    elif sig:
        out.append("  strength %.1f dB%s%s" % (sig["db"], ", " + sig["trend"] if sig["trend"] else "",
                                               ", overloading the receiver" if sig["clipped"] else ""))
    a = d["area"]
    if a is None:
        out.append("  no likely area yet: keep moving")
    else:
        out.append("  90%% likely area: %s%s" % (large(a["km2"]), "" if a["vague"] else
                                                 ", its middle %s to the %s" % (
                                                     far(a["distance_m"]), compass(a["bearing_deg"]))))
    return "\n".join(out + ["  ! " + p for p in d["problems"]])


def find_cmd(args):
    cmd = args[0] if args else "status"
    if cmd == "status" and len(args) <= 1:
        print(find_text(json.loads(rxd_ask("/api/v1/find"))))
    elif cmd in ("start", "stop", "resume", "discard") and len(args) == 1:
        print(find_text(json.loads(rxd_ask("/api/v1/find", {"action": cmd}))))
    elif cmd == "export" and len(args) == 2:
        kind = os.path.splitext(args[1])[1].lstrip(".").lower()
        if kind not in ("gpx", "geojson"):
            die("name the file FILE.gpx or FILE.geojson")
        body = rxd_ask("/api/v1/find/export?format=" + kind)
        with open(os.open(args[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
            fh.write(body)
        print("wrote %s: it holds precise positions" % args[1])
    else:
        die("usage: radio find [start|stop|resume|discard|export FILE.gpx]")


def maps_text(d):
    out = []
    for a in d["areas"]:
        w, s, e, n = a["bbox"]
        out.append("%-20s %s  %d MB  around %.4f,%.4f%s" % (
            a["name"], ", ".join(a["layers"]), round(a["bytes"] / 1e6), (s + n) / 2, (w + e) / 2,
            "" if a.get("complete", True) else "  (not finished: add it again to carry on)"))
    if not out:
        out.append("No map areas yet. 'radio maps add NAME --center LAT,LON --miles N' downloads one.")
    j = d["job"]
    if j and j["state"] != "done":
        out.append("%s: %s, %d of %d tiles%s" % (j["name"], j["state"], j["done"], j["total"],
                                                 ": " + j["error"] if j["error"] else ""))
    return "\n".join(out)


def maps_cmd(args):
    ap = argparse.ArgumentParser(prog="radio maps")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list")
    rm = sub.add_parser("remove")
    rm.add_argument("name")
    sub.add_parser("cancel")
    add = sub.add_parser("add")
    add.add_argument("name")
    add.add_argument("--center", required=True, metavar="LAT,LON")
    size = add.add_mutually_exclusive_group(required=True)
    size.add_argument("--miles", type=float, help="the area's side")
    size.add_argument("--km", type=float)
    add.add_argument("--layers", default="street,terrain,satellite")
    add.add_argument("--estimate", action="store_true", help="say how big it is, and stop")
    # argparse takes a bare "-71.3,42.4" for an option; "--center=" doesn't
    args = list(args)
    if "--center" in args[:-1]:
        i = args.index("--center")
        args[i:i + 2] = ["--center=" + args[i + 1]]
    a = ap.parse_args(args)
    if a.cmd in (None, "list"):
        return print(maps_text(json.loads(rxd_ask("/api/v1/maps"))))
    if a.cmd == "remove":
        rxd_ask("/api/v1/maps", {"action": "delete", "name": a.name})
        return print("removed " + a.name)
    if a.cmd == "cancel":
        rxd_ask("/api/v1/maps", {"action": "cancel"})
        return print("cancelled")
    try:
        center = [float(v) for v in a.center.split(",")]
    except ValueError:
        die("--center is LAT,LON, such as 39.0997,-94.5786")
    doc = {"action": "preload", "name": a.name, "center": center,
           "km": a.km if a.km is not None else a.miles * 1.609344,
           "layers": [v.strip() for v in a.layers.split(",") if v.strip()]}
    est = json.loads(rxd_ask("/api/v1/maps", dict(doc, estimate=True)))["estimate"]
    print("%s: %d tiles, about %d MB" % (a.name, est["tiles"], max(1, round(est["bytes"] / 1e6))))
    if a.estimate:
        return
    rxd_ask("/api/v1/maps", doc)
    tty = sys.stdout.isatty()
    try:
        while True:
            j = json.loads(rxd_ask("/api/v1/maps"))["job"]
            if tty:
                print("\r%s: %d of %d tiles   " % (j["state"], j["done"], j["total"]), end="",
                      flush=True)
            if j["state"] not in ("running", "paused"):
                break
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nstill downloading in rxd: 'radio maps' shows it, 'radio maps cancel' stops it")
        return
    if tty:
        print()
    if j["state"] != "done":
        die(j["error"] or j["state"])
    print("downloaded " + a.name)


def run_extension(cmd, args, focus):
    """Hand radio CMD ARGS... to radio-CMD, if CMD is no profile of ours."""
    if cmd is None or cmd in BUILTINS or cmd in known() or cmd in ALIASES:
        return False
    path = extensions().get(cmd)
    if not path:
        return False
    os.execv(path, [path] + ([] if focus else ["--no-focus"]) + list(args))


def main():
    ap = argparse.ArgumentParser(prog="radio", add_help=True)
    ap.add_argument("--no-focus", action="store_true")
    ap.add_argument("--names", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--all", action="store_true", help="list every channel")
    ap.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("cmd", nargs="?")
    ap.add_argument("arg", nargs="?")
    rest = sys.argv[1:]
    if rest[:1] == ["--no-focus"]:
        rest, focus_flag = rest[1:], False
    else:
        focus_flag = True
    if rest and not rest[0].startswith("-"):
        # radio [--no-focus] CMD ARGS... for a radio-CMD: free text may follow,
        # so the rest goes over verbatim rather than through argparse.
        run_extension(rest[0], rest[1:], focus_flag)
        if rest[0] in ("find", "maps"):
            return {"find": find_cmd, "maps": maps_cmd}[rest[0]](rest[1:])
    a = ap.parse_args()

    if a.cmd in ALIASES:  # js8-40m and wspr-40m are js8 and wspr
        a.cmd = ALIASES[a.cmd]
    if a.arg in ALIASES and a.cmd in ("show", "reset", "save"):
        a.arg = ALIASES[a.arg]

    if a.names:  # for tab completion
        print("\n".join(known() + sorted(ALIASES) + sorted(extensions())))
    elif a.json:  # for rxd's browser UI: the profiles and which is active
        rows = []
        for n in known():
            p = profile(n)
            rows.append({"name": n, "description": p.get("description", ""),
                         "freq": float(p["frequency"]),
                         "mode": p["demod"], "upconvert": upconverting(p),
                         "js8": decoder(p) == "js8",
                         "decoder": decoder(p),
                         "band": band_of(float(p["frequency"])),
                         "plan": n in BAND_PLAN,
                         "group": group(n, p),
                         "bandwidth": (p.get("demod_settings") or {}).get("bandwidth"),
                         "saved": os.path.isfile(os.path.join(STATE, n + ".json"))})
        print(json.dumps({"active": active(), "profiles": rows}))
    elif a.cmd is None:
        listing(a.all)
        print("\nradio NAME switches · radio off · radio help · Tab completes names" +
              ("" if a.all else " · radio --all lists every channel"))
        more = sorted(extensions())
        if more:
            print("more: " + " · ".join("radio " + c for c in more))
    elif a.cmd == "help":
        print(__doc__.split("\n\n", 1)[1].split("\nA profile is")[0])
    elif a.cmd == "off":
        name = active()
        if name:
            save_running(name)
        rxd_stop()
        print("rxd stopped" + ("; 'radio resume' brings back %s" % name if name else ""))
    elif a.cmd == "resume":
        name = active()
        if name:
            switch(name, resume=True)
        else:
            print("no active profile; 'radio NAME' picks one")
    elif a.cmd == "save":
        name = a.arg or active() or die("nothing active; name the profile: radio save NAME")
        unit_name(name)  # a profile rxd could not be started on is no use
        st = rxd_status()
        if st is None:
            die("rxd is not running; nothing to save")
        if name in FIXED and not on_channel(name, st):
            die("%s is a channel, on %s: its frequency stays. Save this tuning under a "
                "new name: radio save NAME" % (name, summary(name, PROFILES[name])))
        base = profile(name) if name in known() else dict(profile(active() or "ghostnet"),
                                                          description=name)
        store(name, capture(base, st))
        set_active(name)
        print("saved " + summary(name, profile(name)))
    elif a.cmd == "reset":
        if not a.arg:
            die("usage: radio reset NAME")
        path = os.path.join(STATE, a.arg + ".json")
        if os.path.isfile(path):
            os.remove(path)
        print("reset %s to its default" % a.arg if a.arg in PROFILES
              else "removed %s" % a.arg)
    elif a.cmd == "show":
        print(json.dumps(profile(a.arg or active() or "ghostnet"), indent=2))
    else:
        switch(a.cmd)


if __name__ == "__main__":
    main()
