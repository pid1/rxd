# Signal profiles: results

40 recordings, 960 tracks, 225 labelled by the band plan.

Labelled tracks by class: AM 102, LSB 59, USB 36, CW 28

## Leave one recording out

Profiles (shape only, flat prior): **153 of 225 right (68%)**.

| label \ called | AM | LSB | USB | CW | right |
|---|---|---|---|---|---|
| AM | 80 | 1 | 9 | 12 | 80 of 102 |
| LSB | 7 | 16 | 35 | 1 | 16 of 59 |
| USB | 0 | 7 | 29 | 0 | 29 of 36 |
| CW | 0 | 0 | 0 | 28 | 28 of 28 |


rxd 0.6.5's rules on the same tracks: **76 of 225 right (34%)**.

| label \ called | AM | CW | LSB | USB | carrier | right |
|---|---|---|---|---|---|---|
| AM | 20 | 48 | 22 | 3 | 9 | 20 of 102 |
| LSB | 2 | 29 | 25 | 0 | 3 | 25 of 59 |
| USB | 1 | 23 | 0 | 9 | 3 | 9 of 36 |
| CW | 0 | 22 | 0 | 0 | 6 | 22 of 28 |


## The fit (all labelled tracks)

| feature | AM mean ± sd | LSB mean ± sd | USB mean ± sd | CW mean ± sd |
|---|---|---|---|---|
| width_hz (transformed) | 3.62 ± 0.29 | 3.44 ± 0.1 | 3.43 ± 0.11 | 2.86 ± 0.14 |
| carrier_db | 15.8 ± 6.3 | 7.56 ± 5.4 | 6.81 ± 3.5 | 3.07 ± 3.6 |
| carrier_sd_db | 3.3 ± 1.5 | 6.07 ± 2.6 | 5.4 ± 2.9 | 5.35 ± 2.2 |
| mirror | 0.355 ± 0.46 | 0 ± 0.05 | 0 ± 0.05 | 0 ± 0.05 |
| tilt | -0.0204 ± 0.5 | 0.152 ± 0.31 | -0.129 ± 0.28 | -0.014 ± 0.43 |
| duty | 0.943 ± 0.15 | 0.488 ± 0.26 | 0.541 ± 0.24 | 0.52 ± 0.25 |
| level_sd_db | 2.75 ± 1.1 | 4.6 ± 2.3 | 3.94 ± 1.9 | 5.02 ± 1.8 |
| peak_sd_hz (transformed) | 1.68 ± 1.2 | 2.48 ± 0.82 | 2.8 ± 0.28 | 0.71 ± 1 |
