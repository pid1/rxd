#!/usr/bin/env python3
"""Fit and check signal profiles from collect.py's recordings.

    python3 analyse.py RECORDINGS_DIR [--out results]

1. Every recording's tracks get features and a band-plan label (signals.py).
   The rows are written to results/samples.csv: small, and enough to redo
   every step below without the recordings.
2. A Gaussian naive Bayes model per class (AM, LSB, USB, CW): for each
   feature (transformed, see TRANSFORM), the mean and standard deviation over
   that class's labelled tracks. A track's score for a class is
       log P(class) + sum over features of log N(x_f; mean_cf, sd_cf)
   and the class with the highest score wins. The prior here is flat, so the
   check below is of the shapes alone, not the band plan the labels came from.
3. Checked by leaving one recording out at a time (fit on the rest, classify
   its tracks), so a signal heard for minutes can't vouch for itself.
   Reported beside what rxd's current hand-written rules called each track.
4. results/profiles.json: the fit on everything; results/report.md and plots.
"""
import argparse
import collections
import contextlib
import csv
import glob
import json
import math
import os

import numpy as np

import signals

TRANSFORM = {               # make each feature roughly normal within a class
    "width_hz": lambda v: math.log10(max(v, 100.0)),
    "peak_sd_hz": lambda v: math.log10(1.0 + v),
}
USE = ("width_hz", "carrier_db", "carrier_sd_db", "mirror", "tilt", "duty", "level_sd_db", "peak_sd_hz")
SD_FLOOR = {"width_hz": 0.05, "peak_sd_hz": 0.1, "carrier_db": 1.0, "carrier_sd_db": 0.5,
            "mirror": 0.05, "tilt": 0.05, "duty": 0.03, "level_sd_db": 0.3}


@contextlib.contextmanager
def atomic(path, mode="w", **kw):
    """Open path for writing so a power cut leaves the old file or the new
    one, never half of one."""
    tmp = path + ".part"
    with open(tmp, mode, **kw) as fh:
        yield fh
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def tx(row):
    return [TRANSFORM.get(f, float)(row[f]) for f in USE]


def fit(rows):
    model = {}
    for c in signals.CLASSES:
        xs = np.array([tx(r) for r in rows if r["label"] == c])
        if len(xs) < 3:
            continue
        model[c] = {"n": int(len(xs)),
                    "mean": dict(zip(USE, xs.mean(axis=0).round(4).tolist())),
                    "sd": {f: round(max(float(s), SD_FLOOR[f]), 4) for f, s in zip(USE, xs.std(axis=0))}}
    return model


def scores(model, row):
    x = tx(row)
    out = {}
    for c, m in model.items():
        s = 0.0
        for f, v in zip(USE, x):
            mu, sd = m["mean"][f], m["sd"][f]
            s += -0.5 * ((v - mu) / sd) ** 2 - math.log(sd)
        out[c] = s
    return out


def classify(model, row):
    s = scores(model, row)
    return max(s, key=s.get) if s else None


def rxd_as_class(kind):
    return {"AM": "AM", "LSB": "LSB", "USB": "USB", "CW": "CW"}.get(kind, kind or "none")


def confusion(pairs, cols):
    t = collections.Counter(pairs)
    rows = [c for c in signals.CLASSES if any(p[0] == c for p in pairs)]
    head = "| label \\ called | " + " | ".join(cols) + " | right |\n|---|" + "---|" * (len(cols) + 1) + "\n"
    body = ""
    for r in rows:
        n = sum(t[(r, c)] for c in set(p[1] for p in pairs))
        body += "| %s | %s | %d of %d |\n" % (r, " | ".join(str(t[(r, c)]) for c in cols), t[(r, r)], n)
    return head + body


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("recordings")
    ap.add_argument("--out", default=os.path.join(signals.HERE, "results"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    paths = sorted(glob.glob(os.path.join(a.recordings, "*.npz")))
    rows = signals.samples(paths)
    keys = ["file", "place", "setup", "hour_utc", "seconds", "lo_hz", "hi_hz", "carrier_hz", "label", "rxd"] + list(USE)
    with atomic(os.path.join(a.out, "samples.csv"), newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(r[k], 4) if isinstance(r[k], float) else r[k]) for k in keys})
    lab = [r for r in rows if r["label"]]

    # leave one recording out
    ours, theirs = [], []
    for f in sorted(set(r["file"] for r in lab)):
        m = fit([r for r in lab if r["file"] != f])
        for r in lab:
            if r["file"] == f:
                ours.append((r["label"], classify(m, r) or "none"))
                theirs.append((r["label"], rxd_as_class(r["rxd"])))
    model = fit(lab)
    with atomic(os.path.join(a.out, "profiles.json")) as fh:
        json.dump({"features": list(USE), "transform": {f: "log10(max(x, 100))" if f == "width_hz"
                                                       else "log10(1 + x)" for f in TRANSFORM},
                   "classes": model, "recordings": len(paths), "tracks": len(rows),
                   "labelled": len(lab)}, fh, indent=1)

    right_o = sum(a_ == b for a_, b in ours)
    right_t = sum(a_ == b for a_, b in theirs)
    cols_t = sorted(set(p[1] for p in theirs))
    rep = ["# Signal profiles: results", "",
           "%d recordings, %d tracks, %d labelled by the band plan." % (len(paths), len(rows), len(lab)), "",
           "Labelled tracks by class: " + ", ".join("%s %d" % (c, sum(r['label'] == c for r in lab))
                                                     for c in signals.CLASSES), "",
           "## Leave one recording out", "",
           "Profiles (shape only, flat prior): **%d of %d right (%.0f%%)**." % (right_o, len(ours), 100 * right_o / max(1, len(ours))),
           "", confusion(ours, [c for c in signals.CLASSES] + (["none"] if any(p[1] == "none" for p in ours) else [])), "",
           "rxd 0.6.5's rules on the same tracks: **%d of %d right (%.0f%%)**." % (right_t, len(theirs), 100 * right_t / max(1, len(theirs))),
           "", confusion(theirs, cols_t), "",
           "## The fit (all labelled tracks)", "",
           "| feature | " + " | ".join("%s mean ± sd" % c for c in model) + " |",
           "|---|" + "---|" * len(model)]
    for f in USE:
        rep.append("| %s%s | %s |" % (f, " (transformed)" if f in TRANSFORM else "",
                                       " | ".join("%.3g ± %.2g" % (model[c]["mean"][f], model[c]["sd"][f]) for c in model)))
    with atomic(os.path.join(a.out, "report.md")) as fh:
        fh.write("\n".join(rep) + "\n")
    plots(lab, a.out)
    print("\n".join(rep))


def plots(lab, out):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    colours = {"AM": "#1f6f5c", "LSB": "#b07d1a", "USB": "#3b5ba5", "CW": "#7a3f8f"}
    fig, axs = plt.subplots(2, 4, figsize=(14, 6.5))
    for ax, f in zip(axs.flat, USE):
        for c in signals.CLASSES:
            v = [TRANSFORM.get(f, float)(r[f]) for r in lab if r["label"] == c]
            if v:
                ax.hist(v, bins=20, alpha=.55, color=colours[c], label="%s (%d)" % (c, len(v)))
        ax.set_title(f + (" (log)" if f in TRANSFORM else ""), fontsize=10)
    axs.flat[0].legend(fontsize=8)
    fig.tight_layout()
    with atomic(os.path.join(out, "features.png"), "wb") as fh:
        fig.savefig(fh, format="png", dpi=110)


if __name__ == "__main__":
    main()
