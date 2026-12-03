"""Labels and features for the signals in collect.py's recordings.

Segmentation is rxd's own: each recording keeps, once a second, the signals
rxd's finder reported (lo_hz, hi_hz, ...). Those are joined into tracks (the
same signal second after second), and each track gets

  * a label, from its frequency and the band plan alone (label()), never from
    its shape, so the shape can be checked against it;
  * features, from the recorded spectra over the track's life (features()).

Units are Hz and dB throughout, so the features mean the same at any FFT size.
"""
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "rxd"))
import radio  # noqa: E402  the CB channel table
import rxd    # noqa: E402  the digital windows

CLASSES = ("AM", "LSB", "USB", "CW")

# --------------------------------------------------------------- labels
# (lo, hi, label): where, by the US band plan and practice, a signal's mode is
# known without looking at it. Narrow signals (< 1 kHz wide) in a CW segment
# are CW; wider ones there are not labelled.
PHONE = [
    (3600000, 4000000, "LSB"),
    (7125000, 7300000, "LSB"),
    (14150000, 14350000, "USB"),
    (18110000, 18168000, "USB"),
    (21200000, 21450000, "USB"),
    (28300000, 29000000, "USB"),
]
# AM is legal and in use in the phone segments: its calling frequencies and
# nets are left unlabelled rather than called SSB.
AM_WINDOWS = [(3880000, 3890000), (7285000, 7295000), (14281000, 14291000)]
CW = [(3500000, 3600000), (7000000, 7060000), (14000000, 14070000)]
# Broadcasting (AM): (lo, hi, the raster its carriers sit on). Medium wave in
# the Americas is on 10 kHz; international shortwave on 5 kHz.
BROADCAST = [(530000, 1710000, 10000),
             (5900000, 6200000, 5000), (7300000, 7450000, 5000), (9400000, 9900000, 5000),
             (11600000, 12100000, 5000)]
WWV = (5000000, 10000000, 15000000)
CB_AM = radio.CB_CHANNELS[:35]      # 36-40 are where CB's SSB lives: not labelled


def _digital(lo, hi):
    return any(lo < whi and hi > wlo for wlo, whi, _, _ in rxd.DIGITAL_WINDOWS)


def label(lo, hi, carrier_hz=None):
    """The mode the band plan says a signal from lo to hi Hz (dial scale) is,
    or None when it doesn't say. carrier_hz: its strongest line, for the
    places a carrier sits on a known frequency (CB, WWV, broadcast)."""
    c = (lo + hi) / 2
    w = hi - lo
    if _digital(lo, hi):
        return None
    at = carrier_hz if carrier_hz is not None else c
    if any(abs(at - f) <= 1000 for f in WWV):
        return "AM"
    if any(abs(at - f) <= 1500 for f in CB_AM):
        return "AM"
    for blo, bhi, raster in BROADCAST:
        if blo <= c <= bhi:
            return "AM" if abs(at - round(at / raster) * raster) <= 500 and w >= 2000 else None
    if any(alo - 3000 <= c <= ahi + 3000 for alo, ahi in AM_WINDOWS):
        return None
    for plo, phi, mode in PHONE:
        if plo <= lo and hi <= phi:
            return mode if 1500 <= w <= 4500 else None
    for clo, chi in CW:
        if clo <= lo and hi <= chi:
            return "CW" if w < 1000 else None
    return None


# --------------------------------------------------------------- recordings
def excluded():
    """{file: seconds from which it's left out}, from excluded.txt."""
    out = {}
    try:
        with open(os.path.join(HERE, "excluded.txt")) as fh:
            for line in fh:
                w = line.split()
                if w and not w[0].startswith("#"):
                    out[w[0]] = float(w[1])
    except FileNotFoundError:
        pass
    return out


class Recording:
    def __init__(self, path, cut=None):
        z = np.load(path, allow_pickle=False)
        self.path = path
        self.place = str(z["place"])
        self.setup = str(z["setup"]) if "setup" in z.files else ""
        self.db = z["db"].astype(np.float32) / 2 + float(z["db0"])
        self.t = z["t"]
        if cut is not None:                      # excluded.txt: keep only what came before
            keep = int(np.searchsorted(self.t - self.t[0], cut))
            self.db, self.t = self.db[:keep], self.t[:keep]
        self.start, self.stop, self.dial = float(z["start_hz"]), float(z["stop_hz"]), float(z["dial_hz"])
        self.hz = (self.stop - self.start) / self.db.shape[1]
        self.sigs = [x for x in json.loads(str(z["signals"])) if x[0] < len(self.t)]
        # the noise floor of each frame: its 20th percentile, as rxd's finder judges it
        self.floor = np.percentile(self.db, 20, axis=1)

    def bin(self, f):
        return int(np.clip((f - self.start) / self.hz, 0, self.db.shape[1] - 1))

    def freq(self, b):
        return self.start + (b + 0.5) * self.hz


def tracks(rec, min_seconds=5):
    """rxd's signals, second after second, joined into tracks: a report that
    overlaps a track's last one continues it. Each is {"frames": [..],
    "lo", "hi" (median over its life), "kinds": rxd's kind each second}."""
    open_, done = [], []
    for frame, sigs in rec.sigs:
        seen = []
        for s in sigs:
            if s.get("kind") in ("WFM",):
                continue
            for tr in open_:
                if tr in seen:
                    continue
                if s["lo_hz"] <= tr["his"][-1] and s["hi_hz"] >= tr["los"][-1]:
                    break
            else:
                tr = {"frames": [], "los": [], "his": [], "kinds": [], "peaks": [], "carriers": []}
                open_.append(tr)
            seen.append(tr)
            tr["frames"].append(frame)
            tr["los"].append(s["lo_hz"])
            tr["his"].append(s["hi_hz"])
            tr["kinds"].append(s.get("kind"))
            tr["peaks"].append(s.get("peak_hz"))
            tr["carriers"].append(len(s.get("carriers_hz") or []))
        for tr in [x for x in open_ if x not in seen]:
            open_.remove(tr)
            done.append(tr)
    done += open_
    out = []
    for tr in done:
        if len(tr["frames"]) < min_seconds:
            continue
        tr["lo"], tr["hi"] = float(np.median(tr["los"])), float(np.median(tr["his"]))
        out.append(tr)
    return out


# --------------------------------------------------------------- features
FEATURES = (
    "width_hz",       # occupied width: where the time-averaged spectrum stands 6 dB over the floor
    "carrier_db",     # its strongest bin over the median of the rest of it
    "carrier_sd_db",  # how much that bin's level moves, frame to frame (a carrier holds still)
    "mirror",         # correlation of the spectrum left of the strongest bin with the right, mirrored
    "tilt",           # where the power sits across it: -1 all at the low edge, +1 all at the high
    "duty",           # the share of frames it stands 6 dB over the floor
    "level_sd_db",    # how much its total power moves, frame to frame
    "peak_sd_hz",     # how far its strongest bin wanders while it's on
)


def features(rec, tr):
    """FEATURES for a track, from the frames of its life; None if too faint."""
    f0, f1 = tr["frames"][0], min(tr["frames"][-1] + 10, rec.db.shape[0])
    pad = 3000
    b0, b1 = rec.bin(tr["lo"] - pad), rec.bin(tr["hi"] + pad) + 1
    x = rec.db[f0:f1, b0:b1] - rec.floor[f0:f1, None]          # dB over the floor
    if x.shape[0] < 20 or x.shape[1] < 3:
        return None
    lin = 10 ** (x / 10)
    avg = 10 * np.log10(lin.mean(axis=0))
    occ = np.where(avg >= 6)[0]
    if not len(occ):
        return None
    lo_b, hi_b = occ[0], occ[-1]
    width = (hi_b - lo_b + 1) * rec.hz
    band = avg[lo_b:hi_b + 1]
    pk = int(np.argmax(band))
    rest = np.delete(band, pk)
    carrier = float(band[pk] - (np.median(rest) if len(rest) else band[pk]))
    carrier_sd = float(np.std(x[:, lo_b + pk]))
    # mirror: compare k bins either side of the strongest one
    k = min(pk, len(band) - 1 - pk)
    if k >= 2:
        left, right = band[pk - k:pk][::-1], band[pk + 1:pk + 1 + k]
        mirror = float(np.corrcoef(left, right)[0, 1]) if np.std(left) > 0 and np.std(right) > 0 else 0.0
    else:
        mirror = 0.0
    p = lin[:, lo_b:hi_b + 1].mean(axis=0) - 1
    p = np.clip(p, 0, None)
    pos = np.linspace(-1, 1, len(p)) if len(p) > 1 else np.zeros(1)
    tilt = float((p * pos).sum() / p.sum()) if p.sum() > 0 else 0.0
    tot = 10 * np.log10(lin[:, lo_b:hi_b + 1].mean(axis=1))
    on = tot >= 6
    duty = float(on.mean())
    level_sd = float(np.std(tot))
    if on.sum() >= 5:
        peaks = np.argmax(x[on][:, lo_b:hi_b + 1], axis=1) * rec.hz
        peak_sd = float(np.std(peaks))
    else:
        peak_sd = 0.0
    return {"width_hz": width, "carrier_db": carrier, "carrier_sd_db": carrier_sd, "mirror": mirror,
            "tilt": tilt, "duty": duty, "level_sd_db": level_sd, "peak_sd_hz": peak_sd,
            "lo_hz": float(rec.freq(b0 + lo_b) - rec.hz / 2), "hi_hz": float(rec.freq(b0 + hi_b) + rec.hz / 2),
            "carrier_hz": float(rec.freq(b0 + lo_b + pk))}


def samples(paths):
    """One row per track across the recordings: features, label, and what
    rxd called it (its most common kind)."""
    rows, cut = [], excluded()
    for path in paths:
        c = cut.get(os.path.basename(path))
        if c is not None and c <= 0:
            continue
        try:
            rec = Recording(path, c)
        except Exception as e:      # damaged (a file copied mid-write, a bad card)
            print("skipping %s: %s" % (os.path.basename(path), e), file=sys.stderr)
            continue
        if len(rec.t) < 50:
            continue
        for tr in tracks(rec):
            f = features(rec, tr)
            if f is None:
                continue
            kinds = [k for k in tr["kinds"] if k]
            f.update(place=rec.place, setup=rec.setup, file=os.path.basename(path), seconds=len(tr["frames"]),
                     label=label(f["lo_hz"], f["hi_hz"], f["carrier_hz"]),
                     rxd=max(set(kinds), key=kinds.count) if kinds else None,
                     hour_utc=int(rec.t[0] // 3600 % 24))
            rows.append(f)
    return rows
