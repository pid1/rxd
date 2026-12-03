# Signal profiles: results

75 recordings, 2286 tracks, 587 labelled by the band plan.

Labelled tracks by class: AM 297, LSB 155, USB 42, CW 93

## Leave one recording out

Profiles (shape only, flat prior): **372 of 587 right (63%)**.

| label \ called | AM | LSB | USB | CW | right |
|---|---|---|---|---|---|
| AM | 223 | 4 | 25 | 45 | 223 of 297 |
| LSB | 19 | 22 | 113 | 1 | 22 of 155 |
| USB | 0 | 5 | 36 | 1 | 36 of 42 |
| CW | 2 | 0 | 0 | 91 | 91 of 93 |


rxd 0.6.5's rules on the same tracks: **186 of 587 right (32%)**.

| label \ called | AM | CW | FM | FT4 | LSB | USB | carrier | right |
|---|---|---|---|---|---|---|---|---|
| AM | 53 | 139 | 2 | 0 | 71 | 4 | 28 | 53 of 297 |
| LSB | 2 | 89 | 0 | 0 | 53 | 0 | 11 | 53 of 155 |
| USB | 1 | 25 | 0 | 0 | 0 | 12 | 4 | 12 of 42 |
| CW | 0 | 68 | 0 | 10 | 2 | 0 | 13 | 68 of 93 |


## The fit (all labelled tracks)

| feature | AM mean ± sd | LSB mean ± sd | USB mean ± sd | CW mean ± sd |
|---|---|---|---|---|
| width_hz (transformed) | 3.56 ± 0.38 | 3.47 ± 0.11 | 3.43 ± 0.11 | 2.84 ± 0.15 |
| carrier_db | 14 ± 7.6 | 7.29 ± 5.4 | 6.46 ± 3.6 | 1.9 ± 2.9 |
| carrier_sd_db | 3.71 ± 2 | 5.46 ± 2.3 | 5.46 ± 2.7 | 5.4 ± 1.8 |
| mirror | 0.31 ± 0.46 | 0 ± 0.16 | 0 ± 0.05 | 0 ± 0.05 |
| tilt | -0.077 ± 0.47 | 0.146 ± 0.33 | -0.113 ± 0.28 | -0.0376 ± 0.32 |
| duty | 0.862 ± 0.24 | 0.509 ± 0.25 | 0.538 ± 0.23 | 0.486 ± 0.25 |
| level_sd_db | 3.17 ± 1.5 | 3.97 ± 2 | 4.02 ± 1.9 | 5.16 ± 1.5 |
| peak_sd_hz (transformed) | 1.58 ± 1.2 | 2.63 ± 0.75 | 2.67 ± 0.65 | 0.532 ± 0.96 |
