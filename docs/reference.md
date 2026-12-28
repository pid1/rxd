# rxd reference

The details behind the [README](../README.md): who owns what, the layout,
releases, `radio` and its profiles, the band plan, the JS8 decoder, the DSP,
the measurements, the station map, Find and its maps, and the tests. Installing is in
[install.md](install.md), the station file in [station.md](station.md) and
the HTTP API in [API.md](API.md).

## The pieces

- **`rxd PROFILE`** is the daemon, one profile at a time, as the systemd user
  unit `rxd@PROFILE`.
- **`radio`** switches profiles (`radio js8`, `radio wspr-20m`), saves the
  tuning, and resumes each profile where it was left.
- **An HTTP API** controls it: [API.md](API.md), version 1, under
  `/api/v1/`.

It needs only Python 3.11 with numpy and scipy; librtlsdr and libpulse are
loaded with ctypes.

## The station file

Everything that makes one receiver different from another is in
`/etc/rxd/station.json`, not in the code: the callsign and grid, the RTL-SDR's
serial number, the upconverter (a Ham It Up, say: its offset, and whether its
switch is one a person flips), the audio sink, and the station's own profiles
(local repeaters, broadcast stations). Every key is optional; with no file rxd
is a generic receiver. With a GPS behind gpsd, rxd takes the grid from it
when it has a steady fix. [station.md](station.md) has the schema.

## Who owns what

rxd is the receiver and nothing else. Setting up a particular machine
belongs to that machine's own provisioning, which for the ClockworkPi
uConsole it was written on is [pid1/rx](https://github.com/pid1/rx).

| rxd (this repository) | the machine (pid1/rx, for the uConsole) |
|---|---|
| rxd, `radio`, the browser UI, `rxd-tui`, js8.py, callsign_db.py | the station file and `/etc/rxd/rxd.env` it writes |
| `install.py`: the code, the `rxd@.service` user unit, radio's completion | installing a pinned rxd release, checked by SHA-256, and caching it for offline re-runs |
| the JSC word table fetch (pinned commit and SHA-256) and the callsign database download, as the user | the firewall (port 8073 to the LAN and tailnet only) |
| the weekly callsign database build and its `data-callsigns` release | wsprd's package (`wsjtx`) and its apt pin, chrony and GPS, the RTL-SDR's udev rules and DVB blacklist |
| the HTTP API and its versions | i3, the mesh radios (`radio mesh` comes from rx as a `radio-mesh` extension), offline map tiles, everything else |

`radio` takes extensions: `radio CMD ARGS...` runs `radio-CMD` from PATH
when CMD isn't a profile, so a machine can add commands of its own.

## Layout

```
rxd/            the daemon and its modules: rxd.py, js8.py, callsign_db.py,
                radio.py, station.py, location.py, hd.py; find.py, locate.py,
                maps.py and simwalk.py, for Find
clients/web/    the browser UI (one file)
clients/tui/    rxd-tui
completions/    radio's bash completion
install.py      the installer
scripts/        release.py (the release tarball), version.sh
tests/          python3 -m unittest discover tests
docs/           API.md, station.md, install.md, reference.md, screenshots/
```

rxd's version is `VERSION` in `rxd/rxd.py`, the one place it's set: the
status reports it, and the release workflow refuses a tag that doesn't match.

## Releases

A tag `vX.Y.Z` runs `.github/workflows/release.yml`: the tests, then
`scripts/release.py`, which builds `rxd-X.Y.Z.tar.gz` and its `.sha256`, and
publishes them as the GitHub release. The tarball is reproducible: built from
git's files at the tag, never the working tree, with fixed owners, modes,
times and gzip header, so `python3 scripts/release.py --ref vX.Y.Z` anywhere
gives the same bytes as the published one.

## Radio

`radio` is one command per setup. `radio NAME` stops whatever is running and
brings NAME up ready to listen. Profile names tab-complete.

```bash
radio                 # list; * marks the active profile
radio wspr-20m        # switch
radio off             # stop rxd
radio resume          # bring the active profile back (at login, say)
radio save            # keep the current tuning in the active profile
radio save NAME       # ... or as a new profile
radio reset NAME      # back to the default
radio show NAME       # print a profile
radio help
```

- **A profile is tuning only:** the dial frequency, demodulator and its
  settings, audio sink, the RTL-SDR's settings, and what rxd decodes
  (`"decoder": "js8"` or `"wspr"`). The decoders and the browser/TUI stream
  take the audio before the volume, so the volume is only the speaker's.
- **The speaker starts muted:** rxd starts with volume 0 on every start,
  switch and resume, whatever the profile says. `POST /api/v1/tune
  {"volume": V}` (the web UI's Unmute or the Manual slider, or rxd-tui)
  turns it up until rxd next starts. rxd-tui on the same machine turns it up
  again after a switch if you were listening. A profile's `volume` is
  ignored, and `radio` neither saves one nor keeps an old one.
- **Each one resumes:** switching saves the profile being left, into
  `~/.config/rxd/radio/NAME.json`. The defaults are in `radio` and the station
  file, and are only starting points.
- **Stations, channels and digital bands stay themselves:** a station from the
  station file, a CB, GMRS/FRS or NOAA weather channel, and a JS8 or WSPR band
  keep their frequency and mode (a JS8 band may sit up to 20 kHz off its usual
  dial). Tuned away from it, leaving it saves nothing into it, and `radio save
  cb19` refuses (save under a new name instead); on it, its gain, squelch and
  audio are saved as any profile's are. `vhf`, `uhf` and the profiles you save
  yourself resume wherever they were tuned.
- **rxd reads only NAME.json:** `radio` writes the merged profile there
  before it starts `rxd@NAME`. Edit it while it plays and
  `systemctl --user kill -s HUP rxd@NAME` re-reads it.
- **The upconverter:** profiles use `"offset": "auto"`, so below the
  station's `upconverter.below_hz` the signal goes through the upconverter
  and above it not, including when you retune live. `"Ham-It-Up"` or `"None"`
  pins it. If its switch is one a person flips, rxd asks which way it is
  (below), and `radio` asks you to flip it before a profile on the other side.

### JS8 and WSPR on every band

One JS8 and one WSPR profile per band, on the standard dial (USB). 40 m keeps
the names `js8` and `wspr`; `js8-40m` and `wspr-40m` are aliases. The dials
were checked 2026-11-06 against JS8Call-improved 3.0.3's default list
(`JS8_Main/FrequencyList.cpp`) and WSJT-X's (`models/FrequencyList.cpp`).

| Band | JS8 dial, MHz | WSPR dial, MHz |
|---|---|---|
| 2190 m | — | 0.136000 |
| 630 m | — | 0.474200 |
| 160 m | 1.843500 | 1.836600 |
| 80 m | 3.578000 | 3.568600 |
| 60 m | 5.363000 | 5.364700 |
| 40 m | 7.078000 (`js8`) | 7.038600 (`wspr`) |
| 30 m | 10.130000 | 10.138700 |
| 20 m | 14.078000 | 14.095600 |
| 17 m | 18.104000 | 18.104600 |
| 15 m | 21.078000 | 21.094600 |
| 12 m | 24.922000 | 24.924600 |
| 10 m | 28.078000 | 28.124600 |
| 6 m | 50.318000 | 50.293000 |
| 2 m | 144.178000 | 144.489000 |

- Older JS8 lists have 1.842 on 160 m and no 60 m; the current one moved
  160 m to 1.8435 and added 5.363.
- WSJT-X lists no 60 m WSPR. 5.3647 is where WSPRnet's 60 m spots are: in
  the first week of November 2026 wspr.live had about 552,000 there and
  190,000 on the older 5.2872.

Also built in: `ghostnet` (JS8 GhostNet, 7.107 MHz), `vhf` (146.52 MHz FM),
`uhf` (446.0 MHz FM), and three runs of channels: NOAA weather WX1 to WX7
(`noaa`, which `wx1` also names, then `wx2` to `wx7`; 162.400 to 162.550
MHz, NFM 12.5 kHz), GMRS and FRS 1 to 22 (`gmrs1` to `gmrs22`, NFM 12.5 kHz)
and CB 1 to 40 (`cb1` to `cb40`, 26.965 to 27.405 MHz on the usual irregular
plan, AM 10 kHz; below 30 MHz, so through the upconverter). The plain
`radio` list folds each run of channels into one line unless one of them is
active or saved; `radio --all` lists every one, and Tab completion offers
them all. Local ones go in the station file.

### Band plan

rxd chooses the JS8 or WSPR band itself when its **band plan** is on Auto
(the Digital view of the browser UI, `a` in `rxd-tui`, or
`POST /api/v1/bands {"plan": "auto"}`). On Manual it stays put. Picking a
band yourself, from a picker or with `radio NAME`, sets it to Manual, and so
does tuning by hand (a frequency or a mode), so Auto never takes the radio back
from someone using it. A first start on a voice or music profile is Manual too.

- **With internet** it ranks the bands by Albireo's calculated band
  conditions from albireo.cygnusstrategy.com (SFI, A and K, day and night per
  band group, from NOAA SWPC data and ITU-R models; free, no key, and rxd
  sends no location), NOAA SWPC's solar flux and K index if Albireo doesn't
  answer. It fetches at most every
  45 minutes, with a 10 s timeout, and caches them on disk. It combines them
  with the sun at the station's grid (day, gray line or night) and with what
  rxd has heard on each band at this hour.
- **Without internet** it scans the bands it hasn't heard at this hour, at
  least two WSPR slots or the scan time each (6 minutes by default), keeps
  the counts, and then picks the band that heard the most. What it hears,
  per profile and UTC hour, is kept in `~/.local/share/rxd/bands.json` and
  counts for half as much every 14 days.
- **Bands:** every band is enabled by default, 2190 m and 630 m included
  (Win's call, 2026-11-06: no assumptions about antennas); turn off the ones
  without an antenna under *Bands and timing*.
- **An upconverter with a manual switch:** rxd can't see the switch, so a
  person says which way it is ([station.md](station.md#the-switch)). Until
  someone has, after every start-up, Auto is paused: no scanning, no hopping,
  nothing learned. Then it uses only bands on the side confirmed ("Only
  BYPASS bands: 6 m, 2 m"), and never learns while the tuning needs the other
  side, on Manual too. It never picks a band across the switch: nobody is
  there to flip it.
- **Switching** goes through `radio NAME`. A switch waits for a WSPR slot's
  decode to finish, and stays put unless another band scores 15 % better.
  The re-check interval is 30 minutes by default.
- **State:** settings in `~/.config/rxd/bands.json`; where the plan is in
  `~/.local/share/rxd/bandplan.json`; the last conditions in
  `~/.local/share/rxd/conditions.json`. `RXD_BANDS=off` in `/etc/rxd/rxd.env`
  turns it off; `RXD_ALBIREO`, `RXD_SWPC_FLUX` and `RXD_SWPC_KP` point its
  fetches elsewhere.

### WSPR

A WSPR profile records each two-minute slot from rxd's own audio, from the
even minute, and runs `wsprd` on it. Spots come from `GET /api/v1/wspr`, and
wsprd's `ALL_WSPR.TXT` is kept in `~/.local/share/rxd/wspr/`.

- **Reporting** to WSPRnet is on by default, as the station file's `call`
  at its grid (the GPS's, when it has one: [station.md](station.md)); without both rxd decodes but doesn't report, and its status
  says why. Spots that can't be sent wait (up to 2000) for the next slot.
  `POST /api/v1/tune {"wspr_report": false}` turns it off, and `radio` saves
  the choice with the profile.

JS8 and WSPR profiles warn when chrony says the clock isn't synchronised:
both modes' slots tolerate about 2 s of clock error and fail silently past
it.

### rxd by hand

```
rxd js8                       # ~/.config/rxd/radio/js8.json, to its sink
rxd js8 --audio stdout | ...  # raw s16le mono 48 kHz
rxd js8 --iq FILE             # cu8 IQ from a file (or - for stdin), not a dongle
rxd js8 --iq synth --audio null --http 127.0.0.1:8083
                              # no dongle: noise plus a tone, for testing
rxd js8 --iq synth:walk --audio null
                              # no dongle and no GPS: a simulated Find search
rxd --version
```

A profile's `rtl.gain_db` wins over `rtl.gain`, SDR++'s index into the
tuner's gain table, and `rtl.ppm` corrects the dongle's crystal. SIGHUP
re-reads the profile; SIGINT or SIGTERM stops.

## JS8, decoded by rxd (rxd/js8.py)

A JS8 profile (`"decoder": "js8"`) decodes JS8 in rxd. Receive only:
nothing here transmits.

- **Recording:** like WSPR, from the audio before squelch and volume,
  resampled to 12 kHz, in slots by the system clock with up to 2.5 s of
  audio either side. A slot is dropped if the dial moves or the audio stalls
  during it.
- **Decoding:** in a separate `js8.py --serve` process at nice 10, so a busy
  band can't starve the DSP thread. `"js8_submodes"` picks the speeds: normal
  (15 s), fast (10 s), turbo (6 s) and slow (30 s). The default is normal,
  fast and slow.
- **Stages:** candidates from a quarter-symbol spectrogram scored against
  the three Costas arrays; each one mixed to baseband from one FFT of the
  slot, then timed to 1/24 symbol and tuned to 1/16 tone; Rician soft bits;
  belief propagation on LDPC(174,87), all candidates at once; CRC-12. Decoded
  signals are subtracted and the slot is searched again.
- **Output:** `ALL.TXT` (frames) and `DIRECTED.TXT` (messages) under
  `~/.local/share/rxd/js8/`, in JS8's usual log formats, each rolled over to
  `.1` past 8 MB. `/api/v1/js8` tails that DIRECTED.TXT, so its lines keep their
  shape, and history survives a restart.
- **Status:** `js8_decoder`: state (waiting, recording or decoding), the last
  slot's decode, message, CPU and wall-clock counts, skipped slots, the
  error, and whether the JSC table is installed. It is null on other
  profiles.

Two places where rxd's lines differ from JS8Call's DIRECTED.TXT, both on
purpose:
- The offset column is the sending station's. JS8Call writes its own
  transmit offset there.
- Heartbeats and CQs keep their grid, for the station map.

### Compressed text and the JSC table

Heartbeats, CQs, directed commands and SNR reports, callsigns (compound ones
too), grids and uncompressed (Huffman) data frames all decode without help.
Most free text is sent compressed with JS8's "JSC" code, which needs its
262,144-word table. In 1,135 frames heard on 40 m, 214 (19%) needed it;
every message with free text contains such frames.

- **Origin and licence:** the table is JS8Call's, in its `jsc_map.cpp`
  (GPL-3, © 2018 Jordan Sherer), so nothing of it is in rxd.
- **Fetched at install:** install.py downloads that file from the original
  js8call repository at a fixed commit (v2.2.0-ga, `JSC_SOURCE_URL` in
  js8.py, 6,296,397 bytes), checks its SHA-256 (`JSC_SOURCE_SHA256`), and
  runs `js8.py --jsc-import-source FILE` as the user.
- **Imported:** the importer is rxd's own code. It writes
  `~/.local/share/rxd/js8/jsc_map.txt` (`$RXD_JSC` overrides), with the
  source's SHA-256 beside it in `jsc_map.txt.sha256`, so a later run skips
  the download when the table is current.
- **Safe to fail:** a failed download, check or parse keeps whatever table
  is already there. rxd reads the table when it starts, and works without
  one: those words show as `……`.
- **Same everywhere:** the same table, entry for entry, is in the js8call
  repository's later main and in JS8Call-improved v3.0.3
  (`JS8_JSC/JSC_map.cpp`, laid out differently), and JS8Call 2.2.0's own
  program carries it too.

### Sources and licences

No JS8Call or WSJT-X code is used or translated.
- **ft8_lib** by Kārlis Goba (MIT, github.com/kgoba/ft8_lib, its 2018 FT8 v1
  commits) is the source for the (174,87) generator matrix, the bit order on
  the air and the CRC-12 polynomial.
- **The sparse parity checks** were derived from that generator here, as the
  87 lowest-weight words of the code's dual. test_js8 checks them.
- **JS8's own protocol constants** are facts about the protocol, taken from
  JS8Call 2.2's behaviour and its GPL source as the only specification: the
  Costas arrays, symbol lengths and start delays, the CRC's XOR with 42, the
  frame layouts, the callsign, group, command and CQ tables, and the Huffman
  code. They were checked by decoding real signals off the air and by
  reproducing JS8Call's text for 1,129 of 1,135 frames in its ALL.TXT. The
  other 6 differ only in padding.
- **The JSC decompressor** is (s,c)-dense coding (Brisaboa et al., 2003),
  with JS8's parameters: 4-bit digits, s = 7, c = 9, and a space flag after
  each word.
- **Ordered-statistics decoding** (Fossorier and Lin, 1995) is a second try
  for the few strongest candidates that belief propagation fails on.

### Checked against JS8Call (2026-11-06, 40 m, 7.078 MHz)

JS8Call 2.2.0, the desktop application, and rxd decoded the same audio for
17 minutes, 13:03 to 13:20 UTC, rxd live and JS8Call from rxd's audio output.
JS8Call stamps each ALL.TXT decode with the start of the slot *before* the
one it was sent in. Its DIRECTED.TXT write times and the synced clock show
rxd's slot is the right one, so frames were compared a slot apart.

| | JS8Call | rxd | Both | Recall |
|---|---|---|---|---|
| Frames, live (an earlier build) | 68 | 60 | 58 | 85% |
| Frames, the same audio decoded again (this build) | 67 | 64 | 61 | 91% |
| Messages, as in DIRECTED.TXT (this build) | 36 | 38 | 33 | 92% |

- **Frames only rxd decoded** (3 to 5) are real: heartbeat replies JS8Call
  missed, and frames JS8Call caught in a neighbouring slot.
- **False decodes:** none seen, and none in 200 slots of pure noise.
- **What rxd misses** is mostly at -18 to -23 dB, signals more than 1 s
  early, or symbols hit at the slot's edges.
- **Agreement:** rxd's SNR reads about 2 dB above JS8Call's, and its dt
  0.2 s below.

### CPU on the uConsole

CM4, Python 3.11.2, numpy 1.24.2, scipy 1.10.1, at nice 10, from the 13:03
recording:

| Submode | Mean (max) per slot | Share of one core |
|---|---|---|
| normal | 2.35 s (2.91 s) | 15.6% |
| fast | 1.28 s (2.55 s) | 12.8% |
| turbo | 1.09 s (1.23 s) | 18.2% |
| slow | 1.32 s (1.52 s) | 4.4% |

Live, decoding normal, fast and slow with an earlier and cheaper build, the
decoder process used 25% of one core and rxd 17% (its DSP included). For
comparison, JS8Call on the same audio used 63% for its `js8` decoder and
12.5% for its window.

On synthetic slots with white noise, decoding is certain down to -18 dB SNR
in 2500 Hz and about half the time at -20 dB.

## How it works

- **Tuning:** the dongle runs at 240 kS/s (1.2 MS/s for WFM). It tunes 50 kHz
  below the signal (250 kHz for WFM) to stay clear of the DC spike, and a
  software mixer covers moves of up to 100 kHz without retuning the dongle.
- **Demodulation:** an 81-tap anti-alias filter, decimation to 48 kHz, and a
  255-tap complex band-pass filter for 200 Hz to 200 Hz plus the bandwidth on
  one sideband. The opposite sideband is 60 dB down in the tests.
- **AGC:** uses the profile's SDR++ attack and decay figures.
- **Threads:** a reader thread, a DSP thread and a bounded queue between them.
  Blocks that don't fit in the queue are dropped and counted in the status.
- **SIGHUP** re-reads the profile.

## Automatic gain and audio clean-up

- **Auto RF gain** (`AutoGain`, on unless a profile sets `rtl.gain_auto: false`)
  steps through the dongle's gain table from the raw IQ: clipped bytes, RMS
  and the band's noise floor from the spectrum, against the 8-bit ADC's own
  floor. It aims for a floor 6-13 dB over the ADC's (the antenna sets the
  noise, not the ADC) without clipping or an RMS over -10 dBFS. After a start
  or a retune of a MHz or more it settles in a few jumps, then moves at most
  every 5 s; under JS8 or WSPR only in the gap between slots, unless the
  signal overloads or is far too low. `POST /api/v1/tune {"gain_db": X}` sets it
  by hand and turns auto off; `{"gain_auto": true}` turns it back on. Status
  has `gain_auto`, `gain_db` (the gain in use) and `gain_loop` (state,
  reason, floor, margin, RMS, clip fraction, steps).
- **Audio clean-up** (`AudioFx`) is for listening only: the uConsole speaker
  and the phone/TUI stream. The JS8 and WSPR decoders get the audio
  untouched. Stages, each an `audio_*` tune
  field and reported under status `audio`: `audio_squelch` (an NFM noise
  squelch, off while a level squelch is set), `audio_filter` (hum and DC; on
  NFM a 300-3500 Hz voice band, which also takes out sub-audible tones and
  the discriminator's hiss), `audio_nr` (spectral subtraction; `null` means by
  mode, on except WFM), `audio_norm` (loudness to -20 dBFS RMS, -20 to +12 dB)
  and `audio_limit` (soft limiter). `audio_auto: false` bypasses them all. A
  profile may carry them as `"audio": {"nr": false, ...}`.

## Measured on the uConsole (CM4, 2026-11-05)

| | CPU |
|---|---|
| 30 s of 240 kS/s IQ from a file, as fast as it runs | 5.0 CPU-s, about 16% of one core in real time, including startup |
| DSP thread, live, on a JS8 profile (before rxd decoded JS8) | 25% of one core |
| SDR++Brown today, for comparison | about 220% |

numpy's OpenBLAS thread pool must be held to one thread, and rxd does this
itself. With the default pool a live run sat at 131% CPU.

## Station map and the callsign database

The Digital view's map plots the JS8 and WSPR stations heard, at their grid
square's centre, on offline tiles. Nothing is looked up online while rxd
runs.

- **`GET /api/v1/stations?hours=24`** (up to 720): one station per mode and
  call, with `grid`, `lat`, `lon`, `km` from the station's grid, best and last SNR,
  and `src`. That is `heard` when the station sent its grid, else the
  callsign database's `addr`, `zip` or `country`. `me` is this station, and
  `no_grid` counts those that couldn't be placed.
- **Grids heard** come from WSPR spots and from JS8 heartbeats and CQs, read
  from rxd's JS8 logs (DIRECTED.TXT and every frame in ALL.TXT). They are
  kept in `~/.local/share/rxd/grids.json` (`$RXD_GRIDS`), so a station that
  sent its grid once is placed when heard again.
- **`GET /api/v1/tiles/Z/X/Y.png`** serves offline tiles: `$RXD_TILES`, or
  the tree meshtastic-ui keeps in `~/.portduino/default/maps/` (pid1/rx
  installs OpenStreetMap's, zoom 1-6). `GET /api/v1/tiles/info.json` says
  what's there. With none, the map draws grid squares only.
- **The callsign database** places stations that never send a grid:
  - US calls come from FCC licence addresses, geocoded at build time to a
    6-character grid, with ZIP centroids as the fallback.
  - Everyone else comes from cty.dat prefixes, at their country's centre.
  - It keeps only call, grid, precision and state or entity.
- **How it is built and installed:** a weekly GitHub workflow
  (`.github/workflows/callsigns.yml`) builds it with `callsign_db.py update`
  and publishes it as this repository's `data-callsigns` release.
  install.py runs `callsign_db.py install` as the user. That
  downloads it only when its published SHA-256 changed, checks it and
  swaps it into `~/.local/share/rxd/callsigns.sqlite` (`$RXD_CALLSIGNS`). A
  failure keeps the database already there.
- **`callsign_db.py lookup CALL`** says what it knows.

## Find

Find locates a fixed transmitter by carrying the receiver around. Tune to it,
start a search, and walk or drive. There is nothing to point and no need to
stop. From a shell it's `radio find start`, `radio find` (how it's going),
`radio find stop`, `resume`, `discard` and `radio find export FILE.gpx`.

### How it works

1. **Measuring** (`find.py`). About ten times a second rxd takes the channel's
   level and subtracts the RF gain, so strengths compare across the whole
   search. A search sets the gain itself: an overloaded reading is worthless,
   so it steps down at once and up slowly. The channel's noise is taken from
   the spectrum beside it, to tell when the target is off the air; those
   readings count for nothing.
2. **When and where.** USB transfers are short during a search (34 ms), and a
   sample's time comes from counting samples, not from when Python saw them.
   Each reading is placed between the GPS fixes on either side of it.
3. **The likely area** (`locate.py`, a process of its own at low priority).
   Strength falls with the log of distance, and terrain and buildings move it
   about by some unknown amount. Every place the transmitter could be, out to
   100 km, is scored by how well one that stays put explains all the readings.
   Its power, how fast strength falls (an exponent of 2 to 4) and how rough the
   terrain is are averaged over, never guessed. The outline is the smallest
   area holding 90% of the probability, and the core the same for 50%.

### How far to trust it

Places near each other fade together, so they aren't separate evidence.
Readings are averaged over cells of ground (20 m on a walk, up to 200 m on a
drive), and how alike two cells are is taken to fall off with the distance
between them, over 100 m to 3 km: that length is averaged over too. The model
is then believed three quarters as much as it asks to be, as real ground won't
match it. Simulated searches, 60 to a row, over terrain the estimator isn't
told about (a 4 or 8 dB spread, varying over 40 m walking and 200 m driving, or
three times that for "long hills"):

| | held the target, all stages | after 2 km or 20 km: middle miss, area | at the end (5 km or 50 km) | held at the end |
|---|---|---|---|---|
| Walk, 4 dB | 97% | 365 m, 294 km² | 25 m, 0.012 km² | 88% |
| Walk, 8 dB | 99% | 693 m, 969 km² | 89 m, 0.36 km² | 97% |
| Walk, long hills, 4 dB | 96% | 448 m, 256 km² | 20 m, 0.007 km² | 92% |
| Walk, long hills, 8 dB | 95% | 623 m, 318 km² | 68 m, 0.049 km² | 93% |
| Drive, 4 dB | 99% | 3.5 km, 633 km² | 142 m, 0.48 km² | 97% |
| Drive, 8 dB | 98% | 5.2 km, 3210 km² | 383 m, 2.2 km² | 98% |
| Drive, long hills, 4 dB | 96% | 4.5 km, 1730 km² | 284 m, 0.52 km² | 95% |
| Drive, long hills, 8 dB | 87% | 6.9 km, 5430 km² | 703 m, 22 km² | 95% |

**The area starts out very large** and stays so for the first kilometre or two
of a walk: a strong transmitter far off and a weak one nearby look the same
until the strength has changed a good deal. While that's so the answer is
marked `vague`. Where it wasn't, the area held the target about 90% of the time
(84 to 90% in the roughest country).

**Cities count as rough ground.** Buildings block and reflect a signal as hills
and woods do, so downtown streets behave like the 8 dB rows, and open farmland
or low suburbs like the 4 dB ones. There is nothing to set: how rough it is
shows in the readings. Telling the estimator beforehand that ground is rough
gained nothing. Telling it that ground is open made the area up to 45% smaller
partway through a search, but when that was wrong, what it claimed was right
76% of the time instead of 84%.

The weak spot is a drive's first few kilometres in rough country: there it held
the target 65 to 78% of the time, and can settle on a nearby hilltop until more
readings correct it. And a walk alone can't tell 70 km from 30: for something
that far off, drive. `python3 tests/test_locate.py --coverage 60` prints the
whole table. Real ground has yet to be tried.

What helps: go past the target on more than one side. A straight street leaves
two answers, one on each side of it, and both are drawn.

What it can't do: follow a transmitter that moves, tell two on one frequency
apart, or fix a frequency that's busy with others. The RF gain steps are the
tuner's nominal ones, and are a decibel or so off.

One estimate takes about 0.1 s for a 5 km walk or a 50 km drive on a desktop
Mac; a CM4 is several times slower. It's asked at most every 5 s, or
three times as long as the last one took.

### Its file

A search is `~/.local/state/rxd/find/ID.jsonl` (`$RXD_FIND`), written as it
goes and synced, so a flat battery costs a few seconds. It holds precise
positions ([station.md](station.md#the-grid-and-the-gps)). Only the current
search is shown; older files stay until someone deletes them.

### Maps for it

Look at Find's maps before you leave: `radio maps add NAME --center LAT,LON
--miles N`, or Preload maps in the web UI: a box to drag and resize over real
towns and roads, up to 200 miles a side. `radio maps` lists the areas and `radio
maps remove NAME` deletes one; `--estimate` says how big one would be.

- **Street** maps are OpenStreetMap's, as vector tiles, cut out of a
  [Protomaps](https://docs.protomaps.com/basemaps/downloads) daily build with
  range requests: rxd reads the parts of the archive an area needs, as
  `pmtiles extract` does. OpenStreetMap's own tile server doesn't allow
  offline use and is never used.
- **Terrain** and **satellite** are USGS Topo and USGS Imagery from The
  National Map, up to zoom 16, US only.
- **Politely:** one area at a time, at most four requests at once, retries that
  back off (and wait as long as the server asks), a User-Agent that says what
  it does and not who for, and a limit of 20000 USGS tiles an area.
- **Detail by size:** every street and trail at any size. Buildings, and the
  closest terrain and satellite zooms, are around the middle of a larger area
  (docs/API.md has the sizes). All three layers around Kansas City come to about:

  | Miles across | Street | Terrain | Satellite | All | Time |
  |---|---|---|---|---|---|
  | 25 | 40 MB | 76 MB | 88 MB | 200 MB | 5 min |
  | 50 | 57 MB | 104 MB | 121 MB | 280 MB | 7 min |
  | 100 | 93 MB | 135 MB | 157 MB | 380 MB | 10 min |
  | 200 | 164 MB | 178 MB | 208 MB | 550 MB | 13 min |

  Streets alone are a minute or less at any size.
- **Only when asked:** two things fetch. A download, and Preload maps while
  it's open: rxd fetches the street tiles on screen there, 48 at most at a time,
  and keeps the last 1500 (some 60 MB) in `overview/`. Neither happens during a
  search: a download waits. Looking at a map anywhere else never fetches
  anything, and the browser only ever asks rxd.
- **Where:** `~/.local/share/rxd/maps` (`$RXD_MAPS`), a directory an area,
  named for a hash of its name. A 4 km square of downtown Kansas City with all
  three layers was 339 tiles, 10.3 MB and 18 s.

### Without a radio

`rxd PROFILE --iq synth:walk --audio null` simulates a search, with a GPS:
someone walks the streets around a hidden transmitter, in hilly country, from
when a search starts. `synth:drive` drives. `,seed=N` picks another place and
walk, and `,pace=14` goes 14 times faster than real life. The transmitter's
position is logged at the start. Its searches are kept apart from real ones, in
`~/.local/state/rxd/find-synth`, and its grid is never saved.

## Tests

```
python3 -m unittest discover tests
```

On Python 3.11 with numpy 1.24 and scipy 1.10 (Debian bookworm's), as CI
runs them. They cover the DSP (block-invariant filtering, sideband
rejection, the passband, AM, WFM and AGC), retuning, the HTTP API and its
versions, profiles and `radio`, the station file, the installer (into a
temp prefix, offline), the release tarball, the band plan, the map, both
clients, Find (a simulated walk through the whole chain, and how often the
area holds the target), the map downloads (from a made-up server), and the JS8
decoder on synthesized slots (all four speeds, several
SNRs, offsets and times, overlapping signals, noise alone). Real recordings
hold other stations' callsigns, so they stay out of git:
`RXD_JS8_REAL=DIR` runs the decoder over a directory of them. Nothing in the
tests reaches the network, and none of them reads the machine's own
station file.

`test_e2e_web.py` and `test_e2e_tui.py` use both clients as a person does: a
real rxd on a synthesized receiver (tests/live.py), the page in headless
Chrome (tests/browser.py, no packages needed) and rxd-tui in a terminal of its
own, moving between stations, modes, bands and views. The page's tests need
Chrome or Chromium, on `PATH` or at `$CHROME`, and are skipped without it.
`RXD_E2E=1` fails instead of skipping, and `RXD_E2E=0` leaves all of them out;
they take several minutes, so CI runs them in jobs of their own. One group:

```
cd tests && python3 -m unittest test_e2e_web.Manual
```

A new feature needs the same: see AGENTS.md.

## Not done yet

- **I/Q correction:** none yet. A strong signal mirrored around the tuner
  frequency could leak in at roughly -30 to -40 dB.
- **Signal strength:** `l STRENGTH` is uncalibrated: dBFS + 73.

## Licence

BSD-3-Clause ([LICENSE](../LICENSE)). The JSC word table rxd fetches at
install is JS8Call's (GPL-3) and is never in this repository.
