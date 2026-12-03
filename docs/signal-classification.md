# Signal classification

How rxd should tell what mode a signal on the waterfall is (AM, LSB, USB or
CW), worked out from recordings instead of guessed. The tools are in
`research/signals/` and are not installed. rxd will only ever read the
profiles they fit.

## Why

rxd 0.6.5's finder (`SignalFinder.classify` in rxd/rxd.py) uses hand-written
rules:

- **AM:** at least 3 kHz wide, a bin 8 dB over the rest, near the middle.
- **SSB:** 1.5–4.5 kHz wide; LSB below 10 MHz, USB above.
- **Narrow:** under 1.5 kHz, settled later as CW or a carrier.

Nothing in those rules checks what makes AM AM: two matching sidebands and a
carrier that never stops. A 40 m LSB voice at 7.235 MHz with a strong syllable
in the middle passed as AM. We had no data on how far off the rules were.

## The data

`collect.py` runs on the receiver beside rxd. It steps rxd through 22 places
on HF and stays at each for three minutes. The places are 75 m and 40 m
phone, 40 m and 20 m CW and FT8, 20 m, 17 m, 15 m and 10 m phone, four
broadcast bands, WWV at 5, 10 and 15 MHz, and the bottom and top of CB.

At each place it keeps two things:

- **Spectra:** every spectrum rxd makes, about 10 a second over 240 kHz
  (512 bins, about 470 Hz each), stored at 0.5 dB resolution.
- **rxd's signal reports:** what its finder reported, once a second.

A second sweep (`--sweep mw`) covers medium wave in five views. It is kept
apart because a station may filter medium wave out. `--setup FILE` stores a
short description of the station (filters in line, antenna) in every
recording, so runs with and without a filter can be told apart.

The power can go at any time: a file is written whole or not at all, and a
restart carries on the sweep. The recordings stay out of git, at about
10 MB an hour.

## Labels: from the band plan, never the shape

A track is one signal followed second to second. Each track is labelled from
its frequency alone, using the US band plan and practice (`signals.label()`):

| Where | Label |
|---|---|
| WWV, ±1 kHz of 5, 10, 15 MHz | AM |
| CB channels 1–35, ±1.5 kHz | AM (36–40 are where CB SSB lives: unlabelled) |
| Medium wave (530–1700 kHz), carrier on the 10 kHz raster, ≥ 2 kHz wide | AM |
| Shortwave broadcast bands, carrier on the 5 kHz raster, ≥ 2 kHz wide | AM |
| Phone segments, 1.5–4.5 kHz wide | LSB on 75/40 m, USB on 20 m and up |
| AM calling frequencies in the phone segments (3.885, 7.290, 14.286 MHz, ±3 kHz margin) | none: AM is legal there |
| CW segments, under 1 kHz wide | CW |
| Digital windows (FT8, FT4, JS8, WSPR …) | none: a mode of its own |
| Anything else | none |

Because the label never looks at the shape, the shape can be tested against
it. The labels are not perfect. Someone running AM in a phone segment, or a
CW signal in the phone band, gets the wrong label. Over enough tracks those
are noise, not bias.

## Features

All features are in Hz and dB, so they mean the same at any FFT size. Each is
measured over the track's whole life, relative to the noise floor of each
frame (the frame's 20th percentile) (`signals.features()`).

| Feature | What it measures | Why it should separate |
|---|---|---|
| `width_hz` | Width where the time-averaged spectrum stands 6 dB over the floor | AM ≈ 6–10 kHz, SSB ≈ 2.4–3 kHz, CW < 500 Hz |
| `carrier_db` | Strongest bin over the median of the rest | AM has a carrier; SSB suppresses it |
| `carrier_sd_db` | How much that bin moves, frame to frame | A carrier holds still; a voice peak doesn't |
| `mirror` | Correlation of the spectrum left of the peak with the right, mirrored | AM's sidebands are mirror images; SSB has one |
| `tilt` | Power-weighted position across the width, −1 low edge … +1 high | Voice energy sits near the suppressed carrier: high edge for LSB, low for USB |
| `duty` | Share of frames it stands 6 dB over the floor | AM's carrier never stops; speech and keying do |
| `level_sd_db` | How much its total power moves | Speech and keying swing; a carrier doesn't |
| `peak_sd_hz` | How far its strongest bin wanders | A carrier or CW note stays put; a voice's formants move |

## The model

Gaussian naive Bayes (`analyse.py`). For each class *c* and feature *f*, fit
the mean μ<sub>cf</sub> and standard deviation σ<sub>cf</sub> over that
class's labelled tracks. Two features are log-transformed first so each class
is closer to normal: width as log₁₀(max(*w*, 100)) and peak wander as
log₁₀(1 + *s*). Each σ has a floor (`SD_FLOOR`), so a class seen only a few
times can't claim certainty.

A track with features *x* scores, for each class,

  score(*c*) = log P(*c*) + Σ<sub>f</sub> [ −½ ((*x<sub>f</sub>* − μ<sub>cf</sub>) / σ<sub>cf</sub>)² − log σ<sub>cf</sub> ]

which is the log of P(*c*) · Π<sub>f</sub> N(*x<sub>f</sub>*; μ<sub>cf</sub>,
σ<sub>cf</sub>) without the constant. The highest score wins.

"Naive" means the features are treated as independent given the class. They
aren't, for example duty and level spread. That costs calibration, so the
scores are not true probabilities. It costs little in which class wins, and
the model stays small enough to read: two numbers per feature per class, in
`results/profiles.json`.

The prior P(*c*) is flat in the check below, so the check measures the shapes
alone. Used in rxd, the prior is where the band plan comes back in: below
10 MHz LSB is far likelier than USB.

## How it's checked

The check leaves one recording out at a time: fit on all the other
recordings, then classify the tracks of the one left out. A station heard for
three minutes gives several tracks, and they must never be on both sides of
the fit. rxd's own call on each track is scored on the same tracks: the kind
its finder reported most often over the track's life.

## Results

First run, 2026-12-02: two hours in one evening (CST), 36 usable recordings,
225 labelled tracks (AM 102, LSB 59, USB 36, CW 28). The current numbers are
always in `research/signals/results/report.md`.

| | Profiles | rxd 0.6.5 |
|---|---|---|
| AM / LSB / USB / CW | 153 of 225 (68%) | 76 of 225 (34%) |
| AM / SSB / CW (sidebands merged) | 195 of 225 (87%) | 76 of 225 (34%) |

What the data says so far:

- **AM vs SSB vs CW is in the shape.**
  - Duty: AM 0.94 ± 0.15, voice and CW about 0.5.
  - Mirror: up to 1 for AM, 0 for SSB.
  - Carrier steadiness: σ 3.3 dB for AM, 5–6 dB for SSB.
  - CW: 28 of 28 right.
- **The sideband is barely in the shape.** Tilt leans the way the physics
  says (LSB +0.15, USB −0.13), but the spread (±0.3) swamps it: 35 of 59 LSB
  tracks were called USB. The sideband should come from the band plan, which
  is what the prior is for.
- **rxd 0.6.5 calls most things CW.** It called 48 of 102 AM tracks and 29 of
  59 LSB tracks CW. Its finder often reports a narrow piece of a wider signal
  (a carrier alone, one formant), and narrow means CW or carrier. This
  comparison is a little unfair to rxd: it scores rxd's most frequent call,
  while a listener may have heard rxd settle on the right one later.

## What's next

- **More data.** Collection runs around the clock now. The first run had one
  recording each for CB and WWV 5, few on 17 m and none usable on 15 m or
  10 m, all on one evening's propagation.
- **Use it in rxd.** Score the finder's signals against `profiles.json`, with
  the band plan as the prior. Then the sideband comes from frequency, and AM
  vs SSB vs CW comes from shape.
- **Join a signal's pieces before classifying them,** so a carrier and its
  sidebands are one signal, not three.
