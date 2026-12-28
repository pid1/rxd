# rxd HTTP API, version 1

rxd is controlled over HTTP. Everything the two reference clients (the browser
UI and `rxd-tui`) do, they do through this API, so any client can do it too.

- **Address:** `--http HOST:PORT`, else `$RXD_HTTP`, else `127.0.0.1:8073`.
  `--http off` turns HTTP off.
- **No authentication.** Anyone who can reach the port can tune the radio.
  Keep it on 127.0.0.1, or behind a firewall that admits only your own
  network.
- **Bodies** are JSON (`Content-Type: application/json`), one object, answered
  with one JSON object and a newline. A field this page doesn't list may be
  added in a later rxd of the same API version; ignore what you don't know.
- **Times** are UTC. Frequencies are Hz, on the **dial's** scale: on USB a
  signal 1500 Hz up in the audio is 1500 Hz above the dial.

## Versions

- **The prefix:** every endpoint is under `/api/v1/`, the tiles too
  (`/api/v1/tiles/...`).
- **The old paths** (`/api/status`, `/tiles/...` and so on, without `v1`) are
  aliases kept for older clients. They answer exactly as `/api/v1/` does, and
  will go away in a later release. New clients use `/api/v1/`.
- **Another version** (`/api/v2/...`) answers `404` with
  `{"error": "this rxd speaks API version 1 (/api/v1/)", "api_version": 1}`.
- **In the status:** `api_version` (1) is the API, and `version` is rxd's own
  release (`0.3.0`). A client checks `api_version` and says plainly when it
  doesn't understand the rxd it reached. Both reference clients do.
- **The policy:**
  - A new endpoint or a new field in a response is not a new version.
  - A new optional request field isn't either.
  - Removing or renaming anything, changing what a field means or its type,
    or refusing a request that used to work is a new version: `/api/v2/`.
    rxd then keeps `/api/v1/` working for at least one release, and its
    changelog says when it goes.

## Errors

| Code | Means | Body |
|---|---|---|
| 200 | Done | the result |
| 202 | Accepted, happening now (a profile switch, a map download) | `{"switching": NAME}`; the maps document |
| 400 | The request is wrong: an unknown field, a value out of range, bad JSON | `{"error": "why"}` |
| 409 | Not without a person: a profile across the upconverter's switch needs it confirmed; or there's no switch to confirm. Also an action that doesn't fit what's going on, in Find and the maps | `{"error": "why"}` (and `needs`, `position` for a profile) |
| 404 | No such endpoint, tile or API version; or no web UI installed | `{"error": "why"}` (and `api_version` for a version) |
| 429 | Too many audio listeners (4) | `{"error": "4 clients are already listening"}` |
| 503 | Not available now: no spectrum yet, no band plan, `radio` couldn't be run | `{"error": "why"}` |

## GET /api/v1/status

What rxd is doing. Clients poll it, about twice a second.

| Field | Type | Meaning |
|---|---|---|
| `api_version` | int | This API's version: 1 |
| `version` | string | rxd's release, `X.Y.Z` |
| `profile` | string or null | The profile rxd is playing |
| `freq` | number | The dial, Hz |
| `mode` | string | `USB`, `LSB`, `AM`, `FM` or `WFM` |
| `bandwidth` | number | Hz |
| `gain_db` | number or null | The RF gain in use, dB |
| `gain_auto` | bool | Automatic RF gain on |
| `gain_loop` | object | Automatic gain's state: `state`, `reason`, `floor_db`, `margin_db`, `rms_dbfs`, `clip`, `steps`, `cpu` |
| `gains` | list of numbers | The tuner's gain steps, dB |
| `volume` | number | 0 to 4; the speaker only, never the decoders or `/audio`. 0 (muted) whenever rxd starts, whatever the profile says |
| `squelch` | number or null | Level squelch, dBFS; null is off |
| `squelch_open` | bool | Audio passing now |
| `audio` | object | Listening clean-up: `auto`, `nr`, `nr_setting` (null is by mode), `filter`, `norm`, `limit`, `squelch`, `active` (the stages running), `squelch_open`, `norm_gain_db`, `cpu` |
| `offset_mode` | string | `auto`, `Ham-It-Up` or `None` |
| `upconverter_hz` | number | The upconverter offset in use now; 0 when the signal goes direct |
| `upconvert_below_hz` | number | Where `auto` stops upconverting |
| `upconverter` | object or null | The upconverter's switch, below; null when the station has no upconverter |
| `speaker` | object or null | rxd's own speaker (0.7.1): `host`, the name of the machine it is on, so a client on that machine can control it rather than play the stream beside it. null when rxd plays on none |
| `sdr` | object or null | The dongle in use (0.7.1): `serial`, `wanted` (the one asked for; null for any), `fallback` (true: `wanted` isn't plugged in and this is the station's [fallback](station.md#the-fallback-dongle)) and `reason` (then a sentence for the clients to show, else null). null when rxd isn't on a dongle |
| `level_dbfs` | number or null | Channel level |
| `tuner_hz` | number | Where the tuner is, RF |
| `offset_hz` | number | The software mixer's offset from it |
| `view_hz` | number or null | Browsing: where the captured band was asked to centre (`view`), or null (0.6.3) |
| `sample_rate` | int or null | Tuner sample rate |
| `dsp_cpu` | number | Share of one core the DSP thread uses |
| `blocks`, `dropped` | int | IQ blocks processed, and dropped for lack of time |
| `error` | string or null | The last error, said plainly |
| `running` | bool | |
| `decoder` | string or null | `js8`, `wspr` or null |
| `station` | object | Below |
| `wspr` | object or null | WSPR decoding, below; null unless `decoder` is `wspr` |
| `js8_decoder` | object or null | JS8 decoding, below; null unless `decoder` is `js8` |
| `clock` | object | `synced` (bool, null when chrony can't say), `source` (`GPS`, `network` or null), `offset_s` |
| `band_plan` | object or null | The band plan's status (see `GET /api/v1/bands`); null when it isn't running, as on the fallback dongle |
| `listeners` | int | Audio streams open |
| `hd` | object | HD Radio on a WFM profile, below |

**`upconverter`**: `name`, `switch` (true: a person flips it), `needs`
(`upconvert` or `bypass`: the side the tuning needs now), `position` (the
switch as a person last confirmed it: `upconvert`, `bypass`, or `unknown`
when nobody has since the machine started; null with no switch),
`confirmed_at` (ISO time, or null), `why` (why it's unknown, or null) and
`ok` (it's confirmed on the side needed, or there's no switch). Clients show
it in words ("Ham It Up: ✓ BYPASS (confirmed 14:02)") and, while it's
`unknown`, ask which way it is. See [station.md](station.md#the-switch).

**`station`** comes from the station file ([station.md](station.md)) and the
GPS: `call` and `grid` (null when not set), `missing` (what to set, only when
either is null), `file` (the file read, or null for none), `upconverter` (null,
or `{"name", "hz", "below_hz", "switch"}`; `switch` true means a person must
flip it, so clients show which way it should be) and `problems` (what was
wrong with the file, or with the saved GPS grid). Where `grid` comes from:

| Field | Type | Meaning |
|---|---|---|
| `grid` | string or null | The grid in use: WSPRnet's `rgrid`, the map's centre and distances, and the band plan's sun |
| `grid_source` | string or null | `gps` (a live fix rxd accepted), `gps-saved` (the last one, saved), `station` (the station file's `grid`) or null (none) |
| `grid_reason` | string | One sentence for the clients to show: "EN52lk from GPS (10 satellites)", "EN52lk from station config: GPS has no fix". When a GPS grid differs from the station file's it ends "; station config says EM12" |
| `default_grid` | string or null | The station file's `grid` (`$RXD_GRID` wins) |
| `saved_grid` | string or null | The last GPS grid rxd accepted, kept across restarts |
| `gps` | object | The GPS, below |

**`station.gps`**: `state` (`fix`, `no fix`, `rejected`, `off` or
`unavailable`), `reason` (a plain sentence: "GPS position rejected: the
receiver's NMEA reports a placeholder position; using its binary fix
instead"), `satellites` (used, or null), `accuracy_m` (whole metres, or null),
`source` (`ubx`, the receiver's binary fix, `tpv`, gpsd's NMEA-derived one,
`synthetic`, under `--iq synth:walk`, or null) and `gpsd` (HOST:PORT, or null when off). `fix` with no `gps`
`grid_source` means the fix is new: it's used once it holds one grid square
for 3 minutes. No precise position is ever in the status: only grids. (Find has
one, at [its own endpoints](#get-apiv1find), while a search someone started is
running or kept.)

**`wspr`**: `state` (`waiting`, `recording` or `decoding`), `slot` and
`decoding` (ISO times), `last` (`{"slot", "spots"}`), `error`, and `report`:
`enabled`, `call`, `grid`, `sent`, `pending`, `online`, `error`, or `reason`
when it can't report. `grid` is the station's grid at the moment, which a GPS
fix can change while rxd runs; each spot is reported with the grid it was
heard at. `set_aside` (added in 0.6.1): false decodes kept out of the spots,
the map, the band plan and WSPRnet, `{"count", "recent"}`, `recent` the last
five as `{"time", "call", "grid", "snr", "dbm", "freq", "why"}`. A spot is set
aside only when no transmitter could have sent it: a callsign no country
issues (by its form, and by cty.dat's prefixes when the callsign database is
installed) or a power WSPR can't encode.

**`js8_decoder`**: `engine` (`rxd`), `version`, `submodes`, `state`, `slot`,
`last`, `error`, `skipped`, `cpu_pct`, `jsc` (the JSC word table is
installed), `log` (the DIRECTED.TXT path).

**`hd`**: HD Radio (NRSC-5), decoded by
[nrsc5](https://github.com/theori-io/nrsc5) run as a separate program.

A WFM profile plays analog at once. When the spectrum shows HD's digital
sidebands, rxd starts nrsc5. Once nrsc5 has held sync with clean audio for a
few seconds, rxd crossfades to HD1, lined up with the analog. Any fault fades
straight back to analog. Each fallback doubles the wait before HD returns
(4 s up to 64 s), so a fringe station doesn't flap. HD2 and up are
digital-only: silent without HD. The block is always present, with `state`
`off` when HD isn't possible.

| Field | Type | Meaning |
|---|---|---|
| `state` | string | `off`, `no signal`, `acquiring`, `digital` or `analog fallback` |
| `reason` | string | One plain sentence: "Playing HD Radio.", "Analog: lining HD up with analog.", "Back on analog: nrsc5 lost sync.", "HD Radio: nrsc5 not installed" |
| `available` | bool | HD can run on this profile (WFM, turned on, nrsc5 installed) |
| `enabled` | bool | The profile's HD setting (`radio save` keeps it) |
| `station_enabled` | bool | The station file's `hd` setting ([station.md](station.md)) |
| `program` | int | The program chosen: 0 is HD1, 1 is HD2 ... (`radio save` keeps it) |
| `programs` | list | The station's audio programs: `{"program", "name" ("HD1"), "type" (a program type such as "Jazz", or null)}`. Empty until nrsc5 has heard the list |
| `station`, `slogan` | string or null | The station's name and slogan, as broadcast |
| `title`, `artist`, `album` | string or null | What the chosen program is playing |
| `mer_db` | object or null | Modulation error ratio, `{"lower", "upper"}` dB, one per sideband |
| `ber` | number or null | nrsc5's bit error rate (before error correction) |
| `synced` | bool | nrsc5 is in sync now |
| `clean_s` | number | In `digital`, how long it has played; otherwise how long the signal has been clean toward the hold |
| `hold_s` | number | How long it must stay clean before HD plays |
| `sidebands` | object or null | The detector: `present`, `lower_db` and `upper_db` (each sideband over the floor), `floor_db` |
| `running` | bool | nrsc5 is running |
| `analog_delay_s` | number | How far the analog is delayed to line up with HD. 0 when HD comes out ahead, as it usually does; then the HD is held back instead |
| `hd_lead_s` | number or null | How far nrsc5's audio runs ahead of the same audio on analog; negative is behind |
| `dropped`, `bad_frames` | int | IQ blocks nrsc5 couldn't take, and audio frames it filled with silence |

A client shows `state` in words, not by colour alone, and doesn't show
`clean_s` as a ticking age.

## POST /api/v1/tune

Changes tuning now. Any of these fields; the answer is the new status.

| Field | Type | Limits |
|---|---|---|
| `freq` | number, Hz | 100 kHz to 1.7 GHz |
| `mode` | string | `USB`, `LSB`, `AM`, `FM`, `WFM` (any case) |
| `bandwidth` | number, Hz | over 0 |
| `gain_db` | number | dB, set on the dongle as its nearest gain step; turns automatic gain off |
| `gain_auto` | bool | |
| `volume` | number | 0 to 4; the speaker's, until rxd next starts (it always starts at 0) |
| `squelch` | number or null | -150 to 0 dBFS; null turns it off |
| `wspr_report` | bool | report WSPR spots to WSPRnet |
| `hd_program` | int | 0 (HD1) to 7 (HD8): the HD Radio program; changing it restarts nrsc5 |
| `hd_enabled` | bool | HD Radio on this profile |
| `view` | number or null | Browsing (0.6.3): centre the captured band here, Hz on the dial's scale, while the dial keeps playing. rxd slides it only as far as the dial stays inside the band (20 to 100 kHz from its centre; 150 to 400 kHz on WFM; HD Radio doesn't slide). null: back to the dial. Each change retunes the receiver: send it once a gesture ends, not on every step of it (the browser UI draws browsing and zoom itself from the spectra it has, and asks once, 0.6.5) |
| `audio_auto`, `audio_filter`, `audio_norm`, `audio_limit`, `audio_squelch` | bool | |
| `audio_nr` | bool or null | null: by mode (on, except WFM) |

An unknown field, or a value out of range, is `400` and changes nothing.
`radio save` keeps the tuning in the profile.

## GET /api/v1/spectrum

The captured band, about 10 times a second (each the average of every FFT in its ~100 ms block): `bins` (512 numbers, dB),
`start_hz` and `stop_hz` (the band's edges), `dial_hz`, `passband`
(`[low, high]` Hz, what is demodulated), `seq`, and `block` (the IQ block it was made from). All on the dial's scale.
`503` until the first one is ready.

`signals` (0.6.2): what's on the band, recomputed about twice a second from
the last few seconds: each a run of FFT bins that has stood 6 dB over the
noise floor at least a fifth of the time. The band's edges are left out. Each signal:
`lo_hz`, `hi_hz` (its extent, splatter included), `center_hz`, `peak_hz`
(its strongest bin), `carriers_hz` (0.6.3: up to four carriers, local peaks
8 dB over the signal's median and 3 kHz apart, strongest first; two channels
bridged by splatter keep one each), `snr_db`, `active` (the fraction of the
time it was on), `on` (on air now), `kind` (`AM`, `FM`, `WFM`, `LSB`, `USB`,
`CW`, `carrier` (0.6.4: a narrow line always on: an AM station with nobody
talking, or on no channel the receiver's own spur), or inside a digital
mode's window `FT8`, `FT4`, `JS8` or `WSPR`), `tune` (`{"freq", "mode",
"bandwidth"}`: the tuning that plays it) and `sure` (0.6.4: the kind's share
of the votes). The kind is settled over the signal's history, not its latest
shape: each look votes, votes fade with a 60 s half-life, and the kind
changes only when another holds 60 % of them; a signal unheard for 120 s is
forgotten and judged afresh. Steady one-bin spurs are no longer left out;
they are `carrier`s (0.6.4). The
bandwidth is the mode's standard (USB/LSB 2.8 kHz, AM 10 kHz, FM 12.5 kHz,
WFM 150 kHz, CW 0.5 kHz, digital 3 kHz), never the width measured (0.6.3;
0.6.2 used the width). A client that knows a channel plan names and tunes a
signal on one as that channel; the browser UI does.

## GET /api/v1/profiles

`radio`'s profiles: `{"active": NAME, "profiles": [...]}`, each with `name`,
`description`, `freq`, `mode`, `upconvert` (bool: through the upconverter),
`js8` (bool), `decoder`, `band` (`"40m"` or null), `plan` (bool: the band plan
may pick it), `group`, `bandwidth` (Hz; 0.6.2) and `saved` (bool: has saved state). `503` when `radio`
can't be run.

`group` (added in rxd 0.6.0) is where a client lists the profile:
`Favorites` (the station file's own), `Ham calling` (`vhf`, `uhf`), `Weather`
(NOAA WX1 to WX7), `GMRS and FRS`, `CB`, `JS8` and `WSPR` (by decoder); a
profile saved under a new name with `radio save` is `Broadcast FM` (WFM),
`AM`, `JS8` or `WSPR` by what it is, else `Favorites`. A client meeting a
group it doesn't know lists it anyway, after the ones it does. An older rxd
sends no `group`; the browser UI then groups by mode as it used to.

## POST /api/v1/profile

`{"name": NAME}`: switch to profile NAME, through `radio NAME`. rxd stops and
the next one starts, so the answer is `202 {"switching": NAME}` and the
status stops answering for a few seconds. `400` for a name `radio` doesn't
list. A switch made this way puts the band plan on Manual, as does a `freq` or
`mode` sent to `/api/v1/tune` (0.7.2).

NAME already running (tuned away from it by hand, say) is retuned to its own
frequency, mode and bandwidth in place, with no restart: the answer is
`200` and the status, with `"retuned": NAME` (0.6.2; before, nothing changed).

**Across the switch.** When the upconverter has a switch a person flips and
NAME needs the other side from the position confirmed (or none is), add
`"switch": "upconvert"` or `"bypass"`, the side NAME needs, once the person
has flipped it: that confirms the new position, then rxd switches. Without
it the answer is `409` with a plain `error` ("fm-105.3 needs the Ham It Up on
BYPASS, and it's on UPCONVERT. Flip the switch, then send "switch":
"bypass" to confirm it."), `needs` and `position`, and nothing changes; a
`switch` that isn't the side NAME needs is `400`. The profile already up,
and stations with no such switch, need no `switch`. (This refuses what
rxd 0.4 did without asking, on purpose: it heard nothing.)

## POST /api/v1/switch

`{"position": "upconvert"}` or `{"position": "bypass"}`: a person says which
way the upconverter's switch is now. The answer is the new status. `400` for
anything else; `409` when the station's upconverter has no switch to
confirm, or there's no upconverter.

## GET /api/v1/js8?after=SEQ

JS8 messages decoded, from DIRECTED.TXT: `{"seq": N, "lines": [...]}`, each
line `{"seq", "time", "freq", "offset", "snr", "from", "to", "text"}`
(`time` is `YYYY-MM-DD HH:MM:SS` UTC, `freq` the dial). With `after` 0 or
missing, the last 200; else those numbered over `after`. Poll with the `seq`
you got back. `400` if `after` isn't a number.

## GET /api/v1/wspr?after=SEQ

WSPR spots: `{"seq": N, "lines": [...]}`, each `{"seq", "time" (ISO),
"snr", "dt", "freq" (Hz, the signal), "drift", "call", "grid", "dbm", "km",
"text"}`. On another decoder, `{"seq": 0, "lines": [], "decoder": ...}`.

## GET /api/v1/audio?rate=R

The demodulated audio as it plays, after squelch and clean-up but before the
volume: a stream that runs until either side closes it. On a WFM profile
playing HD Radio it is the HD audio (blended with analog, or HD2 and up),
in mono, the same as the speaker.

- **Rates:** 12000, 24000 (default) or 48000 Hz; another is `400`.
- **Format:** raw signed 16-bit little-endian, mono, no header
  (`Content-Type: application/octet-stream`, `X-Audio-Rate: R`,
  `X-Audio-Format: s16le; channels=1`). HTTP/1.0: no chunking, no length.
- **Listeners:** at most 4 (`429` past that). A client that stops reading
  for 10 s is dropped.

## GET /api/v1/bands, POST /api/v1/bands

The band plan, which picks the JS8 or WSPR band on Auto. `503` when it isn't
running (it runs only on a real dongle; `RXD_BANDS=on` forces it, `off` stops
it).

`GET` gives `config` (the settings below), `status` (as in the status's
`band_plan`: `plan`, `mode`, `phase`, `profile`, `band`, `reason`, `scan`,
`next_at`, `switching_to`, `bands`, `default_bands`, `dwell_min`,
`every_min`, `cross_side`, `side`, `side_limit`, `sun`, `conditions`,
`conditions_error`),
`all_bands`, and `profiles`: every band profile with `name`, `mode`, `band`,
`freq`, `upconvert`, `enabled`, `eligible`, `why_not`, `score`, `basis` and
`heard`.

With a switch a person flips, `phase` is `paused` (and `reason` "Paused:
confirm the Ham It Up's switch") while its position is unknown; `side` is the
position confirmed (`UPCONVERT` or `BYPASS`, null while unknown; without a
switch, the tuning's side), and `side_limit` says so on Auto ("Only BYPASS
bands: 6 m, 2 m"). A band across the switch has `why_not` "needs the Ham It
Up on BYPASS".

`POST` takes any of these and answers like `GET`:

| Field | Type | |
|---|---|---|
| `plan` | `auto` or `manual` | |
| `mode` | `wspr` or `js8` | |
| `bands` | list of bands, or null | null is the default: every band |
| `dwell_min` | number | 2 to 60: time on each band when scanning |
| `every_min` | number | 10 to 240: how often it looks for a better band |
| `cross_side` | bool | accepted and kept, but no longer has an effect: Auto never crosses a switch a person flips |
| `scan` | true | scan now |
| `switch` | `upconvert` or `bypass` | confirms the upconverter's switch on the way to Auto (see below) |

Turning Auto on (from Manual, or from any profile, an FM station included) or
changing `mode` sends rxd to the best band at once. With a switch a person
flips, if that band is across the switch (or the switch isn't confirmed),
nothing changes and the answer is `409`: `{"error", "mode", "needs", "band",
"profile", "position", "stay"}`, `needs` being the side the best band needs,
`position` the switch's confirmed position (`unknown` if nobody has said) and
`stay` the best band on the side it's on now (null if none). Send the same body
again with `"switch": needs` once it's flipped, or `"switch": position` to keep
it where it is and let Auto choose from that side's bands.

## GET /api/v1/stations?hours=H

Stations heard by JS8 and WSPR in the last H hours (default 24, at most 720),
for the map: `{"me": {"call", "grid", "lat", "lon"} or null, "hours": H,
"stations": [...], "no_grid": {"js8": N, "wspr": N}}`. Each station:
`call`, `mode`, `grid`, `lat`, `lon` (its grid square's centre), `km` from
this station (null when placed only by country), `snr` (best), `last` and
`last_snr`, `freq`, `dbm` (WSPR), `src` (`heard`: it sent its grid; `addr`,
`zip` or `country`: from the callsign database) and `region`. `400` for a bad
`hours`.

## GET /api/v1/tiles/Z/X/Y.png

Offline map tiles (Web Mercator z/x/y; `.png`, `.jpg` or `.webp`), from
`$RXD_TILES` or `~/.portduino/default/maps/<style>/`. Nothing is fetched from
the internet. `404` for a tile that isn't there, or any path outside the tile
tree. **`GET /api/v1/tiles/info.json`**: `available`, `zooms`, `min`, `max`,
`attribution`.

## GET /api/v1/find

A search for a fixed transmitter (how it works:
[reference.md](reference.md#find)). Someone starts it with whatever is tuned,
then walks or drives; rxd measures and works out where the transmitter
probably is. Everything is metric. Every key is always there.

```json
{"state": "running", "id": "20261213T201500Z", "hz": 146520000, "mode": "FM",
 "started": "2026-12-13T20:15:00Z", "elapsed_s": 1260.3, "distance_m": 1630.2,
 "readings": 12011, "seq": 540, "resumable": false, "target_on_air": true,
 "position": {"lat": 39.8421, "lon": -98.5897, "accuracy_m": 4.0, "time": "2026-12-13T20:36:00Z"},
 "heading": {"deg": 272.5, "source": "gps"},
 "signal": {"db": -61.1, "trend": "rising", "clipped": false},
 "area": {"km2": 0.31, "previous_km2": 0.52, "confidence": 0.9,
          "outline": [[[-98.59, 39.84], [-98.58, 39.84], [-98.58, 39.85], [-98.59, 39.84]]],
          "core": [[[-98.587, 39.843], [-98.585, 39.843], [-98.585, 39.845], [-98.587, 39.843]]],
          "center": {"lat": 39.8431, "lon": -98.5861}, "distance_m": 327.4,
          "bearing_deg": 70.2, "vague": false},
 "problems": []}
```

| Field | Type | Meaning |
|---|---|---|
| `state` | string | `idle` (no search), `running`, or `stopped` (over, and kept until it's discarded or another starts) |
| `id` | string or null | The search. A new one means: forget the old track |
| `hz`, `mode` | number, string | What it searches for. When idle, what's tuned now |
| `started` | string or null | ISO time |
| `elapsed_s`, `distance_m` | number | Time spent searching and ground covered, pauses left out |
| `readings` | number | Measurements taken, about ten a second |
| `seq` | number | The last point of the track, for `track?after=` |
| `resumable` | bool | `resume` would work |
| `target_on_air` | bool or null | Whether it's being heard now; null when there's nothing to say yet, or not running |
| `position` | object or null | The GPS's last fix, while running; null with none in 10 s |
| `heading` | object or null | Which way the receiver is *moving*, from the GPS. Null when standing still or when the fixes don't support one. It is never an old one, and never which way the device points |
| `signal` | object or null | `db`: the strength at the antenna in dBFS, whatever the RF gain, so it compares across the whole search. `trend`: `rising`, `falling`, `steady` or null. `clipped`: too strong to measure even at the lowest gain. Null when the target isn't heard |
| `area` | object or null | Where the target probably is; null until there's enough to say |
| `problems` | strings | What to show: no GPS fix, rxd tuned to something else, the clock not set... Empty when all is well |

**`area`**: `outline` holds the target with a probability of `confidence`, and
`core` with one of 0.5. Each is a list of closed rings of `[lon, lat]`. There
can be several pieces, and a ring inside another is a hole: fill with the
even-odd rule. `km2` is the size of the outline's area and `previous_km2` what it was
about a minute earlier, or null. It usually shrinks; it grows when new readings
contradict the old. `center` is the middle of the likeliest piece, and
`distance_m` and `bearing_deg` (from true north) are from the last position to
it. While `vague` is true they mean nothing yet: don't show them.

## POST /api/v1/find

`{"action": ACTION}`, answered with the document above.

| Action | Does |
|---|---|
| `start` | Starts a search on what's tuned now, and puts the band plan on Manual. One that was stopped gives way to it, and its file stays |
| `stop` | Ends it. The area and the track stay. RF gain goes back to what it was |
| `resume` | Carries on a stopped one, going back to its frequency and mode if they were changed |
| `discard` | Deletes the search and its file |

`400` for anything else in the body, `409` when the action doesn't fit the
state (`{"error": "why"}`), `503` when this rxd has no Find.

A running search is carried on when rxd restarts on the same profile within 12
hours.

## GET /api/v1/find/track?after=SEQ

`{"id", "seq", "points": [[seq, lat, lon, db, unix_time], ...]}`: the track
after point SEQ (default 0, all of it), oldest first. `db` is null where the
target was off the air. At most 5000 points come at once, and `seq` is the last
in the answer: ask again with it until `points` is empty. Points are a few
metres or a few seconds apart.

## GET /api/v1/find/export?format=geojson|gpx

The search as a file to keep (`Content-Disposition: attachment`): GeoJSON with
the track, the readings and the area, or GPX with the track and the likely
position. It holds precise positions. `409` when there is no search.

## GET /api/v1/maps

The map layers kept on this machine. Asking for them, or for a tile, never
fetches anything from the internet: only two `POST`s below do, `preload` and
`overview`.

```json
{"layers": [{"id": "default", "name": "Default", "available": true, "format": "png",
             "min": 1, "max": 6, "attribution": "© OpenStreetMap contributors"},
            {"id": "street", "name": "Street", "available": true, "format": "mvt",
             "min": 7, "max": 15, "attribution": "Protomaps © OpenStreetMap contributors"}],
 "areas": [{"name": "Town", "bbox": [-94.603, 39.082, -94.557, 39.118],
            "layers": ["street"], "bytes": 3148699, "complete": true,
            "detail": {"street": [{"zoom": 15, "bbox": [-94.603, 39.082, -94.557, 39.118]}]}}],
 "job": {"name": "Town", "done": 53, "total": 53, "error": null, "state": "done",
         "seconds_left": null}}
```

- **`layers`** always lists `default` (the tree `GET /api/v1/tiles/Z/X/Y.png`
  serves), `street`, `terrain` and `satellite`. `min` and `max` are the zooms
  there are, null when it isn't `available`; between areas there are gaps.
  `format` is `png`, `jpg` or `mvt`, but go by a tile's `Content-Type`: USGS
  mixes JPEG and PNG. **Show `attribution` wherever the layer is drawn**: the
  licences require it.
- **`areas`**: `bbox` is `[west, south, east, north]`. `complete` false means a
  download was interrupted: the same `preload` again carries on. `detail` is how
  far each layer's zooms reach: the first covers the whole area, from zoom 7 to
  its own, and each after it adds one closer zoom inside a smaller box around
  the middle.
- **`job`**: the download running, or the last one since rxd started, or null.
  `state` is `running`, `paused` (a search is running: nothing is downloaded
  during one), `done`, `failed` (`error` says why) or `cancelled`.
  `seconds_left` is a guess from how it has gone so far, null until there's
  something to go by.

## POST /api/v1/maps

| Body | Does |
|---|---|
| `{"action": "preload", "name", "center": [lat, lon], "km", "layers": [...]}` | Downloads a square `km` on a side, in the background: `202` and the document above |
| the same with `"height_km"` | A rectangle: `km` is its width, west to east, and `height_km` its height |
| the same with `"estimate": true` | Downloads nothing: `{"estimate": {"tiles", "bytes", "seconds", "layers": {LAYER: {"tiles", "bytes", "seconds", "min", "max", "detail"}}}}`. The bytes and seconds are guesses: cities run over, and open country under |
| `{"action": "cancel"}` | Stops the download, and removes the layers it was adding |
| `{"action": "cancel", "keep": true}` | Stops it and keeps what has come, as an area that isn't `complete` |
| `{"action": "delete", "name"}` | Deletes an area |
| `{"action": "overview", "bbox": [west, south, east, north], "zoom"}` | The towns and roads to pick an area on, below |

`name` is 1 to 60 printable characters, whatever the case; `km` and `height_km`
are 0.5 to 330; `layers` are `street`, `terrain` and `satellite`, the last two
in the US only. Adding layers to an area is a `preload` with the same name and
place, to within a few metres.

A larger area gets less detail over the whole of it, and the rest around its
middle. By its longer side, terrain and satellite have zoom 16 everywhere up to
16 km, 15 to 32 km, 14 to 64 km, 13 to 130 km, then 12; a zoom that isn't
everywhere is in the middle box of the size it goes up to. Streets have every
road and trail (zoom 14) at any size and buildings (15) up to 32 km or in the
middle 32 km. An area is at most 20000 terrain and satellite tiles, and 80000
street ones: near a limit the closest zooms are left out, and `detail` says so.

`overview` answers `{"overview": {"tiles": ["9/121/195"], "error": null}}`: the
street tiles of `zoom` (5 to 12) over `bbox` that are here now, at
`GET /api/v1/tiles/overview/Z/X/Y`. It first fetches those that aren't, 48 at
most in one box, and keeps them. When some can't be had, without internet or
during a search, it still answers `200` with the others, and `error` says why.
Ask only when a person is choosing an area. The attribution is `street`'s.

`400` for a bad request. `409` while another download or a search is running,
when the name is another place's, when the disk hasn't room, and for a cancel
with nothing to cancel.

## GET /api/v1/tiles/LAYER/Z/X/Y

A tile of a layer above, or of `overview` (Web Mercator z/x/y), as it was stored; an extension
(`.png`, `.jpg`, `.mvt`) is allowed and ignored. Street tiles are
`application/vnd.mapbox-vector-tile` in the Protomaps basemap schema, version
4, gzipped when the client accepts it. `404` for one that isn't here.

## GET /

The browser UI (`clients/web/index.html`), from `$RXD_WEB` or the copy
installed beside rxd. `404` when there is none. It is one file with no
external requests.

## Example

```bash
curl -s 127.0.0.1:8073/api/v1/status | python3 -m json.tool
curl -s -XPOST -d '{"freq": 7078000, "mode": "USB"}' 127.0.0.1:8073/api/v1/tune
curl -s -XPOST -d '{"position": "bypass"}' 127.0.0.1:8073/api/v1/switch
curl -s -XPOST -d '{"name": "wspr-20m", "switch": "upconvert"}' 127.0.0.1:8073/api/v1/profile
curl -s '127.0.0.1:8073/api/v1/js8?after=0'
curl -s -XPOST -d '{"hd_program": 1}' 127.0.0.1:8073/api/v1/tune   # HD2
curl -s '127.0.0.1:8073/api/v1/audio?rate=24000' | aplay -f S16_LE -r 24000 -c 1
```
