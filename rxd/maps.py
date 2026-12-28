"""maps: map layers kept on this machine, for Find and the station map.

Someone picks an area while there's internet, and its tiles are downloaded
once, as a background job. After that everything is read from disk. Two
things fetch, both only when a person asks: a download, and overview(), the
few street tiles that show towns and roads behind the area being picked.
Asking for a tile never fetches one, and nothing is fetched while a search
runs.

  street     OpenStreetMap, as vector tiles (MVT), cut out of a Protomaps
             daily build with range requests, which is what its "pmtiles
             extract" does (docs.protomaps.com/basemaps/downloads). ODbL: the
             credit must be shown. openstreetmap.org's own tile server
             doesn't allow offline use, and is never used.
  terrain    USGS Topo, and
  satellite  USGS Imagery, mostly USDA's aerial photos: US only, from The
             National Map's cached map services, up to zoom 16.

On disk, in $RXD_MAPS (~/.local/share/rxd/maps): a directory per area, named
for a hash of its name so that nothing anyone types is ever a path, holding
area.json and LAYER/Z/X/Y. Tiles are kept exactly as they came. overview/Z/X/Y
beside them is what overview() fetched, the oldest dropped past OVER_KEEP.
"""
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import struct
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

MAPS_DIR = "~/.local/share/rxd/maps"
# $RXD_USGS and $RXD_PROTOMAPS put another server in their place: the tests' made-up one.
USGS = os.environ.get("RXD_USGS") or \
    "https://basemap.nationalmap.gov/arcgis/rest/services/%s/MapServer/tile/%d/%d/%d"   # z, y, x
PROTOMAPS = os.environ.get("RXD_PROTOMAPS") or \
    "https://build.protomaps.com/%s.pmtiles"            # YYYYMMDD; a week of them is kept
SCHEMA = "4"                        # the Protomaps tiles' major version clients can draw
AGENT = "offline-map-preload/1.0"   # generic: says what it does, and nothing about whose it is

OSM = "© OpenStreetMap contributors"
LAYERS = {
    "street": {"name": "Street", "format": "mvt", "attribution": "Protomaps " + OSM,
               "top": 15},
    "terrain": {"name": "Terrain", "format": "jpg", "service": "USGSTopo", "top": 16,
                "attribution": "USGS The National Map", "bytes": 24000, "rate": 15},
    "satellite": {"name": "Satellite", "format": "jpg", "service": "USGSImageryOnly", "top": 16,
                  "attribution": "USGS The National Map, USDA", "bytes": 28000, "rate": 35},
}
# "bytes" is a tile's, and "rate" tiles a second, WORKERS at a time (2026-12-28).
LOW = 7                     # the world map already here goes to zoom 6
KM = (0.5, 330.0)           # an area's side: up to 200 miles, and a little over
# The most detail there is over the whole of an area with a longer side of so
# many km. A larger one has it around its middle instead, in a box that size.
REACH = {16: 16.0, 15: 32.0, 14: 64.0, 13: 130.0}
# Requests to USGS for one area, a tile each. 200 miles of both its layers is
# about 14000 in Kansas and just over this at the Canadian border, where the
# closest detail is then left out.
MAX_TILES = 20000
# Street tiles are counted apart, because they aren't requests: an area's lie
# side by side in the archive, so the 200 miles around Kansas City, 41000 of
# them, are some 180 ranges and 120 MB. This bounds the files on the disk.
MAX_STREET = 80000
SPARE = 300e6               # bytes to leave free on the disk
WORKERS = 4                 # requests at once, at most
TRIES, BACKOFF = 5, 1.5     # per request, and seconds doubling between them
TILE_MAX = 4 << 20          # no tile is bigger
OVER_ZOOM = (5, 12)         # the overview's zooms: regions, down to a town's streets
OVER_TILES = 48             # in one look: a large screen's worth
OVER_KEEP = 1500            # on the disk, some 60 MB
OVER_FRESH = 6 * 3600.0     # seconds to go on reading one daily build
# What an area comes to, measured over Kansas City, Chicago and rural Nebraska
# (2026-12-28). Street bytes at a zoom grow with an area's side, not its
# surface, since towns are dense and the country between them isn't: this many
# for each km of side, though never more than a dense tile's for each tile.
STREET_KM = {7: 1000, 8: 3000, 9: 6000, 10: 12000, 11: 23000, 12: 47000, 13: 105000, 14: 245000,
             15: 700000}
STREET_TILE = 45000
STREET_RATE = 3e6           # bytes a second
# Where USGS has anything to show: (west, south, east, north).
US = ((-125.0, 24.3, -66.8, 49.5), (-180.0, 51.0, -129.0, 71.6), (172.0, 51.0, 180.0, 53.5),
      (-160.6, 18.8, -154.7, 22.4), (-67.4, 17.6, -64.5, 18.6), (144.5, 13.1, 146.2, 20.7),
      (-171.2, -14.7, -168.0, -11.0))


def maps_dir():
    return os.path.expanduser(os.environ.get("RXD_MAPS") or MAPS_DIR)


class Conflict(Exception):
    """Not now: another job, a search, a name already taken."""


class Stopped(Exception):
    """The job was cancelled."""


# ------------------------------------------------------------------- tiles

def tile_at(lat, lon, z):
    n = 1 << z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return min(max(int(x), 0), n - 1), min(max(int(y), 0), n - 1)


def square(lat, lon, km, height=None):
    """(west, south, east, north) of an area km wide, and as high unless
    height, in km, says otherwise."""
    dlat = (height or km) / 2 / 111.2
    dlon = km / 2 / 111.2 / math.cos(math.radians(lat))
    return (round(lon - dlon, 6), round(lat - dlat, 6), round(lon + dlon, 6), round(lat + dlat, 6))


def top_zoom(km, top):
    """The most detail an area this size gets."""
    return min(top, next((z for z in sorted(REACH, reverse=True) if km <= REACH[z]), 12))


def middle(bbox, km):
    """bbox cut down to km on a side around its middle."""
    w, s, e, n = bbox
    a = square((s + n) / 2, (w + e) / 2, km)
    return max(w, a[0]), max(s, a[1]), min(e, a[2]), min(n, a[3])


def detail_of(bbox, km, layer):
    """[(zoom, box)] for an area whose longer side is km: how far each zoom
    reaches, the widest first. The first box is the whole area."""
    top = LAYERS[layer]["top"]
    # streets are small enough to have every one of them, however large the area
    whole = max(top_zoom(km, top), 14 if layer == "street" else 0)
    return [(whole, tuple(bbox))] + [(z, middle(bbox, REACH[z])) for z in range(whole + 1, top + 1)]


def tiles_in(detail):
    """Every tile of an area's detail, the far zooms first."""
    for k, (z, box) in enumerate(detail):
        yield from tiles_of(box, z if k else LOW, z)


def count_in(detail):
    return sum(count_of(box, z if k else LOW, z) for k, (z, box) in enumerate(detail))


def guess(layer, detail):
    """(bytes, seconds) that a layer of an area will take, roughly."""
    if layer != "street":
        n = count_in(detail)
        return n * LAYERS[layer]["bytes"], n / LAYERS[layer]["rate"]
    size = 0
    for k, (z, (w, s, e, n)) in enumerate(detail):
        side = 111.2 * math.sqrt((n - s) * (e - w) * math.cos(math.radians((s + n) / 2)))
        for zz in range(z if k else LOW, z + 1):
            size += min(count_of((w, s, e, n), zz, zz) * STREET_TILE, side * STREET_KM[zz])
    return int(size), 3 + size / STREET_RATE


def cover(bbox, z):
    """The tiles of zoom z over bbox, as (x0, y0, x1, y1), inclusive."""
    w, s, e, n = bbox
    return (*tile_at(n, w, z), *tile_at(s, e, z))


def tiles_of(bbox, lo, hi):
    for z in range(lo, hi + 1):
        x0, y0, x1, y1 = cover(bbox, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                yield z, x, y


def count_of(bbox, lo, hi):
    n = 0
    for z in range(lo, hi + 1):
        x0, y0, x1, y1 = cover(bbox, z)
        n += (x1 - x0 + 1) * (y1 - y0 + 1)
    return n


def kind_of(data):
    """What a stored tile is, from its first bytes: (content type, gzipped)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", False
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", False
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", False
    return "application/vnd.mapbox-vector-tile", data[:2] == b"\x1f\x8b"


# ---------------------------------------------------------------- requests

class SameHost(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the host asked, over https."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = urllib.request.Request(newurl)
        if new.type != "https" or new.host != req.host:
            raise urllib.error.HTTPError(req.full_url, code, "redirected elsewhere", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get(url, span=None, limit=TILE_MAX, timeout=30):
    """The body at url, or bytes span (first, length) of it. FileNotFoundError
    when the server says there's no such thing; OSError for anything else."""
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    if span:
        req.add_header("Range", "bytes=%d-%d" % (span[0], span[0] + span[1] - 1))
        limit = span[1]
    try:
        with urllib.request.build_opener(SameHost).open(req, timeout=timeout) as r:
            if span and r.status != 206:
                raise OSError("the server ignored the range asked for")
            body = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        with e:
            if e.code == 404:
                raise FileNotFoundError(url) from None
            err = OSError("the map server answered %d" % e.code)
            err.code = e.code
            try:
                err.wait = min(float(e.headers.get("Retry-After") or 0), 120.0)
            except ValueError:
                err.wait = 0.0
            raise err from None
    except urllib.error.URLError as e:
        raise OSError("can't reach the map server: %s" % e.reason) from None
    if len(body) > limit or (span and len(body) != span[1]):
        raise OSError("the map server sent the wrong amount of data")
    return body


# ----------------------------------------------------------------- PMTiles

def tile_id(z, x, y):
    """PMTiles' number for a tile: zooms in order, each along a Hilbert curve."""
    n, d = 1 << z, 0
    tx, ty, s = x, y, n >> 1
    while s:
        rx, ry = int(bool(tx & s)), int(bool(ty & s))
        d += s * s * ((3 * rx) ^ ry)
        if not ry:
            if rx:
                tx, ty = s - 1 - tx, s - 1 - ty
            tx, ty = ty, tx
        s >>= 1
    return (4 ** z - 1) // 3 + d


def varints(data, at, n):
    out = []
    for _ in range(n):
        v = shift = 0
        while True:
            b = data[at]
            at += 1
            v |= (b & 0x7F) << shift
            if b < 0x80:
                break
            shift += 7
            if shift > 63:
                raise ValueError("bad number in a PMTiles directory")
        out.append(v)
    return out, at


def directory(data, packed):
    """[(tile id, run, length, offset)]: a run of 0 is a leaf directory."""
    if packed:
        data = gzip.decompress(data)
    (n,), at = varints(data, 0, 1)
    if n > 1 << 20:
        raise ValueError("a PMTiles directory is too big")
    steps, at = varints(data, at, n)
    runs, at = varints(data, at, n)
    sizes, at = varints(data, at, n)
    offs, at = varints(data, at, n)
    out, tid, off = [], 0, 0
    for k in range(n):
        tid += steps[k]
        off = out[-1][3] + out[-1][2] if offs[k] == 0 and k else offs[k] - 1
        out.append((tid, runs[k], sizes[k], off))
    return out


class PMTiles:
    """A PMTiles v3 archive read through get((first, length)) -> bytes."""

    def __init__(self, get):
        self.get = get
        h = get((0, 127))
        if h[:7] != b"PMTiles" or h[7] != 3:
            raise ValueError("that isn't a PMTiles v3 archive")
        (self.root, self.root_n, meta, meta_n, self.leaves, _, self.data, _) = \
            struct.unpack_from("<8Q", h, 8)
        self.packed, self.tile_packing, self.kind = h[97] == 2, h[98], h[99]
        self.lo, self.hi = h[100], h[101]
        if h[97] not in (1, 2) or self.tile_packing not in (1, 2) or self.kind != 1 or \
                max(self.root_n, meta_n) > 8 << 20:
            raise ValueError("a PMTiles archive of a kind rxd can't read")
        raw = get((meta, meta_n))
        self.meta = json.loads(gzip.decompress(raw) if self.packed else raw)

    def find(self, ids):
        """{tile id: (offset in the archive, length)} for those ids it has."""
        out, level = {}, [(directory(self.get((self.root, self.root_n)), self.packed), sorted(ids))]
        for _ in range(4):      # no archive is deeper
            below = {}
            for entries, want in level:
                k = 0
                for t in want:
                    while k + 1 < len(entries) and entries[k + 1][0] <= t:
                        k += 1
                    if not entries or entries[k][0] > t:
                        continue
                    tid, run, size, off = entries[k]
                    if run == 0:
                        below.setdefault((self.leaves + off, size), []).append(t)
                    elif t < tid + run:
                        out[t] = (self.data + off, size)
            if not below:
                return out
            level = [(directory(self.get(span), self.packed), want)
                     for span, want in sorted(below.items())]
        return out


def batches(spans, gap=48 << 10, most=3 << 20):
    """Spans (offset, length) joined into fewer requests: [((first, length),
    [spans in it])]. Reading a small gap is cheaper than another request."""
    out = []
    for off, n in sorted(set(spans)):
        if out:
            (first, length), inside = out[-1]
            if off - (first + length) <= gap and off + n - first <= most:
                out[-1] = ((first, max(length, off + n - first)), inside + [(off, n)])
                continue
        out.append(((off, n), [(off, n)]))
    return out


# ------------------------------------------------------------------- a job

class Job:
    def __init__(self, name, plan):
        """plan is {layer: its part of Maps.plan()}, what's to be fetched."""
        self.name, self.total, self.done = name, sum(v["tiles"] for v in plan.values()), 0
        self.keep = False       # cancelled, but what's here stays
        # seconds by the guess: of all of it, and of what's been fetched
        self.work, self.worked = sum(v["seconds"] for v in plan.values()), 0.0
        self.tile = {k: v["seconds"] / max(1, v["tiles"]) for k, v in plan.items()}
        self.spent, self.since = 0.0, time.monotonic()
        self.lock = threading.Lock()
        self.error, self.state = None, "running"
        self.cancel = threading.Event()

    def set(self, state):
        """running or paused: only time spent downloading counts."""
        with self.lock:     # every worker says so
            if state != self.state:
                now = time.monotonic()
                if self.state == "running":
                    self.spent += now - self.since
                self.since, self.state = now, state

    def left(self):
        """Seconds to go, from how it has gone so far; None until that says anything."""
        spent = self.spent + (time.monotonic() - self.since if self.state == "running" else 0)
        if self.state not in ("running", "paused") or spent < 5 or self.worked < 0.02 * self.work:
            return None
        return max(1, round((self.work - self.worked) * spent / self.worked))

    def doc(self):
        return {"name": self.name, "done": self.done, "total": self.total,
                "error": self.error, "state": self.state, "seconds_left": self.left()}


class Maps:
    """The areas on disk, and the one job that may be adding to them. busy()
    says whether a search is running: then nothing is fetched."""

    def __init__(self, top=None, default=None, busy=None, log=None, get=http_get,
                 sleep=None, today=None):
        self.top = top or maps_dir()
        self.default = default or (lambda: {"available": False, "min": None, "max": None})
        self.busy = busy or (lambda: False)
        self.log = log or (lambda m: None)
        self.get = get
        self.sleep = sleep
        self.today = today or time.time
        self.lock = threading.RLock()
        self.job = None
        self.closed = False
        self.gate = threading.BoundedSemaphore(WORKERS)     # a download and an overview together
        self.over = threading.Lock()        # one overview at a time
        self.over_pm = None                 # (when, url, PMTiles) it reads
        self.over_none = set()              # tiles the archive has nothing for
        self.areas = self.read()

    # ------------------------------------------------------------- on disk

    @staticmethod
    def key(name):
        return hashlib.sha256(name.casefold().encode()).hexdigest()[:16]

    def path(self, name):
        return os.path.join(self.top, self.key(name))

    def read(self):
        """{key: area document} for the areas on disk."""
        out = {}
        try:
            names = os.listdir(self.top)
        except OSError:
            return out
        for d in names:
            try:
                with open(os.path.join(self.top, d, "area.json"), encoding="utf-8") as fh:
                    a = json.load(fh)
                if self.key(a["name"]) != d or len(a["bbox"]) != 4 or \
                        not set(a["layers"]) <= set(LAYERS):
                    raise ValueError
                for x in a["layers"].values():
                    [int(x[k]) for k in ("min", "max", "bytes")]
                    # an area from before larger ones had more in the middle
                    x.setdefault("detail", [[x["max"], a["bbox"]]])
                    if not x["detail"] or not all(len([float(v) for v in b]) == 4 and int(z) >= 0
                                                  for z, b in x["detail"]):
                        raise ValueError
                out[d] = a
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        return out

    def save(self, a):
        d = self.path(a["name"])
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, "area.json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(a, fh)
        os.replace(tmp, os.path.join(d, "area.json"))

    def tile(self, layer, z, x, y):
        """A stored tile's bytes, or None. Only whole numbers reach a path."""
        if not 0 <= z <= 22 or not (0 <= x < 1 << z and 0 <= y < 1 << z):
            return None
        if layer == "overview":
            try:
                with open(self.over_path(z, x, y), "rb") as fh:
                    return fh.read()
            except OSError:
                return None
        if layer not in LAYERS:
            return None
        with self.lock:
            ds = [d for d, a in self.areas.items()
                  if layer in a["layers"] and a["layers"][layer]["min"] <= z <= a["layers"][layer]["max"]]
        for d in ds:
            try:
                with open(os.path.join(self.top, d, layer, str(z), str(x), str(y)), "rb") as fh:
                    return fh.read()
            except OSError:
                continue
        return None

    # -------------------------------------------------------------- answers

    def status(self):
        """GET /api/v1/maps."""
        d = self.default()
        with self.lock:
            areas = list(self.areas.values())
            job = self.job.doc() if self.job else None
        layers = [{"id": "default", "name": "Default", "available": bool(d["available"]),
                   "format": "png", "min": d["min"], "max": d["max"], "attribution": OSM}]
        for k, v in LAYERS.items():
            have = [a["layers"][k] for a in areas if k in a["layers"]]
            layers.append({"id": k, "name": v["name"], "available": bool(have),
                           "format": v["format"],
                           "min": min((h["min"] for h in have), default=None),
                           "max": max((h["max"] for h in have), default=None),
                           "attribution": v["attribution"]})
        return {"layers": layers, "job": job, "areas": [
            {"name": a["name"], "bbox": a["bbox"], "layers": sorted(a["layers"]),
             "bytes": sum(x["bytes"] for x in a["layers"].values()),
             "complete": all(x["complete"] for x in a["layers"].values()),
             "detail": {k: self.reach(x["detail"]) for k, x in a["layers"].items()}}
            for a in sorted(areas, key=lambda a: a["name"].casefold())]}

    @staticmethod
    def reach(detail):
        return [{"zoom": z, "bbox": list(box)} for z, box in detail]

    @staticmethod
    def check(doc):
        """(name, lat, lon, km, height, layers) of a preload, or ValueError."""
        name, center, km, layers = (doc.get(k) for k in ("name", "center", "km", "layers"))
        high = doc.get("height_km", km)
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not name.isprintable():
            raise ValueError("name must be 1 to 60 printable characters")

        def num(v):
            return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e6
        if not isinstance(center, list) or len(center) != 2 or not all(map(num, center)) or \
                not (-80 <= center[0] <= 80 and -180 <= center[1] <= 180):
            raise ValueError("center must be [latitude, longitude]")
        for v in (km, high):
            if not num(v) or not KM[0] <= v <= KM[1]:
                raise ValueError("km and height_km, the area's sides, must be %g to %g" % KM)
        if not isinstance(layers, list) or not layers or \
                not all(isinstance(k, str) and k in LAYERS for k in layers):
            raise ValueError("layers must be some of " + ", ".join(LAYERS))
        lat, lon = map(float, center)
        if any("service" in LAYERS[k] for k in layers) and \
                not any(w <= lon <= e and s <= lat <= n for w, s, e, n in US):
            raise ValueError("terrain and satellite maps cover only the United States")
        return name.strip(), lat, lon, float(km), float(high), [k for k in LAYERS if k in layers]

    @staticmethod
    def plan(lat, lon, km, high, layers):
        """(bbox, {layer: {"tiles", "bytes", "seconds", "min", "max", "detail"}}):
        bytes and seconds are guesses."""
        bbox = square(lat, lon, km, high)
        if bbox[0] < -180 or bbox[2] > 180:
            raise ValueError("an area can't cross the 180th meridian")
        plan = {k: detail_of(bbox, max(km, high), k) for k in layers}
        for ks, most in (([k for k in layers if k != "street"], MAX_TILES),
                         ([k for k in layers if k == "street"], MAX_STREET)):
            while sum(count_in(plan[k]) for k in ks) > most:
                # the closest detail goes first: it's extra, and the middle's only
                z = max(plan[k][-1][0] for k in ks)
                if all(len(plan[k]) == 1 for k in ks if plan[k][-1][0] == z):
                    if ks == ["street"] and z > 13:     # the far north, where tiles are small
                        plan["street"] = [(13, bbox)]
                        continue
                    raise ValueError("that's more than %d tiles: pick a smaller area or fewer "
                                     "layers" % most)
                for k in ks:
                    if len(plan[k]) > 1 and plan[k][-1][0] == z:
                        plan[k].pop()
        out = {}
        for k, detail in plan.items():
            size, secs = guess(k, detail)
            out[k] = {"tiles": count_in(detail), "bytes": size, "seconds": round(secs, 1),
                      "min": LOW, "max": detail[-1][0], "detail": detail}
        return bbox, out

    def estimate(self, doc):
        _, lat, lon, km, high, layers = self.check(doc)
        _, plan = self.plan(lat, lon, km, high, layers)
        return dict({k: sum(v[k] for v in plan.values()) for k in ("tiles", "bytes")},
                    seconds=round(sum(v["seconds"] for v in plan.values())),
                    layers={k: dict(v, detail=self.reach(v["detail"])) for k, v in plan.items()})

    # -------------------------------------------------------------- actions

    def preload(self, doc):
        """Start fetching an area. The same name and place again adds layers,
        or picks up where an interrupted job stopped."""
        name, lat, lon, km, high, layers = self.check(doc)
        bbox, plan = self.plan(lat, lon, km, high, layers)
        with self.lock:
            self.idle()
            if self.busy():
                raise Conflict("a search is running, and nothing is downloaded during one")
            have = self.areas.get(self.key(name))
            # the same place to a few metres: a client that has only the bbox works out
            # the middle and the sides again, and they come back a digit off
            if have and any(abs(p - q) > 1e-4 for p, q in zip(have["bbox"], bbox)):
                raise Conflict("there's already an area called %s, somewhere else: delete it, or "
                               "pick another name" % have["name"])
            os.makedirs(self.top, exist_ok=True)
            # and what small files waste
            need = sum(v["bytes"] + 2048 * v["tiles"] for v in plan.values())
            free = shutil.disk_usage(self.top).free
            if free < need + SPARE:
                raise Conflict("not enough room: about %d MB needed, %d MB free"
                               % (need / 1e6, free / 1e6))
            a = have or {"v": 1, "name": name, "bbox": list(bbox), "km": km, "height_km": high,
                         "layers": {}}
            before = json.loads(json.dumps(a["layers"]))
            for k, v in plan.items():
                if not a["layers"].get(k, {}).get("complete"):
                    a["layers"][k] = {"min": v["min"], "max": v["max"], "bytes": 0,
                                      "complete": False, "detail": v["detail"]}
            todo = [k for k in plan if not a["layers"][k]["complete"]]
            self.save(a)
            self.areas[self.key(name)] = a
            self.job = Job(name, {k: plan[k] for k in todo})
            threading.Thread(target=self.run, args=(self.job, a, todo, before), name="maps",
                             daemon=True).start()

    def idle(self):
        if self.job is not None and self.job.state in ("running", "paused"):
            raise Conflict("%s is still downloading: wait, or cancel it" % self.job.name)

    def cancel(self, keep=False):
        """Stop the download, and remove the layers it was adding, unless keep:
        then the area stays, not complete, and preload carries on with it."""
        if not isinstance(keep, bool):
            raise ValueError("keep must be true or false")
        with self.lock:
            if self.job is None or self.job.state not in ("running", "paused"):
                raise Conflict("nothing is downloading")
            self.job.keep = keep
            self.job.cancel.set()

    def close(self):
        """rxd is stopping: so does a download, keeping what it has."""
        self.closed = True
        with self.lock:
            if self.job is not None:
                self.job.cancel.set()

    def delete(self, name):
        if not isinstance(name, str):
            raise ValueError("name must be a string")
        with self.lock:
            k = self.key(name.strip())
            if k not in self.areas:
                raise ValueError("there is no area called %s" % name)
            if self.job is not None and self.key(self.job.name) == k:
                self.idle()
            del self.areas[k]
            # out of sight first, so a tile half deleted is never served
            gone = os.path.join(self.top, k + ".deleted")
            shutil.rmtree(gone, ignore_errors=True)
            os.replace(os.path.join(self.top, k), gone)
            shutil.rmtree(gone, ignore_errors=True)

    # ------------------------------------------------------------- fetching

    def run(self, job, a, todo, before):
        try:
            for k in todo:
                (self.vector if "service" not in LAYERS[k] else self.raster)(job, a, k)
                with self.lock:
                    a["layers"][k]["complete"] = True
                    self.save(a)
            job.state = "done"
            self.log("maps: %s is downloaded (%d tiles)" % (job.name, job.done))
        except Stopped:
            # back to what was there before this job, or as far as it got
            with self.lock:
                d = self.path(a["name"])
                for k in todo:
                    if k not in before and not job.keep:
                        del a["layers"][k]
                        shutil.rmtree(os.path.join(d, k), ignore_errors=True)
                if a["layers"]:
                    self.save(a)
                else:
                    self.areas.pop(self.key(a["name"]), None)
                    shutil.rmtree(d, ignore_errors=True)
            job.state = "cancelled"
        except Exception as e:  # noqa: BLE001 - the job says what went wrong
            # What was fetched stays: asking again carries on from there.
            job.error = str(e) or e.__class__.__name__
            with self.lock:
                try:
                    self.save(a)
                except OSError:
                    pass
                job.state = "failed"    # last: from here another may start
            self.log("maps: %s failed: %s" % (job.name, job.error))

    def rest(self, job, secs):
        if self.sleep is not None:
            self.sleep(secs)
        else:
            job.cancel.wait(secs)

    def ask(self, url, span=None):
        """One request, once there are fewer than WORKERS under way."""
        with self.gate:
            return self.get(url, span)

    def fetch(self, job, url, span=None):
        """One polite request: never during a search, and slower when refused."""
        for k in range(TRIES):
            while self.busy() and not job.cancel.is_set():   # close() sets it too
                job.set("paused")
                self.rest(job, 2.0)
            if self.closed:
                raise OSError("rxd stopped: add the area again to carry on")
            if job.cancel.is_set():
                raise Stopped
            job.set("running")
            try:
                return self.ask(url, span)
            except FileNotFoundError:
                raise
            except OSError as e:
                if k + 1 == TRIES or getattr(e, "code", 500) in (400, 401, 403, 410, 416):
                    raise
                self.rest(job, max(BACKOFF * 2 ** k, getattr(e, "wait", 0.0)))
        raise AssertionError

    def keep(self, a, layer, z, x, y, data):
        self.write(os.path.join(self.path(a["name"]), layer, str(z), str(x), str(y)), data)

    @staticmethod
    def write(f, data):
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f + ".tmp", "wb") as fh:
            fh.write(data)
        os.replace(f + ".tmp", f)

    def got(self, job, a, layer, n, size, new=True):
        """n more tiles are in: new if they were fetched, rather than here already."""
        with self.lock:
            job.done += n
            a["layers"][layer]["bytes"] += size
            secs = job.tile[layer] * n
            if new:
                job.worked += secs
            else:
                job.work = max(job.worked, job.work - secs)

    def have(self, a, layer, z, x, y):
        try:
            return os.path.getsize(os.path.join(self.path(a["name"]), layer, str(z), str(x), str(y)))
        except OSError:
            return None

    def each(self, job, items, work):
        """work(item) for every item, WORKERS at a time, stopping at the first
        failure or a cancel."""
        with ThreadPoolExecutor(WORKERS, "maps") as pool:
            going, items, err = set(), iter(items), None
            while err is None:
                for it in items:
                    going.add(pool.submit(work, it))
                    if len(going) >= 2 * WORKERS:
                        break
                if not going:
                    return
                done, going = wait(going, return_when=FIRST_COMPLETED)
                err = next((f.exception() for f in done if f.exception()), None)
            for f in going:
                f.cancel()
        raise err

    def raster(self, job, a, layer):
        spec, v = LAYERS[layer], a["layers"][layer]
        v["bytes"] = 0

        def one(t):
            size = self.have(a, layer, *t)
            new = size is None
            if new:
                z, x, y = t
                try:
                    data = self.fetch(job, USGS % (spec["service"], z, y, x))
                except FileNotFoundError:
                    data = b""      # nothing there: the sea, or over the border
                if data and not kind_of(data)[0].startswith("image/"):
                    raise OSError("the map server sent something that isn't a map tile")
                if data:
                    self.keep(a, layer, z, x, y, data)
                size = len(data)
            self.got(job, a, layer, 1, size, new)
        self.each(job, tiles_in(v["detail"]), one)

    def build(self, fetch):
        """(url, PMTiles) of the newest daily build, read with fetch(url, span)."""
        for back in range(8):
            url = PROTOMAPS % time.strftime("%Y%m%d", time.gmtime(self.today() - back * 86400))
            try:
                pm = PMTiles(lambda span, url=url: fetch(url, span))
            except FileNotFoundError:
                continue
            version = str(pm.meta.get("version", ""))
            if version.split(".")[0] != SCHEMA:
                raise OSError("Protomaps' tiles are now version %s, and rxd knows version %s"
                              % (version or "unknown", SCHEMA))
            return url, pm
        raise OSError("no Protomaps build from the past week")

    def vector(self, job, a, layer):
        v = a["layers"][layer]
        v["bytes"] = 0
        url, pm = self.build(lambda url, span: self.fetch(job, url, span))
        want = {}
        for t in tiles_in(v["detail"]):
            size = self.have(a, layer, *t)
            if size is None:
                want[tile_id(*t)] = t
            else:
                self.got(job, a, layer, 1, size, new=False)
        at = pm.find(want)
        self.got(job, a, layer, len(want) - len(at), 0)     # nothing on them
        users = {}
        for i, span in at.items():
            users.setdefault(span, []).append(want[i])
        if any(n > TILE_MAX for _, n in users):
            raise ValueError("a street tile is too big to be one")

        def one(batch):
            (first, n), spans = batch
            data = self.fetch(job, url, (first, n))
            for off, size in spans:
                tile = data[off - first:off - first + size]
                if pm.tile_packing == 2 and tile[:2] != b"\x1f\x8b":
                    raise OSError("the map server sent something that isn't a map tile")
                for t in users[(off, size)]:
                    self.keep(a, layer, *t, tile)
                    self.got(job, a, layer, 1, size)
        self.each(job, batches(users), one)

    # ------------------------------------------------------------- overview

    def over_path(self, z, x, y):
        return os.path.join(self.top, "overview", str(z), str(x), str(y))

    def overview(self, doc):
        """{"tiles": ["Z/X/Y"], "error"}: the street tiles of one zoom over a
        box, for choosing an area on. Those not here yet are fetched, as many
        as can be: error says why some are missing. Only a person opening the
        picker asks for this."""
        bbox, z = doc.get("bbox"), doc.get("zoom")
        if not isinstance(bbox, list) or len(bbox) != 4 or \
                not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bbox) or \
                not (-180 <= bbox[0] < bbox[2] <= 180 and -85 <= bbox[1] < bbox[3] <= 85):
            raise ValueError("bbox must be [west, south, east, north]")
        if not isinstance(z, int) or isinstance(z, bool) or not OVER_ZOOM[0] <= z <= OVER_ZOOM[1]:
            raise ValueError("zoom must be %d to %d" % OVER_ZOOM)
        if count_of(bbox, z, z) > OVER_TILES:
            raise ValueError("that's more than %d tiles: ask for a lower zoom" % OVER_TILES)
        every, error = list(tiles_of(bbox, z, z)), None

        def absent():
            return [t for t in every if t not in self.over_none and
                    not os.path.exists(self.over_path(*t))]
        with self.over:
            want = absent()
            if want:
                try:
                    self.over_fetch(want)
                except (OSError, ValueError, Conflict) as e:
                    self.over_pm, error = None, str(e) or e.__class__.__name__
        return {"tiles": ["%d/%d/%d" % t for t in every if os.path.exists(self.over_path(*t))],
                "error": error}

    def over_fetch(self, want):
        def fetch(url, span):
            # once, and no waiting: someone is looking at the screen
            if self.busy():
                raise Conflict("a search is running, and nothing is downloaded during one")
            if self.closed:
                raise OSError("rxd is stopping")
            return self.ask(url, span)
        os.makedirs(self.top, exist_ok=True)
        if shutil.disk_usage(self.top).free < SPARE:
            raise Conflict("not enough room on the disk")
        if self.over_pm is None or time.monotonic() - self.over_pm[0] > OVER_FRESH:
            url, pm = self.build(fetch)
            read = {}       # the archive's directories, which the next look needs too

            def again(span):
                if span not in read:
                    if len(read) > 60:
                        read.clear()
                    read[span] = fetch(url, span)
                return read[span]
            pm.get = again
            self.over_pm = time.monotonic(), url, pm
        _, url, pm = self.over_pm
        ids = {tile_id(*t): t for t in want}
        at, users = pm.find(ids), {}
        self.over_none |= {t for i, t in ids.items() if i not in at}
        for i, span in at.items():
            users.setdefault(span, []).append(ids[i])
        if any(n > TILE_MAX for _, n in users):
            raise ValueError("a street tile is too big to be one")

        def one(batch):
            (first, n), spans = batch
            data = fetch(url, (first, n))
            for off, size in spans:
                tile = data[off - first:off - first + size]
                if pm.tile_packing == 2 and tile[:2] != b"\x1f\x8b":
                    raise OSError("the map server sent something that isn't a map tile")
                for t in users[(off, size)]:
                    self.write(self.over_path(*t), tile)
        self.each(None, batches(users), one)
        self.over_trim()

    def over_trim(self):
        """Keep the OVER_KEEP tiles fetched last."""
        have = []
        for d, _, names in os.walk(os.path.join(self.top, "overview")):
            for n in names:
                f = os.path.join(d, n)
                have.append((os.path.getmtime(f), f))
        for _, f in sorted(have)[:-OVER_KEEP]:
            os.unlink(f)
