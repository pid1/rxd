# Signal profiles: research

How rxd's signal finder should tell AM from LSB from USB from CW, worked out
from recordings instead of written by hand. None of this folder is installed;
rxd only ever reads the fitted profiles it produces.

| File | What it is |
|---|---|
| `collect.py` | Runs beside rxd (on the receiver), steps it through HF places (`SWEEP`) and records every spectrum it makes, with what its finder said, one `.npz` per dwell. Takes the radio. Numpy only. |
| `signals.py` | Joins the finder's reports into tracks, labels each from its frequency and the band plan alone (`label()`), and measures its shape over its life (`features()`). |
| `analyse.py` | Fits a profile per mode, checks it by leaving one recording out at a time beside rxd's current rules, and writes `results/`. |
| `results/samples.csv` | Every track: where, when, label, what rxd called it, features. Small, and enough to redo the fit without the recordings. |
| `results/profiles.json` | The fit. |
| `results/report.md`, `results/features.png` | The check, and each feature's spread by mode. |

The recordings themselves (about 10 MB an hour) stay out of git.

## Run it

On the receiver (it retunes rxd; nobody should be listening, and the Ham It Up
on UPCONVERT, since every place is below 30 MHz):

```bash
python3 collect.py --out ~/signals/data --hours 2 --dwell 180
```

Then wherever there is numpy, scipy and matplotlib:

```bash
python3 analyse.py ~/signals/data
```

Or, to copy new recordings from the receiver, refit, and land the new
`results/` on main through a pull request in one go (it waits for CI before
merging):

```bash
PYTHON=python-with-numpy research/signals/update.sh USER@RECEIVER
```

## The method

See `docs/signal-classification.md` for the features, the labels and the
math, and what the results say.
