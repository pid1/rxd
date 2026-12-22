#!/usr/bin/env python3
"""Collect spectra for signal classification research.

Steps a running rxd through a list of places on the HF bands (SWEEP), and at
each records every spectrum rxd makes (~10 a second) for DWELL seconds: the
whole captured band, as rxd's own /api/v1/spectrum serves it, plus what rxd's
signal finder made of it. Nothing here labels anything: labels come later,
from the frequency and the band plan (label.py), so the same recordings can be
labelled again as the rules improve.

Takes the radio: it retunes rxd, so nobody should be listening. Every place in
SWEEP is below 30 MHz, so the Ham It Up stays on UPCONVERT.

    python3 collect.py --out DIR [--rxd http://127.0.0.1:8073] [--hours 2] [--dwell 240]
                      [--sweep hf|mw] [--setup FILE]

Writes DIR/YYYYmmddTHHMMSSZ-<place>.npz per dwell:
    db       uint8 [frames, bins]   power in dB, 0.5 dB steps from db0
    db0      float                  dB of code 0
    t        float64 [frames]       unix time of each frame
    start_hz, stop_hz, dial_hz      the band on the dial's scale (fixed per dwell)
    signals  str (JSON)             [[frame index, rxd's signals], ...], one a second
    place, mode                     the SWEEP entry
    clock_synced                    whether rxd's clock was synced (absent in early files)
    setup                           the --setup file's text: filters, antenna (absent in early files)
Safe to cut the power at any time: files are written whole or not at all, and
a restart carries on the sweep where it stopped.
Numpy only: runs on the uConsole beside rxd.
"""
import argparse
import json
import os
import sys
import time
import urllib.request

import numpy as np

# (name, band centre on the dial, the dial's mode while there). The dial sits
# inside the band, 60 kHz below its centre; `view` puts the band where it's
# wanted. Phone segments are labelled by convention later, CW segments as CW,
# CB/WWV/broadcast as AM, digital windows by mode.
SWEEP = [
    ("75m-phone-lo", 3850000, "LSB"),
    ("75m-phone-hi", 3950000, "LSB"),
    ("49m-broadcast", 6050000, "AM"),
    ("40m-cw", 7030000, "USB"),
    ("40m-ft8", 7100000, "USB"),
    ("40m-phone-lo", 7200000, "LSB"),
    ("40m-phone-hi", 7260000, "LSB"),
    ("41m-broadcast", 7400000, "AM"),
    ("31m-broadcast", 9650000, "AM"),
    ("wwv-10", 10000000, "AM"),
    ("25m-broadcast", 11800000, "AM"),
    ("20m-cw", 14040000, "USB"),
    ("20m-ft8", 14100000, "USB"),
    ("20m-phone-lo", 14200000, "USB"),
    ("20m-phone-hi", 14300000, "USB"),
    ("wwv-15", 15000000, "AM"),
    ("17m-phone", 18140000, "USB"),
    ("15m-phone", 21350000, "USB"),
    ("cb-lo", 26985000, "AM"),
    ("cb-hi", 27205000, "AM"),
    ("10m-phone", 28400000, "USB"),
    ("wwv-5", 5000000, "AM"),
]
# Medium wave (the AM broadcast band, 530-1700 kHz): five 240 kHz views end
# to end. A separate sweep (--sweep mw) since a station may filter it out
# (a broadcast-band reject filter in front of the upconverter); --setup says
# whether it was.
MW = [
    ("mw-540", 650000, "AM"),
    ("mw-770", 890000, "AM"),
    ("mw-1010", 1130000, "AM"),
    ("mw-1250", 1370000, "AM"),
    ("mw-1490", 1610000, "AM"),
]
SWEEPS = {"hf": SWEEP, "mw": MW}
DB0 = -140.0      # dB of code 0; 0.5 dB steps reach -12.5


def api(base, path, body=None):
    req = urllib.request.Request(base + "/api/v1" + path,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="GET" if body is None else "POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def read_setup(path):
    """The station's setup as written in the --setup file (filters, antenna),
    read afresh at every dwell so it can be changed without a restart."""
    if not path:
        return ""
    try:
        with open(path) as fh:
            return " ".join(l.strip() for l in fh if l.strip() and not l.startswith("#"))
    except OSError:
        return ""


def dwell(base, place, centre, mode, seconds, out, setup=""):
    dial = centre - 60000
    api(base, "/tune", {"freq": dial, "mode": mode, "view": centre})
    time.sleep(3)                      # the retune, and the finder starting over
    rows, ts, sigs, band, seq = [], [], [], None, None
    end = time.time() + seconds
    last_sig = 0.0
    while time.time() < end:
        try:
            s = api(base, "/spectrum")
        except Exception as e:  # rxd restarting: keep what's been got
            print("spectrum: %s" % e, file=sys.stderr)
            time.sleep(2)
            continue
        if s.get("seq") == seq:
            time.sleep(0.03)
            continue
        seq = s.get("seq")
        b = (s["start_hz"], s["stop_hz"], s["dial_hz"])
        if band is None:
            band = b
        elif abs(b[0] - band[0]) > 1 or abs(b[2] - band[2]) > 1:
            print("%s: someone retuned; stopping this dwell" % place, file=sys.stderr)
            break
        rows.append(np.clip(np.round((np.asarray(s["bins"]) - DB0) * 2), 0, 255).astype(np.uint8))
        ts.append(time.time())
        if ts[-1] - last_sig >= 1.0:
            sigs.append([len(rows) - 1, s.get("signals", [])])
            last_sig = ts[-1]
    if not rows:
        return None
    name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts[0])) + "-" + place + ".npz"
    path = os.path.join(out, name)
    # The power can go at any moment: write beside, sync, then rename, so a
    # .npz in the folder is always whole. A dwell cut short is simply lost.
    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        np.savez_compressed(fh, db=np.stack(rows), db0=DB0, t=np.array(ts),
                            start_hz=band[0], stop_hz=band[1], dial_hz=band[2],
                            signals=json.dumps(sigs), place=place, mode=mode,
                            clock_synced=clock_synced(base), setup=setup)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    d = os.open(out, os.O_RDONLY)
    try:
        os.fsync(d)
    finally:
        os.close(d)
    return path, len(rows)


def clock_synced(base):
    """rxd's own word on whether the clock is right (GPS or network)."""
    try:
        return bool(api(base, "/status").get("clock", {}).get("synced"))
    except Exception:
        return False


def on_fallback(base):
    """Whether rxd is on its fallback dongle: another radio, on another
    antenna, so nothing it hears belongs with these recordings."""
    return bool((api(base, "/status").get("sdr") or {}).get("fallback"))


def wait_for_clock(base, most=300):
    """After a power cut the clock may be the RTC's guess for a while, and the
    hour of day is part of the data: give GPS or NTP up to `most` seconds."""
    end = time.time() + most
    while time.time() < end and not clock_synced(base):
        time.sleep(5)


def next_place(out, sweep=SWEEP):
    """Carry on the sweep after the newest recording, so restarts (power cuts
    included) don't keep sampling the first places in it."""
    names = sorted(f for f in os.listdir(out) if f.endswith(".npz"))
    places = [p for p, _, _ in sweep]
    for f in reversed(names):
        place = f[len("YYYYmmddTHHMMSSZ-"):-len(".npz")]
        if place in places:
            return places.index(place) + 1
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--rxd", default="http://127.0.0.1:8073")
    ap.add_argument("--hours", type=float, default=2.0, help="0: until stopped")
    ap.add_argument("--dwell", type=float, default=240.0, help="seconds at each place")
    ap.add_argument("--sweep", choices=sorted(SWEEPS), default="hf", help="hf: SWEEP; mw: medium wave")
    ap.add_argument("--setup", help="a file describing the station's setup (filters, antenna), "
                                    "kept with every recording; reread at each dwell")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    for f in os.listdir(a.out):          # half-written by a power cut
        if f.endswith(".part"):
            os.remove(os.path.join(a.out, f))
    wait_for_clock(a.rxd)
    stop = time.time() + a.hours * 3600 if a.hours else float("inf")
    sweep = SWEEPS[a.sweep]
    i = next_place(a.out, sweep)
    while time.time() < stop:
        place, centre, mode = sweep[i % len(sweep)]
        i += 1
        try:
            if on_fallback(a.rxd):   # leave it to whoever is listening
                i -= 1
                time.sleep(30)
                continue
            got = dwell(a.rxd, place, centre, mode, min(a.dwell, max(10, stop - time.time())), a.out,
                        read_setup(a.setup))
        except Exception as e:
            print("%s: %s" % (place, e), file=sys.stderr)
            time.sleep(10)
            continue
        if got:
            print("%s  %d frames  %s" % (time.strftime("%H:%M:%S"), got[1], os.path.basename(got[0])), flush=True)


if __name__ == "__main__":
    main()
