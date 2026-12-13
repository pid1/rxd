"""simwalk: a search for a transmitter with no radio, no GPS and no walking.

    rxd PROFILE --iq synth:walk[,seed=N][,pace=N] --audio null
    rxd PROFILE --iq synth:drive[,seed=N][,pace=N] --audio null

SimWalk is a source of samples, as the dongle is, and a GPS, as gpsd is, that
agree with each other. Someone walks (or drives) the streets around a hidden
transmitter on the frequency the profile starts on, and is heard through a
dongle with gain steps and an 8-bit converter that overloads up close. Hills
and buildings make the signal uneven, reflections make it flutter, and the
transmitter goes quiet now and then. They set off when a search starts and
stand still when it stops, and go on circling closer and wandering off again
for as long as it runs. Where the transmitter is goes to the log, and nowhere
else.

seed picks another place and another walk. pace=10 goes ten times faster than
real life, and has a clock of its own to match; pace=0 goes as fast as the
machine can.
"""
import math
import re
import time

import numpy as np

import location

SPEC = re.compile(r"^synth:(walk|drive)((?:,[a-z]+=[^,=]*)*)$")
START = (39.8283, -98.5795)     # the middle of the country, and nobody's house
M_PER_DEG = 111195.0
# scale: how much bigger than a walk's everything is. power: dBFS at no gain,
# 1 km away. corr: metres over which hills and buildings change it.
WAYS = {"walk": {"speed": 1.4, "scale": 1.0, "power": -62.0, "corr": 60.0},
        "drive": {"speed": 13.0, "scale": 8.0, "power": -32.0, "corr": 400.0}}
FALLOFF, SPREAD, FLUTTER = 3.2, 6.0, 2.5    # exponent, and two standard deviations in dB
NOISE = 1e-4                                # per component, full scale 1, at no gain
NEAR = (1500.0, 800.0, 400.0, 200.0, 90.0, 30.0)    # how close each lap goes
LAG = 0.12                                  # seconds before a fix arrives
GAINS = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0,
         29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6]


def parse(spec):
    """SimWalk's arguments from synth:walk,seed=3,pace=14."""
    m = SPEC.match(spec)
    if not m:
        raise ValueError("expected synth:walk or synth:drive, then ,seed=N or ,pace=N")
    out = {"way": m[1]}
    for k, v in (x.split("=") for x in m[2].split(",")[1:]):
        if k == "seed" and v.isdigit() and int(v) < 1 << 32:
            out["seed"] = int(v)
        elif k == "pace" and re.match(r"^\d{1,4}(\.\d+)?$", v):
            out["pace"] = float(v)
        else:
            raise ValueError("%s=%s isn't seed=N or pace=N" % (k, v))
    return out


class Uneven:
    """A smooth random field over the ground, in dB: sd its spread, corr the
    distance it changes over."""

    def __init__(self, rng, sd, corr, waves=60):
        k, way = np.abs(rng.standard_normal(waves)) / corr, rng.uniform(0, 2 * np.pi, waves)
        self.kx, self.ky = k * np.cos(way), k * np.sin(way)
        self.at, self.amp = rng.uniform(0, 2 * np.pi, waves), sd * math.sqrt(2.0 / waves)

    def __call__(self, x, y):
        return self.amp * float(np.cos(self.kx * x + self.ky * y + self.at).sum())


class SimGps:
    """The parts of location.GpsLocation the rest of rxd uses."""

    def __init__(self, walk):
        self.walk = walk
        self.on_fix = self.on_accept = None     # a synthetic grid is never saved

    def live(self):
        return location.maidenhead(*self.walk.place()), "gps/synthetic"

    def status(self):
        return {"state": "fix", "reason": "A simulated GPS", "satellites": 9, "accuracy_m": 4,
                "source": "synthetic", "gpsd": None}


class SimWalk:
    paced = False       # when the rest falls behind, wait: never drop a block

    def __init__(self, tone_rf, way="walk", seed=1, pace=1.0, log=None):
        self.tone_rf, self.pace = float(tone_rf), pace
        self.way = WAYS[way]
        rng = self.rng = np.random.default_rng([seed, way == "drive"])
        # the place, the walk and the transmitter are the seed's; the noise and
        # the GPS's errors also depend on how long rxd ran before the search
        self.rough = np.random.default_rng(seed)
        self.keying = np.random.default_rng([seed, 2])
        self.noise = (rng.standard_normal(1 << 20) + 1j * rng.standard_normal(1 << 20)) * NOISE
        self.hills = Uneven(rng, SPREAD, self.way["corr"])
        self.flutter = Uneven(rng, FLUTTER, 0.8)
        self.x = self.y = 0.0               # metres east and north of START
        out, way_out = 1800.0 * self.way["scale"], rng.uniform(0, 2 * np.pi)
        self.tx, self.ty = out * math.cos(way_out), out * math.sin(way_out)
        self.legs = self.route()
        self.leg, self.pause, self.v = None, 0.0, (0.0, 0.0)
        self.on, self.turn = True, self.keying.uniform(60, 180)     # the transmitter, and until when
        self.wander = np.zeros(2)           # the GPS's error, metres
        self.moving = self.begun = False
        self.center = self.rate = None
        self.gain, self.phase, self.amp = 0.0, 0.0, 0.0
        self.t = self.began = time.time()   # its own time
        self.since = self.t
        self.next_fix = math.floor(self.t) + 1
        self.due, self.coming = None, []
        self.gps = SimGps(self)
        if log:
            log("simulated %s: the transmitter is at %.6f,%.6f" % (
                (way,) + self.place(self.tx, self.ty)))

    # ------------------------------------------------------------- the walk

    def place(self, x=None, y=None):
        x, y = (self.x, self.y) if x is None else (x, y)
        return (START[0] + y / M_PER_DEG,
                START[1] + x / (M_PER_DEG * math.cos(math.radians(START[0]))))

    def route(self):
        """Corners to walk to, for ever: streets at right angles, each stretch
        of them toward somewhere nearer the transmitter than the last, and
        then out again."""
        x, y, rng, scale = self.x, self.y, self.rng, self.way["scale"]
        while True:
            for near in NEAR:
                a = rng.uniform(0, 2 * np.pi)
                gx, gy = self.tx + near * scale * math.cos(a), self.ty + near * scale * math.sin(a)
                while abs(gx - x) + abs(gy - y) > 1:
                    block = rng.uniform(80, 250) * scale
                    if rng.random() < abs(gx - x) / (abs(gx - x) + abs(gy - y)):
                        x += max(-block, min(block, gx - x))
                    else:
                        y += max(-block, min(block, gy - y))
                    yield x, y, 0.0
                yield x, y, rng.uniform(10, 40)     # a moment to look around

    def walk(self, secs):
        self.v = (0.0, 0.0)
        while self.moving and secs > 0:
            if self.pause > 0:
                step = min(self.pause, secs)
                self.pause, secs = self.pause - step, secs - step
                continue
            if self.leg is None:
                self.leg = next(self.legs)
            (gx, gy, pause), speed = self.leg, self.way["speed"]
            d = math.hypot(gx - self.x, gy - self.y)
            if d <= speed * secs:
                self.x, self.y, self.leg, self.pause = gx, gy, None, pause
                secs -= d / speed
                continue
            self.v = ((gx - self.x) / d * speed, (gy - self.y) / d * speed)
            self.x += self.v[0] * secs
            self.y += self.v[1] * secs
            return

    def heard(self):
        """The transmitter's strength here: amplitude, full scale 1, at no gain."""
        if not self.on:
            return 0.0
        d = max(math.hypot(self.x - self.tx, self.y - self.ty), 5.0)
        db = self.way["power"] - 10 * FALLOFF * math.log10(d / 1000.0) + \
            self.hills(self.x, self.y) + self.flutter(self.x, self.y)
        return 10 ** (db / 20)

    def fixes(self):
        """A fix a second, a little wrong and a little late, as a GPS's are."""
        while self.next_fix <= self.t:
            rng = self.rough
            self.wander = 0.95 * self.wander + rng.normal(0, 0.6, 2)    # about 2 m
            ve, vn = np.array(self.v) + rng.normal(0, 0.1, 2)
            lat, lon = self.place(self.x + self.wander[0], self.y + self.wander[1])
            self.coming.append(location.Fix(
                float(self.next_fix), lat, lon, 4.0, math.hypot(ve, vn),
                math.degrees(math.atan2(ve, vn)) % 360, 0.3))
            self.next_fix += 1
        while self.coming and self.coming[0].t + LAG <= self.t:
            fix, on_fix = self.coming.pop(0), self.gps.on_fix
            if on_fix is not None:
                on_fix(fix)

    # ----------------------------------------------------------- the dongle

    def gains(self):
        return list(GAINS)

    def configure(self, rate, ppm, bias_t):
        self.rate = rate

    def set_rate(self, rate):
        self.rate = rate

    def set_center(self, hz):
        self.center = float(hz)

    def set_gain(self, db):
        self.gain = min(GAINS, key=lambda g: abs(g - db))

    def set_brief(self, on):
        """A search has started or stopped, and so does the walk."""
        if on and not self.begun:
            self.begun, self.since = True, self.t
        self.moving = bool(on)

    def wall(self):
        return self.t

    def read_wall(self):
        return self.began

    def read(self, n):
        if self.pace:
            now = time.monotonic()
            if self.due is None or now - self.due > 1:  # don't race to catch up
                self.due = now
            if self.due > now:
                time.sleep(self.due - now)
            self.due += n / self.rate / self.pace
        secs = n / self.rate
        self.walk(secs)
        self.began, self.t = self.t, self.t + secs
        if self.begun and self.t - self.since > self.turn:
            self.on, self.since = not self.on, self.t
            self.turn = self.keying.uniform(60, 180) if self.on else self.keying.uniform(6, 20)
        self.fixes()
        was, self.amp = self.amp, self.heard()
        w = 2 * np.pi * (self.tone_rf - self.center) / self.rate
        x = np.linspace(was, self.amp, n) * np.exp(1j * (self.phase + w * np.arange(n)))
        self.phase = (self.phase + w * n) % (2 * np.pi)
        at = int(self.rough.integers(len(self.noise)))
        x = (x + np.take(self.noise, np.arange(at, at + n), mode="wrap")) * 10 ** (self.gain / 20)
        # through its 8-bit converter
        out = np.empty(n, np.complex64)
        out.real = (np.clip(np.round(x.real * 127.5 + 127.5), 0, 255) - 127.5) / 127.5
        out.imag = (np.clip(np.round(x.imag * 127.5 + 127.5), 0, 255) - 127.5) / 127.5
        return out

    def close(self):
        pass
