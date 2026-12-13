"""find: locate a fixed transmitter by carrying the receiver around.

rxd measures the channel it's tuned to about ten times a second, places each
reading between two GPS fixes, and works out where one transmitter that stays
put would explain them all. Nothing is pointed and nobody stops: the person
walks or drives, and the likely area forms (locate.py does that part).

This file holds the measuring side and the search itself:

  SampleClock   when a sample was received, from counting samples
  FindGain      the RF gain during a search: clipping is avoided first
  Meter         a block's channel level -> a strength that gain doesn't move

PRIVACY: precise positions exist here and in the search's own file, only for
a search someone started. GET /api/v1/status never has one (docs/API.md).
"""
import collections
import math

import numpy as np


# ------------------------------------------------------------ the sample clock

class SampleClock:
    """Says when each sample was received, from a running count of them.

    Each USB transfer arrives a little after its last sample was taken, by a
    delay that jitters with the machine's load but never goes below a floor.
    So the earliest arrivals tell the time: one is kept per second, and a
    line through the last minute of them gives the offset and the dongle's
    true rate. Samples lost in the dongle make every later arrival late for
    good, and are found that way. Times are time.monotonic()'s.
    """

    WINDOW = 60          # seconds of one-second floors kept
    MAX_PPM = 200e-6     # no RTL-SDR's crystal is further off than this
    LOST_S = 0.020       # later than the line by this, two seconds running: samples were lost

    def __init__(self, rate):
        self.reset(rate)
        self.lost = 0    # samples found missing

    def reset(self, rate):
        self.rate = float(rate)
        self.floors = collections.deque(maxlen=self.WINDOW)   # (count, lateness) per second
        self.cur = None      # [second, count, lateness] being gathered
        self.late = 0        # seconds running that came in late
        self.line = None     # (count0, lateness at count0, lateness per sample)

    def add(self, count, t):
        """A transfer ending at sample number count arrived at time t."""
        late = t - count / self.rate
        sec = int(t)
        if self.cur is not None and sec != self.cur[0]:
            self._second(self.cur[1], self.cur[2])
            self.cur = None
        if self.cur is None:
            self.cur = [sec, count, late]
        elif late < self.cur[2]:
            self.cur[1:] = [count, late]
        if self.line is None or not self.floors:
            self.line = (self.cur[1], self.cur[2], 0.0)

    def _at(self, count):
        c0, l0, slope = self.line
        return l0 + slope * (count - c0)

    def _second(self, count, late):
        if self.floors:
            over = late - self._at(count)
            self.late = self.late + 1 if over > self.LOST_S else 0
            if self.late >= 2:   # the line before the gap no longer tells the time
                self.lost += int(round(over * self.rate))
                last = self.floors[-1]
                self.floors.clear()
                self.floors.append(last)
                self.late = 0
        self.floors.append((count, late))
        c = np.array([f[0] for f in self.floors], float)
        y = np.array([f[1] for f in self.floors], float)
        c0, slope = c[-1], 0.0
        if len(c) >= 10:
            slope = float(np.polyfit(c - c0, y - y[-1], 1)[0])
            slope = min(max(slope, -self.MAX_PPM / self.rate), self.MAX_PPM / self.rate)
        self.line = (c0, float(np.median(y - slope * (c - c0))), slope)

    def time_of(self, count):
        """When sample number count was received, or None before any arrived."""
        if self.line is None:
            return None
        return count / self.rate + self._at(count)


# ---------------------------------------------------------------- the RF gain

class FindGain:
    """The gain during a search. Not AutoGain's aim (the best audio): here a
    clipped reading is nearly worthless and a gain step costs accuracy, as no
    tuner's steps are exactly what they say. So it steps down at once when the
    converter nears full scale, up only after a quiet spell, and leaves a wide
    band between where nothing moves.

    The converter's own noise is about -50 dBFS over the whole band, so UP
    keeps what the antenna hears well above that.
    """

    DOWN, UP = -14.0, -34.0     # dBFS over the whole band, block RMS
    AIM = -24.0                 # where a step down, or a big step up, should land
    CLIP = 1e-5                 # fraction of I/Q values at full scale
    QUIET_S = 3.0               # this long under UP before stepping up

    def __init__(self, gains):
        self.gains = sorted(set(float(g) for g in gains))
        self.quiet = None       # (since, loudest block) while under UP

    def index(self, gain):
        return int(np.argmin([abs(g - (gain or 0.0)) for g in self.gains]))

    def nearest(self, gain):
        """The step the dongle is really on when asked for gain."""
        return self.gains[self.index(gain)] if self.gains else float(gain or 0.0)

    def observe(self, rms, clip, gain, t):
        """The gain to step to after a block at time t, or None to stay."""
        if not self.gains:
            return None
        i = self.index(gain)
        g = self.gains
        if rms > self.DOWN or clip > self.CLIP:
            self.quiet = None
            if i == 0:
                return None
            want = g[i] - max(rms - self.AIM, 6.0)
            lower = [x for x in g[:i] if x <= want]
            return lower[-1] if lower else g[0]
        if rms >= self.UP:
            self.quiet = None
            return None
        since, top = self.quiet or (t, rms)
        self.quiet = (since, max(top, rms))
        if t - since < self.QUIET_S or i + 1 >= len(g):
            return None
        top = self.quiet[1]
        self.quiet = None
        higher = [x for x in g[i + 1:] if top + x - g[i] <= self.AIM]
        return higher[-1] if higher else None


# --------------------------------------------------------------- the strength

Reading = collections.namedtuple("Reading", "t db on clipped")


class Meter:
    """One block's measurements -> a Reading, or None for a block to skip.

    db is the channel's level (dBFS) less the gain it was received with, so
    a gain step doesn't look like the target moving. on says the channel
    stands clear of the noise; clipped, that db is only a lower bound.
    """

    ON_DB, OFF_DB = 6.0, 4.0    # over the channel's noise
    CLIPPED = 1e-4              # fraction of I/Q values at full scale
    OVERLOAD = -5.0             # dBFS over the band: compressed, if not yet clipping
    SETTLE_S = 0.05             # after a retune or a gain step

    def __init__(self, gains, gain):
        self.rule = FindGain(gains)
        self.gain = self.rule.nearest(gain)
        self.valid_from = 0.0   # blocks that began before this aren't what they seem
        self.on = False

    def disturbed(self, t):
        """Tuning or gain changed at time t: skip what was received before."""
        self.valid_from = max(self.valid_from, t + self.SETTLE_S)

    def block(self, start, dur, level_db, floor_db, rms_db, clip):
        """A block received from start for dur seconds. floor_db is its
        channel's noise on level_db's scale, or None when unknown."""
        if start < self.valid_from:
            return None
        if floor_db is not None:
            self.on = level_db - floor_db >= (self.OFF_DB if self.on else self.ON_DB)
        return Reading(start + dur / 2, level_db - self.gain, bool(self.on),
                       bool(clip > self.CLIPPED or rms_db > self.OVERLOAD))

    def step(self, rms_db, clip, start):
        """The gain to change to after this block, or None."""
        if start < self.valid_from:
            return None
        new = self.rule.observe(rms_db, clip, self.gain, start)
        return None if new is None or new == self.gain else new


def channel_noise(bins, rate, width):
    """The noise in width Hz of the captured band, in dBFS, from its spectrum
    (rxd's, whose every bin is the power the whole band would have at that
    density): the 20th percentile, without the filter's edges or the DC spike."""
    b = np.asarray(bins, float)
    n = len(b)
    if n < 40:
        return None
    e, mid = n // 10, n // 2
    floor = float(np.percentile(np.concatenate([b[e:mid - 6], b[mid + 6:n - e]]), 20))
    return floor + 10 * math.log10(min(1.0, width / rate))
