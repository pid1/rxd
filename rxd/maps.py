"""maps: map layers kept on this machine, for Find and the station map.

Someone picks an area while there's internet, and its tiles are downloaded
once, as a background job. After that everything is read from disk: looking
at a map never fetches anything, and nothing is fetched while a search runs.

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
area.json and LAYER/Z/X/Y. Tiles are kept exactly as they came.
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
USGS = "https://basemap.nationalmap.gov/arcgis/rest/services/%s/MapServer/tile/%d/%d/%d"  # z, y, x
PROTOMAPS = "https://build.protomaps.com/%s.pmtiles"    # YYYYMMDD; a week of them is kept
SCHEMA = "4"                        # the Protomaps tiles' major version clients can draw
AGENT = "offline-map-preload/1.0"   # generic: says what it does, and nothing about whose it is

OSM = "© OpenStreetMap contributors"
LAYERS = {
    "street": {"name": "Street", "format": "mvt", "attribution": "Protomaps " + OSM,
               "top": 15, "bytes": 45000},
    "terrain": {"name": "Terrain", "format": "jpg", "service": "USGSTopo", "top": 16,
                "attribution": "USGS The National Map", "bytes": 18000},
    "satellite": {"name": "Satellite", "format": "jpg", "service": "USGSImageryOnly", "top": 16,
                  "attribution": "USGS The National Map, USDA", "bytes": 24000},
}
LOW = 7                     # the world map already here goes to zoom 6
KM = (0.5, 130.0)           # an area's side
MAX_TILES = 20000           # in one area
SPARE = 300e6               # bytes to leave free on the disk
WORKERS = 4                 # requests at once, at most
TRIES, BACKOFF = 5, 1.5     # per request, and seconds doubling between them
TILE_MAX = 4 << 20          # no tile is bigger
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


def square(lat, lon, km):
    """(west, south, east, north) of a square km on a side."""
    dlat = km / 2 / 111.2
    dlon = dlat / math.cos(math.radians(lat))
    return (round(lon - dlon, 6), round(lat - dlat, 6), round(lon + dlon, 6), round(lat + dlat, 6))


def top_zoom(km, top):
    """The most detail an area this size gets."""
    return min(top, 16 if km <= 16 else 15 if km <= 32 else 14 if km <= 64 else 13)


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
    def __init__(self, name, total):
        self.name, self.total, self.done = name, total, 0
        self.error, self.state = None, "running"
        self.cancel = threading.Event()

    def doc(self):
        return {"name": self.name, "done": self.done, "total": self.total,
                "error": self.error, "state": self.state}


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
                [int(v) for x in a["layers"].values() for v in (x["min"], x["max"], x["bytes"])]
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
        if layer not in LAYERS or not 0 <= z <= 22 or not (0 <= x < 1 << z and 0 <= y < 1 << z):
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
             "complete": all(x["complete"] for x in a["layers"].values())}
            for a in sorted(areas, key=lambda a: a["name"].casefold())]}

    @staticmethod
    def check(doc):
        """(name, lat, lon, km, layers) of a preload, or ValueError."""
        name, center, km, layers = (doc.get(k) for k in ("name", "center", "km", "layers"))
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not name.isprintable():
            raise ValueError("name must be 1 to 60 printable characters")

        def num(v):
            return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e6
        if not isinstance(center, list) or len(center) != 2 or not all(map(num, center)) or \
                not (-80 <= center[0] <= 80 and -180 <= center[1] <= 180):
            raise ValueError("center must be [latitude, longitude]")
        if not num(km) or not KM[0] <= km <= KM[1]:
            raise ValueError("km, the area's side, must be %g to %g" % KM)
        if not isinstance(layers, list) or not layers or \
                not all(isinstance(k, str) and k in LAYERS for k in layers):
            raise ValueError("layers must be some of " + ", ".join(LAYERS))
        lat, lon = map(float, center)
        if any("service" in LAYERS[k] for k in layers) and \
                not any(w <= lon <= e and s <= lat <= n for w, s, e, n in US):
            raise ValueError("terrain and satellite maps cover only the United States")
        return name.strip(), lat, lon, float(km), [k for k in LAYERS if k in layers]

    @staticmethod
    def plan(lat, lon, km, layers):
        """(bbox, {layer: {"tiles", "bytes", "min", "max"}}): bytes is a guess."""
        bbox, out = square(lat, lon, km), {}
        if bbox[0] < -180 or bbox[2] > 180:
            raise ValueError("an area can't cross the 180th meridian")
        for k in layers:
            hi = top_zoom(km, LAYERS[k]["top"])
            n = count_of(bbox, LOW, hi)
            out[k] = {"tiles": n, "bytes": n * LAYERS[k]["bytes"], "min": LOW, "max": hi}
        if sum(v["tiles"] for v in out.values()) > MAX_TILES:
            raise ValueError("that's more than %d tiles: pick a smaller area or fewer layers"
                             % MAX_TILES)
        return bbox, out

    def estimate(self, doc):
        _, lat, lon, km, layers = self.check(doc)
        _, plan = self.plan(lat, lon, km, layers)
        return {"tiles": sum(v["tiles"] for v in plan.values()),
                "bytes": sum(v["bytes"] for v in plan.values()), "layers": plan}

    # -------------------------------------------------------------- actions

    def preload(self, doc):
        """Start fetching an area. The same name and place again adds layers,
        or picks up where an interrupted job stopped."""
        name, lat, lon, km, layers = self.check(doc)
        bbox, plan = self.plan(lat, lon, km, layers)
        with self.lock:
            self.idle()
            if self.busy():
                raise Conflict("a search is running, and nothing is downloaded during one")
            have = self.areas.get(self.key(name))
            if have and have["bbox"] != list(bbox):
                raise Conflict("there's already an area called %s, somewhere else: delete it, or "
                               "pick another name" % have["name"])
            os.makedirs(self.top, exist_ok=True)
            need = sum(v["bytes"] for v in plan.values())
            free = shutil.disk_usage(self.top).free
            if free < need + SPARE:
                raise Conflict("not enough room: about %d MB to download, %d MB free"
                               % (need / 1e6, free / 1e6))
            a = have or {"v": 1, "name": name, "bbox": list(bbox), "km": km, "layers": {}}
            before = json.loads(json.dumps(a["layers"]))
            for k, v in plan.items():
                if not a["layers"].get(k, {}).get("complete"):
                    a["layers"][k] = {"min": v["min"], "max": v["max"], "bytes": 0,
                                      "complete": False}
            todo = [k for k in plan if not a["layers"][k]["complete"]]
            self.save(a)
            self.areas[self.key(name)] = a
            self.job = Job(name, sum(plan[k]["tiles"] for k in todo))
            threading.Thread(target=self.run, args=(self.job, a, todo, before), name="maps",
                             daemon=True).start()

    def idle(self):
        if self.job is not None and self.job.state in ("running", "paused"):
            raise Conflict("%s is still downloading: wait, or cancel it" % self.job.name)

    def cancel(self):
        with self.lock:
            if self.job is None or self.job.state not in ("running", "paused"):
                raise Conflict("nothing is downloading")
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
            # back to what was there before this job
            with self.lock:
                d = self.path(a["name"])
                for k in todo:
                    if k not in before:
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

    def fetch(self, job, url, span=None):
        """One polite request: never during a search, and slower when refused."""
        for k in range(TRIES):
            while self.busy() and not job.cancel.is_set():   # close() sets it too
                job.state = "paused"
                self.rest(job, 2.0)
            if self.closed:
                raise OSError("rxd stopped: add the area again to carry on")
            if job.cancel.is_set():
                raise Stopped
            job.state = "running"
            try:
                return self.get(url, span)
            except FileNotFoundError:
                raise
            except OSError as e:
                if k + 1 == TRIES or getattr(e, "code", 500) in (400, 401, 403, 410, 416):
                    raise
                self.rest(job, max(BACKOFF * 2 ** k, getattr(e, "wait", 0.0)))
        raise AssertionError

    def keep(self, a, layer, z, x, y, data):
        d = os.path.join(self.path(a["name"]), layer, str(z), str(x))
        os.makedirs(d, exist_ok=True)
        f = os.path.join(d, str(y))
        with open(f + ".tmp", "wb") as fh:
            fh.write(data)
        os.replace(f + ".tmp", f)

    def got(self, job, a, layer, n, size):
        with self.lock:
            job.done += n
            a["layers"][layer]["bytes"] += size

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
            if size is None:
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
            self.got(job, a, layer, 1, size)
        self.each(job, tiles_of(a["bbox"], v["min"], v["max"]), one)

    def build(self, job):
        """(url, PMTiles) of the newest daily build."""
        for back in range(8):
            url = PROTOMAPS % time.strftime("%Y%m%d", time.gmtime(self.today() - back * 86400))
            try:
                pm = PMTiles(lambda span, url=url: self.fetch(job, url, span))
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
        url, pm = self.build(job)
        want = {}
        for t in tiles_of(a["bbox"], v["min"], min(v["max"], pm.hi)):
            size = self.have(a, layer, *t)
            if size is None:
                want[tile_id(*t)] = t
            else:
                self.got(job, a, layer, 1, size)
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
