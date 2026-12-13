"""find: locate a fixed transmitter by carrying the receiver around.

rxd measures the channel it's tuned to about ten times a second, places each
reading between two GPS fixes, and works out where one transmitter that stays
put would explain them all. Nothing is pointed and nobody stops: the person
walks or drives, and the likely area forms (locate.py does that part).

This file holds the measuring side and the search itself:

  SampleClock   when a sample was received, from counting samples
  FindGain      the RF gain during a search: clipping is avoided first
  Meter         a block's channel level -> a strength that gain doesn't move
  Search        one search: its track, its evidence, and its file on disk
  Estimator     locate.py, run as a low-priority process of its own
  Finder        joins readings to GPS fixes, and answers /api/v1/find

A search is one file, ID.jsonl in $RXD_FIND (~/.local/state/rxd/find), added
to as it goes, so a crash or a flat battery loses a few seconds at most. It
resumes by itself when rxd next starts on the same profile.

PRIVACY: precise positions exist here and in the search's own file, only for
a search someone started. GET /api/v1/status never has one (docs/API.md).
"""
import collections
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from xml.sax.saxutils import escape

import numpy as np

import locate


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


# ------------------------------------------------------------------ a search

SEARCH_DIR = "~/.local/state/rxd/find"
SEARCH_ID = re.compile(r"^[0-9]{8}T[0-9]{6}Z(-[0-9]{1,3})?$")
STEP_M = 8.0            # moving this far is moving; less may be the GPS wandering
EARTH_DEG = math.radians(1) * locate.EARTH


def search_dir():
    return os.path.expanduser(os.environ.get("RXD_FIND") or SEARCH_DIR)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def metres(lat1, lon1, lat2, lon2):
    return math.hypot((lat2 - lat1) * EARTH_DEG,
                      (lon2 - lon1) * EARTH_DEG * math.cos(math.radians((lat1 + lat2) / 2)))


def bearing(lat1, lon1, lat2, lon2):
    """Degrees true from the first place to the second."""
    a, b, d = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    return math.degrees(math.atan2(math.sin(d) * math.cos(b), math.cos(a) * math.sin(b) -
                                   math.sin(a) * math.cos(b) * math.cos(d))) % 360


Point = collections.namedtuple("Point", "seq lat lon db t n clipped acc")


class Search:
    """One search, in memory and on disk.

    The file is JSON lines: a header, {"run": t} and {"stop": t} as it starts
    and stops, and an array per point: [seq, lat, lon, db or null (off the
    air), unix time, readings averaged, clipped (0 or 1), GPS accuracy m].
    """

    SYNC_S = 5.0

    def __init__(self, path, head):
        self.path, self.head = path, head
        self.id = head["id"]
        self.points = []
        self.readings = 0
        self.distance = 0.0
        self.anchor = None      # (lat, lon): the place it's at, until it moves on
        self.evidence = []      # [lat, lon, sum of db, readings, clipped], one or two per place
        self.here = {}          # clipped -> this place's row in evidence
        self.spent = 0.0        # seconds run, before this run
        self.since = None       # when this run began
        self.last_t = None
        self.fh, self.synced = None, 0.0
        self.error = None       # why it can't be written

    @classmethod
    def create(cls, top, t, **head):
        os.makedirs(top, mode=0o700, exist_ok=True)
        base = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t))
        for k in range(1000):
            sid = base + ("-%d" % k if k else "")
            path = os.path.join(top, sid + ".jsonl")
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            s = cls(path, dict(head, v=1, id=sid, started=t))
            s.fh = os.fdopen(fd, "w", encoding="utf-8")
            s.write(s.head)
            s.run(t)
            return s
        raise OSError("too many searches started at once")

    @classmethod
    def load(cls, path):
        """The search in a file, however it ended. ValueError if it isn't one."""
        with open(path, encoding="utf-8", errors="replace") as fh:
            try:
                head = json.loads(fh.readline())
                s = cls(path, head)
                if not (head["v"] == 1 and SEARCH_ID.match(s.id) and float(head["hz"]) > 0
                        and isinstance(head["mode"], str) and float(head["bandwidth"]) > 0):
                    raise ValueError
                float(head["started"])
            except (ValueError, KeyError, TypeError):
                raise ValueError("%s isn't a search" % path) from None
            for line in fh:
                try:
                    doc = json.loads(line)
                    if isinstance(doc, list):
                        s.add(Point(*doc))
                    elif "run" in doc:
                        s._run(float(doc["run"]))
                    elif "stop" in doc:
                        s._stop(float(doc["stop"]))
                except (ValueError, TypeError, KeyError):
                    continue   # the line being written when the power went
        return s

    # ------------------------------------------------------------- on disk

    def write(self, doc, sync=False):
        try:
            if self.fh is None:
                fd = os.open(self.path, os.O_RDWR | os.O_APPEND)
                self.fh = os.fdopen(fd, "a", encoding="utf-8")
                self.fh.write("\n")     # in case the last line was cut short
            self.fh.write(json.dumps(doc, separators=(",", ":")) + "\n")
            self.fh.flush()
            now = time.monotonic()
            if sync or now - self.synced >= self.SYNC_S:
                self.synced = now
                os.fsync(self.fh.fileno())
            self.error = None
        except (OSError, ValueError) as e:
            self.error = str(e)

    def close(self):
        if self.fh is not None:
            try:
                self.fh.flush()
                os.fsync(self.fh.fileno())
                self.fh.close()
            except (OSError, ValueError):
                pass
            self.fh = None

    # ------------------------------------------------------------- running

    @property
    def running(self):
        return self.since is not None

    def _run(self, t):
        if self.since is not None:   # it never stopped: rxd or the battery did
            self._stop(self.last_t if self.last_t is not None else self.since)
        self.since = self.last_t = t
        self.anchor, self.here = None, {}   # and may have been carried somewhere since

    def _stop(self, t):
        if self.since is not None:
            self.spent += max(0.0, t - self.since)
            self.since = None

    def run(self, t):
        self._run(t)
        self.write({"run": t}, sync=True)

    def stop(self, t):
        self._stop(t)
        self.write({"stop": t}, sync=True)
        self.close()

    def elapsed(self, now):
        return self.spent + (max(0.0, now - self.since) if self.since is not None else 0.0)

    # -------------------------------------------------------------- points

    @property
    def seq(self):
        return self.points[-1].seq if self.points else 0

    def add(self, p):
        """A point. Places, not points, are evidence: everything heard before
        moving on is averaged at one place, so standing still adds nothing."""
        self.points.append(p)
        self.last_t = p.t
        if self.anchor is None:
            self.anchor = (p.lat, p.lon)
        else:
            d = metres(*self.anchor, p.lat, p.lon)
            if d >= max(STEP_M, min(1.5 * (p.acc or 0.0), 30.0)):
                self.distance += d
                self.anchor, self.here = (p.lat, p.lon), {}
        if p.db is None:
            return
        self.readings += p.n
        row = self.here.get(bool(p.clipped))
        if row is None:
            row = self.here[bool(p.clipped)] = [*self.anchor, 0.0, 0, int(bool(p.clipped))]
            self.evidence.append(row)
        row[2] += p.db * p.n
        row[3] += p.n

    def record(self, lat, lon, db, t, n, clipped, acc):
        p = Point(self.seq + 1, round(lat, 7), round(lon, 7),
                  None if db is None else round(db, 1), round(t, 2), n, int(clipped),
                  None if acc is None else round(acc, 1))
        self.add(p)
        self.write(list(p))

    def since_seq(self, after, limit):
        lo = min(max(after, 0), len(self.points))   # seq is 1, 2, 3 ...
        return self.points[lo:lo + limit]

    def question(self, here):
        """What to ask locate.py."""
        if not self.evidence:
            return None
        lat0, lon0 = self.evidence[0][:2]
        return {"lat0": lat0, "lon0": lon0, "here": here,
                "points": [[r[0], r[1], r[2] / r[3], r[4]] for r in self.evidence]}


# --------------------------------------------------------------- the estimate

class Estimator:
    """Asks locate.py, one question at a time, without holding anyone up."""

    TIMEOUT_S = 180.0

    def __init__(self, log=None, cmd=None):
        self.cmd = cmd or [sys.executable, os.path.abspath(locate.__file__), "--worker"]
        self.log = log or (lambda m: None)
        self.lock = threading.Lock()
        self.proc = None
        self.busy = False
        self.took = 0.0      # seconds the last answer took
        self.done_at = None  # time.monotonic() of it
        self.error = None
        self.closed = False

    def ready(self, every=5.0):
        """Idle, and rested: it may use about a quarter of one core."""
        return not self.busy and not self.closed and (
            self.done_at is None or time.monotonic() - self.done_at >= max(every, 3 * self.took))

    def ask(self, doc, then):
        """then(answer) runs on another thread, unless it fails."""
        self.busy = True
        threading.Thread(target=self._ask, args=(doc, then), name="locate", daemon=True).start()

    def _ask(self, doc, then):
        t0 = time.monotonic()
        try:
            with self.lock:
                if self.closed:
                    return
                if self.proc is None or self.proc.poll() is not None:
                    self.drop(self.proc)
                    self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, text=True,
                                                 stdout=subprocess.PIPE)
                proc = self.proc
            timer = threading.Timer(self.TIMEOUT_S, proc.kill)
            timer.start()
            try:
                proc.stdin.write(json.dumps(doc) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
            finally:
                timer.cancel()
            if not line:
                raise OSError("it stopped")
            out = json.loads(line)
            if "error" in out:
                raise ValueError(out["error"])
            self.error = None
            then(out)
        except (OSError, ValueError) as e:
            if not self.closed:
                self.error = str(e)
                self.log("find: the likely area can't be worked out: %s" % e)
        finally:
            self.took, self.done_at = time.monotonic() - t0, time.monotonic()
            self.busy = False

    def close(self):
        with self.lock:
            self.closed = True
            proc, self.proc = self.proc, None
        self.drop(proc)

    @staticmethod
    def drop(proc):
        if proc is None:
            return
        proc.kill()
        proc.wait()
        for f in (proc.stdin, proc.stdout):
            try:
                f.close()
            except OSError:
                pass


# ------------------------------------------------------------------ heading

class Heading:
    """Which way it's moving, only while the GPS really says: fast enough,
    with the course known well enough and holding, and a fix just now. It
    takes more to start than to keep."""

    ON, OFF = (0.8, 25.0, 0.9), (0.45, 45.0, 0.7)   # m/s, degrees of doubt, agreement
    FRESH_S = 2.5

    def __init__(self):
        self.v = collections.deque(maxlen=4)    # (t, east, north)
        self.last = None
        self.on = False
        self.doubt = None

    def fix(self, f):
        speed, course = f.speed, f.course
        if speed is None or course is None:     # positions only: from the last one
            p = self.last
            if p is not None and 0.5 <= f.t - p.t <= 3:
                speed = metres(p.lat, p.lon, f.lat, f.lon) / (f.t - p.t)
                course = bearing(p.lat, p.lon, f.lat, f.lon)
        self.last = f
        if speed is None or course is None:
            return
        c = math.radians(course)
        self.v.append((f.t, speed * math.sin(c), speed * math.cos(c)))
        self.doubt = math.degrees(math.atan2(f.speed_acc, speed)) if f.speed_acc else None

    def now(self, t):
        """Degrees true, or None."""
        v = [x for x in self.v if t - x[0] < 2 * self.FRESH_S]
        ok = len(v) >= 3 and t - v[-1][0] < self.FRESH_S
        if ok:
            e, n = sum(x[1] for x in v), sum(x[2] for x in v)
            total = sum(math.hypot(x[1], x[2]) for x in v)
            speed, doubt, agree = self.OFF if self.on else self.ON
            ok = total / len(v) >= speed and math.hypot(e, n) >= agree * total and \
                math.hypot(*v[-1][1:]) >= speed and (self.doubt is None or self.doubt <= doubt)
        self.on = ok
        return math.degrees(math.atan2(e, n)) % 360 if ok else None


# ------------------------------------------------------------------ the finder

class Conflict(Exception):
    """An action that doesn't fit the search's state."""


class Finder:
    """Find, for one Receiver. Its thread joins readings (from the DSP thread)
    and fixes (from the GPS thread); both only leave things in a queue."""

    TICK_S = 0.25
    GAP_S = 5.0            # between two fixes: longer, and readings there have no place
    WAIT_S = 10.0          # for a fix to place a reading by
    RESUME_S = 12 * 3600   # an interrupted search older than this stays stopped
    TRACK_MAX = 5000       # points in one answer
    ACTIONS = ("start", "stop", "discard", "resume")

    def __init__(self, rx, location, top=None, log=None, estimator=None, synced=None):
        self.rx, self.location = rx, location
        self.top = top or search_dir()
        self.log = log or (lambda m: None)
        self.estimator = estimator or Estimator(log)
        self.synced = synced or (lambda: True)
        self.lock = threading.RLock()
        self.halt = threading.Event()
        self.readings = collections.deque(maxlen=6000)
        self.fixes_in = collections.deque(maxlen=600)
        self.search = None
        self.fresh()
        self.load()

    def fresh(self):
        """Forget what belongs to a run: nothing from before a stop is joined
        to anything after it."""
        self.readings.clear()
        self.fixes_in.clear()
        self.fixes = collections.deque(maxlen=120)
        self.prev = None            # the reading before the one being placed
        self.group = []             # (reading, on, lat, lon, acc) for the next point
        self.recent = collections.deque(maxlen=200)   # readings, for the signal
        self.heading = Heading()
        self.trend = None
        self.away = None            # what it's tuned to, when that isn't the target
        self.began = self.rx.wall()

    # ------------------------------------------------------------- on disk

    def pointer(self):
        return os.path.join(self.top, "current")

    def point_at(self, sid):
        """Remember which search is the current one (None: none)."""
        path = self.pointer()
        if sid is None:
            if os.path.exists(path):
                os.remove(path)
            return
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            fh.write(sid + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(path + ".tmp", path)

    def load(self):
        self.area, self.areas, self.asked = None, collections.deque(maxlen=200), None
        try:
            with open(self.pointer(), encoding="utf-8") as fh:
                sid = fh.read().strip()
            if SEARCH_ID.match(sid):
                self.search = Search.load(os.path.join(self.top, sid + ".jsonl"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            self.log("find: can't read the last search: %s" % e)

    def recover(self):
        """When rxd starts: carry on a search that was running, if this is
        still its receiver's profile and it wasn't long ago."""
        with self.lock:
            s = self.search
            if s is None or not s.running:
                return False
            age = self.rx.wall() - (s.last_t or s.since)
            if s.head.get("profile") != self.rx.s.name or not -60 <= age < self.RESUME_S:
                s.stop(s.last_t or s.since)
                return False
            self.begin()
            self.log("find: carrying on the search of %.4f MHz" % (s.head["hz"] / 1e6))
            return True

    # ------------------------------------------------------------- actions

    def act(self, action):
        with self.lock:
            s = self.search
            if action == "start":
                if s is not None and s.running:
                    raise Conflict("a search is already running: stop it first")
                snap = self.rx.s.snapshot()
                self.area, self.asked = None, None
                self.areas.clear()
                self.search = Search.create(self.top, self.rx.wall(), hz=snap["dial"],
                                            mode=snap["mode"], bandwidth=snap["bandwidth"],
                                            profile=self.rx.s.name)
                self.point_at(self.search.id)
                self.begin(new=True)
            elif action == "resume":
                if s is None:
                    raise Conflict("there is no search to resume")
                if s.running and self.away is None:
                    raise Conflict("the search is already running")
                self.begin()
            elif action == "stop":
                if s is None or not s.running:
                    raise Conflict("no search is running")
                self.tick(last=True)
                self.end()
                s.stop(self.rx.wall())
                self.asked = None       # one last look, with everything in it
            elif action == "discard":
                if s is None:
                    raise Conflict("there is no search to discard")
                if s.running:
                    self.end()
                s.close()
                self.point_at(None)
                os.remove(s.path)
                self.search, self.area = None, None
                self.areas.clear()
            else:
                raise ValueError("action must be one of " + ", ".join(self.ACTIONS))

    def begin(self, new=False):
        s, snap = self.search, self.rx.s.snapshot()
        if self.rx.bands is not None and self.rx.bands.conf["plan"] != "manual":
            self.rx.bands.configure({"plan": "manual"})
        if not new:
            if (snap["dial"], snap["mode"], snap["bandwidth"]) != \
                    (s.head["hz"], s.head["mode"], s.head["bandwidth"]):
                self.rx.s.update(freq=s.head["hz"], mode=s.head["mode"],
                                 bandwidth=s.head["bandwidth"], view=None)
            s.run(self.rx.wall())
        self.fresh()
        self.rx.measure(True)
        self.location.watch(self.fixes_in.append)

    def end(self):
        self.location.watch(None)
        self.rx.measure(False)

    def start(self):
        threading.Thread(target=self.run, name="find", daemon=True).start()
        return self

    def run(self):
        while not self.halt.wait(self.TICK_S):
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - never stop a search for one bad tick
                self.log("find: %s: %s" % (e.__class__.__name__, e))

    def close(self):
        """rxd is stopping. A running search stays so on disk, and carries on
        when rxd is back."""
        self.halt.set()
        with self.lock:
            if self.search is not None:
                if self.search.running:
                    self.tick(last=True)
                    self.location.watch(None)
                self.search.close()
        self.estimator.close()

    # -------------------------------------------------- readings and places

    def reading(self, r, snap):
        """From the DSP thread: one reading, on the tuning in snap."""
        s = self.search
        if s is None or not s.running:
            return
        h = s.head
        if abs(snap["dial"] - h["hz"]) > 0.1 * h["bandwidth"] or snap["mode"] != h["mode"] or \
                snap["bandwidth"] != h["bandwidth"]:
            self.away = "%.4f MHz %s" % (snap["dial"] / 1e6, snap["mode"])
            return
        self.away = None
        self.readings.append(r)

    def tick(self, last=False):
        with self.lock:
            s = self.search
            if s is None:
                return
            if s.running:
                while self.fixes_in:
                    f = self.fixes_in.popleft()
                    if not self.fixes or f.t > self.fixes[-1].t:
                        self.fixes.append(f)
                        self.heading.fix(f)
                self.place(self.rx.wall(), last)
            self.consider()

    def where(self, t, now):
        """(lat, lon, accuracy) at time t; None when there's no telling; False
        when the next fix may say."""
        fx = self.fixes
        if not fx or t > fx[-1].t:
            return False if now - t < self.WAIT_S else None
        b = None
        for f in reversed(fx):
            if f.t <= t:
                if b is None or f.t == t:
                    return f.lat, f.lon, f.acc
                if b.t - f.t > self.GAP_S:
                    return None
                k = (t - f.t) / (b.t - f.t)
                return (f.lat + k * (b.lat - f.lat), f.lon + k * (b.lon - f.lon),
                        max(f.acc or 0.0, b.acc or 0.0))
            b = f
        return None

    def place(self, now, last=False):
        while len(self.readings) >= 2:      # each is judged beside the one after it
            r, after = self.readings[0], self.readings[1]
            at = self.where(r.t, now)
            if at is False:
                break
            self.readings.popleft()
            self.recent.append(r)
            before, self.prev = self.prev, r
            # A block with the target's carrier in only part of it reads low:
            # the first and last of each transmission don't count.
            on = r.on and after.on and (before is None or before.on or r.t - before.t > 0.5)
            if at is None:
                self.point()
                continue
            g = self.group
            if g and r.t - g[-1][0].t > 2:
                self.point()
            g.append((r, on, *at))
            moved, span = metres(*g[0][2:4], *at[:2]), r.t - g[0][0].t
            if moved >= STEP_M or span >= 10 or (span >= 2 and moved >= 2):
                self.point()
        if last:
            self.point()

    def point(self):
        """The readings gathered since the last point, as one."""
        g, self.group = self.group, []
        if not g:
            return
        on = [r for r, ok, *_ in g if ok]
        mean = lambda v: sum(v) / len(v)  # noqa: E731
        self.search.record(mean([x[2] for x in g]), mean([x[3] for x in g]),
                           mean([r.db for r in on]) if on else None,
                           mean([x[0].t for x in g]), len(on) if on else 0,
                           any(r.clipped for r in on), max(x[4] or 0.0 for x in g))

    # ------------------------------------------------------ the likely area

    def here(self):
        """Where it is, else where the track ends, as [lat, lon]."""
        s = self.search
        if s.running and self.fixes:
            return [self.fixes[-1].lat, self.fixes[-1].lon]
        return [s.points[-1].lat, s.points[-1].lon] if s.points else None

    def consider(self):
        s = self.search
        key = (s.id, s.readings, s.running)
        if key == self.asked or not self.estimator.ready():
            return
        doc = s.question(self.here())
        if doc is not None:
            self.estimator.ask(doc, lambda out: self.answered(s, out["area"]))
        self.asked = key        # only now: asked and not busy means answered

    def answered(self, s, area):
        with self.lock:
            if s is not self.search:
                return
            self.area = area
            if area is not None:
                self.areas.append((s.last_t or 0.0, area["km2"]))

    def area_doc(self):
        a = self.area
        if a is None:
            return None
        here, (lat, lon) = self.here(), a["center"]
        d = metres(*here, lat, lon)
        t, km2 = self.areas[-1]
        old = [k for at, k in self.areas if at <= t - 60]
        # Too early to say: it isn't mostly one way, or is too deep to call a distance.
        vague = km2 > 0.05 and (a["agree"] < 0.8 or math.sqrt(km2 / math.pi) > 0.75 * d)
        digits = max(3, 4 - int(math.floor(math.log10(max(km2, 1e-6)))) - 1)
        return {"km2": round(km2, digits), "previous_km2": round(old[-1], digits) if old else None,
                "confidence": 0.9, "outline": a["outline"], "core": a["core"],
                "center": {"lat": lat, "lon": lon}, "distance_m": round(d, 1),
                "bearing_deg": round(bearing(*here, lat, lon), 1), "vague": bool(vague)}

    # -------------------------------------------------------------- answers

    def signal(self, now):
        """(target_on_air, signal) from the last seconds' readings."""
        near = [r for r in list(self.recent) + list(self.readings) if now - r.t < 20]
        if not near or now - near[-1].t > 3:
            return None, None
        on = [r for r in near if r.on]
        if not on or near[-1].t - on[-1].t > 3:
            return False, None
        t = on[-1].t
        new = [r.db for r in on if t - r.t <= 4]
        old = [r.db for r in on if 4 < t - r.t <= 14]
        if len(new) >= 15 and len(old) >= 30:
            up = sum(new) / len(new) - sum(old) / len(old)
            lim = 1.5 if self.trend in ("rising", "falling") else 3.0
            self.trend = "rising" if up > lim else "falling" if up < -lim else "steady"
        else:
            self.trend = None
        last = [r for r in on if t - r.t <= 1]
        return True, {"db": round(sum(r.db for r in last) / len(last), 1), "trend": self.trend,
                      "clipped": any(r.clipped for r in last)}

    def problems(self, now):
        s, out = self.search, []
        if s.error:
            out.append("The search can't be saved: %s" % s.error)
        if self.estimator.error:
            out.append("The likely area can't be worked out: %s" % self.estimator.error)
        if not s.running:
            return out
        last = self.fixes[-1] if self.fixes else None
        if last is None or now - last.t > self.WAIT_S:
            gps = self.location.gps_status()
            if gps["state"] == "fix" and now - self.began < self.WAIT_S:
                pass
            elif gps["state"] == "fix":
                out.append("The GPS has stopped giving positions, so readings can't be placed.")
            else:
                out.append("No position, so readings can't be placed: %s." %
                           str(gps["reason"]).rstrip("."))
        elif last.acc and last.acc > 30:
            out.append("The GPS is only accurate to about %d m. Give its antenna a clear view "
                       "of the sky." % round(last.acc))
        if self.away:
            out.append("Tuned to %s, not the target, so no readings are being taken." % self.away)
        if s.head["hz"] < 30e6:
            out.append("Below 30 MHz a signal can arrive from far off by way of the sky, and the "
                       "area is then wrong.")
        if not self.synced():
            out.append("The clock isn't set, so readings may be placed ahead of or behind where "
                       "they were taken.")
        return out

    def status(self):
        """GET /api/v1/find (docs/API.md)."""
        with self.lock:
            s = self.search
            if s is None:
                snap = self.rx.s.snapshot()
                return {"state": "idle", "id": None, "hz": int(round(snap["dial"])),
                        "mode": snap["mode"], "started": None, "elapsed_s": 0, "distance_m": 0,
                        "readings": 0, "seq": 0, "target_on_air": None, "position": None,
                        "heading": None, "signal": None, "area": None, "problems": [],
                        "resumable": False}
            now = self.rx.wall()
            on = sig = pos = head = None
            if s.running:
                on, sig = self.signal(now)
                f = self.fixes[-1] if self.fixes else None
                if f is not None and now - f.t < self.WAIT_S:
                    pos = {"lat": round(f.lat, 7), "lon": round(f.lon, 7),
                           "accuracy_m": None if f.acc is None else round(f.acc, 1),
                           "time": iso(f.t)}
                    deg = self.heading.now(now)
                    head = None if deg is None else {"deg": round(deg, 1), "source": "gps"}
            return {"state": "running" if s.running else "stopped", "id": s.id,
                    "hz": int(round(s.head["hz"])), "mode": s.head["mode"],
                    "started": iso(s.head["started"]), "elapsed_s": round(s.elapsed(now), 1),
                    "distance_m": round(s.distance, 1), "readings": s.readings, "seq": s.seq,
                    "target_on_air": on, "position": pos, "heading": head, "signal": sig,
                    "area": self.area_doc() if s.points else None, "problems": self.problems(now),
                    "resumable": not s.running}

    def track(self, after):
        """GET /api/v1/find/track: the points after seq after, at most TRACK_MAX."""
        with self.lock:
            s = self.search
            if s is None:
                return {"id": None, "seq": 0, "points": []}
            pts = s.since_seq(after, self.TRACK_MAX)
            return {"id": s.id, "seq": pts[-1].seq if pts else s.seq,
                    "points": [[p.seq, p.lat, p.lon, p.db, p.t] for p in pts]}

    def export(self, kind):
        """(content type, file name, text) of the whole search."""
        with self.lock:
            s = self.search
            if s is None:
                raise Conflict("there is no search to export")
            pts, area = list(s.points), self.area_doc() if s.points else None
            head, name = s.head, "find-" + s.id
        if kind == "gpx":
            return "application/gpx+xml", name + ".gpx", gpx(head, pts, area)
        return "application/geo+json", name + ".geojson", geojson(head, pts, area)


# ------------------------------------------------------------------- exports

def legs(pts):
    """The track's points, parted where it was stopped or the GPS was lost."""
    out = []
    for p in pts:
        if not out or p.t - out[-1][-1].t > 30:
            out.append([])
        out[-1].append(p)
    return out


def polygons(rings):
    """GeoJSON polygons: each outer ring (anticlockwise) with the holes in it."""
    outer = [[r] for r in rings if locate.ring_area(r) > 0]
    for hole in (r for r in rings if locate.ring_area(r) <= 0):
        for p in outer:
            if locate.inside(p[:1], *hole[0]):
                p.append(hole)
                break
    return outer


def geojson(head, pts, area):
    def feature(shape, coords, **prop):
        return {"type": "Feature", "properties": prop,
                "geometry": {"type": shape, "coordinates": coords}}
    fs = [feature("LineString", [[p.lon, p.lat] for p in leg], kind="track",
                  start=iso(leg[0].t), end=iso(leg[-1].t)) for leg in legs(pts) if len(leg) > 1]
    if area:
        for kind, share in (("outline", 0.9), ("core", 0.5)):
            fs.append(feature("MultiPolygon", polygons(area[kind]), kind="likely area",
                              probability=share))
        c = area["center"]
        fs.append(feature("Point", [c["lon"], c["lat"]], kind="likely position",
                          km2=area["km2"], vague=area["vague"]))
    fs += [feature("Point", [p.lon, p.lat], kind="reading", db=p.db, time=iso(p.t),
                   clipped=bool(p.clipped)) for p in pts]
    return json.dumps({"type": "FeatureCollection", "features": fs,
                       "properties": {"id": head["id"], "hz": head["hz"], "mode": head["mode"],
                                      "started": iso(head["started"])}}) + "\n"


def gpx(head, pts, area):
    title = escape("rxd Find %.4f MHz %s" % (head["hz"] / 1e6, head["mode"]))
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<gpx version="1.1" creator="rxd" xmlns="http://www.topografix.com/GPX/1/1">']
    if area:
        out.append('<wpt lat="%.6f" lon="%.6f"><name>Likely position</name><desc>%s</desc></wpt>'
                   % (area["center"]["lat"], area["center"]["lon"],
                      "The target is in an area of %g square km, 9 times in 10" % area["km2"]))
    out.append("<trk><name>%s</name>" % title)
    for leg in legs(pts):
        out.append("<trkseg>")
        out += ['<trkpt lat="%.7f" lon="%.7f"><time>%s</time><desc>%s</desc></trkpt>'
                % (p.lat, p.lon, iso(p.t), "off the air" if p.db is None else "%.1f dB" % p.db)
                for p in leg]
        out.append("</trkseg>")
    return "\n".join(out + ["</trk>", "</gpx>"]) + "\n"
