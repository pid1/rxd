# Signal profiles: results

56 recordings, 1561 tracks, 389 labelled by the band plan.

Labelled tracks by class: AM 170, LSB 111, USB 42, CW 66

## Leave one recording out

Profiles (shape only, flat prior): **280 of 389 right (72%)**.

| label \ called | AM | LSB | USB | CW | right |
|---|---|---|---|---|---|
| AM | 134 | 9 | 14 | 13 | 134 of 170 |
| LSB | 11 | 52 | 47 | 1 | 52 of 111 |
| USB | 0 | 11 | 30 | 1 | 30 of 42 |
| CW | 2 | 0 | 0 | 64 | 64 of 66 |


rxd 0.6.5's rules on the same tracks: **133 of 389 right (34%)**.

| label \ called | AM | CW | FM | FT4 | LSB | USB | carrier | right |
|---|---|---|---|---|---|---|---|---|
| AM | 31 | 73 | 2 | 0 | 42 | 3 | 19 | 31 of 170 |
| LSB | 2 | 63 | 0 | 0 | 39 | 0 | 7 | 39 of 111 |
| USB | 1 | 25 | 0 | 0 | 0 | 12 | 4 | 12 of 42 |
| CW | 0 | 51 | 0 | 4 | 0 | 0 | 11 | 51 of 66 |


## The fit (all labelled tracks)

| feature | AM mean ± sd | LSB mean ± sd | USB mean ± sd | CW mean ± sd |
|---|---|---|---|---|
| width_hz (transformed) | 3.64 ± 0.26 | 3.48 ± 0.1 | 3.43 ± 0.11 | 2.84 ± 0.15 |
| carrier_db | 15.7 ± 6.8 | 7.4 ± 5.7 | 6.46 ± 3.6 | 2.19 ± 3.2 |
| carrier_sd_db | 3.52 ± 1.5 | 5.24 ± 2.4 | 5.46 ± 2.7 | 5.26 ± 1.9 |
| mirror | 0.283 ± 0.46 | 0 ± 0.05 | 0 ± 0.05 | 0 ± 0.05 |
| tilt | -0.0651 ± 0.5 | 0.179 ± 0.31 | -0.113 ± 0.28 | -0.0294 ± 0.36 |
| duty | 0.921 ± 0.18 | 0.49 ± 0.24 | 0.538 ± 0.23 | 0.493 ± 0.26 |
| level_sd_db | 2.9 ± 1.1 | 3.76 ± 2.1 | 4.02 ± 1.9 | 5.04 ± 1.6 |
| peak_sd_hz (transformed) | 1.71 ± 1.2 | 2.66 ± 0.75 | 2.67 ± 0.65 | 0.501 ± 0.93 |
