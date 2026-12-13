#!/usr/bin/env python3
"""A pretend rxd for working on the web UI's Find view: it serves
clients/web/index.html and replays a hike through the Find, track, maps and
tiles endpoints (docs/API.md), with no radio, GPS or internet. Standard library only.

    python3 tests/find_mock.py                       # http://localhost:8099/
    python3 tests/find_mock.py --speed 20 --at 1500  # 25 minutes in, 20x time

Its state is changed while it runs, to see every case the page has to show:

    curl 'http://localhost:8099/mock?fix=0'          # no GPS fix
    still=1      standing still (no heading)         air=0|1|none  target off, on, not known
    clipped=1    too strong to measure               down=1        stop answering
    legacy=1     an rxd without Find                 layers=street,satellite   what's on disk
    bare=terrain listed, but with no tiles here      at=1500, speed=20, state=idle|running|stopped
    problem=TEXT one line of problems                big=1         a track of 36,000 points

--hike FILE replays another hike: JSON with "track" [[x, y, dB]] 5 m apart, in
metres east and north of ORIGIN, "st" (the areas: "i", "course", "km2", "to"
[m, deg], "A" [outline rings, core rings]) and "V" (lines and shapes by kind).
--images DIR cuts terrain and satellite from topo.jpg and sat.jpg (needs Pillow).
"""
import argparse
import gzip
import json
import math
import os
import struct
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "clients", "web", "index.html")
ORIGIN = (42.4310, -71.3540)          # the south-west corner of the pretend country
EXTENT = (2546.8, 1778.1)             # its size, metres
KY = 111132.0
KX = 111320.0 * math.cos(math.radians(42.4390))
WALK = 1.4                            # m/s


def lonlat(x, y):
    return [round(ORIGIN[1] + x / KX, 7), round(ORIGIN[0] + y / KY, 7)]


def demo_hike():
    """An invented hike: a bent walk round a pond to a transmitter."""
    way = [(1630, 1005), (1250, 1180), (900, 1120), (620, 800), (700, 480), (1150, 420), (1500, 520), (1890, 730)]
    target = (1950, 720)
    pts = []
    for (ax, ay), (bx, by) in zip(way, way[1:]):
        n = int(math.hypot(bx - ax, by - ay) / 5)
        for k in range(n):
            f = k / n
            w = 18 * math.sin(f * 9) * math.sin(f * math.pi)
            pts.append((ax + (bx - ax) * f + w, ay + (by - ay) * f - w))
    track = [[round(x, 1), round(y, 1),
              round(-20 - 28 * math.log10(max(3, math.hypot(x - target[0], y - target[1]))) + 3 * math.sin(i / 9), 1)]
             for i, (x, y) in enumerate(pts)]

    def blob(cx, cy, r):
        return [[round(cx + r * (1 + .18 * math.sin(3 * a + r)) * math.cos(a)),
                 round(cy + r * (1 + .12 * math.cos(2 * a)) * math.sin(a))] for a in (k * math.tau / 48 for k in range(49))]
    st = []
    for f, r, off in ((.13, 1150, 420), (.35, 620, 260), (.6, 360, 130), (.8, 210, 60), (.97, 90, 20)):
        i = int(f * (len(track) - 1))
        c = (target[0] - off, target[1] + off * .6)
        p = track[i]
        v = (c[0] - p[0], c[1] - p[1])
        st.append({"i": i, "course": 0, "km2": round(math.pi * r * r / 1e6, 3),
                   "to": [math.hypot(*v), math.degrees(math.atan2(*v)) % 360],
                   "A": [[blob(*c, r)], [blob(*c, r * .55)]]})
    ring = [[round(1060 + 260 * math.cos(a) * (1 + .2 * math.sin(2 * a))), round(800 + 190 * math.sin(a))]
            for a in (k * math.tau / 40 for k in range(41))]
    box = [[[x, y], [x + 22, y], [x + 22, y + 15], [x, y + 15], [x, y]] for x in range(1700, 2300, 70) for y in (1180, 1260, 1340)]
    return {"track": track, "st": st, "V": {
        "trunk": [[[0, 1500], [900, 1420], [2547, 1560]]],
        "road": [[[1640, 0], [1600, 600], [1660, 1000], [1700, 1500]], [[1660, 1225], [2540, 1225]]],
        "minor": [[[1660, 1310], [2400, 1310]]], "path": [[p[:2] for p in track[::4]]],
        "rail": [[[300, 0], [500, 900], [420, 1778]]], "water": [ring], "wet": [], "bld": box}}


# ---------------------------------------------------------------- tiles
def mercator(lat, lon, z):
    n = 2 ** z
    return ((lon + 180) / 360 * n, (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)


def unmercator(x, y, z):
    n = 2 ** z
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n)))), x / n * 360 - 180


def varint(n):
    out = bytearray()
    while n > 127:
        out.append(n & 127 | 128)
        n >>= 7
    out.append(n)
    return bytes(out)


def field(num, body):
    return varint(num << 3 | 2) + varint(len(body)) + body


def number(num, n):
    return varint(num << 3) + varint(n)


def zigzag(n):
    return varint(n * 2 if n >= 0 else -n * 2 - 1)


def mvt(layers):
    """{layer: [(type 1..3, [[(x, y), ...], ...], {tag: text})]} -> a Mapbox vector tile."""
    out = b""
    for name, feats in layers.items():
        keys, vals, body = [], [], b""
        for kind, parts, tags in feats:
            t = b""
            for k, v in tags.items():
                if k not in keys:
                    keys.append(k)
                if v not in vals:
                    vals.append(v)
                t += varint(keys.index(k)) + varint(vals.index(v))
            g, cx, cy = b"", 0, 0
            for pts in parts:
                pts = pts[:-1] if kind == 3 and pts[0] == pts[-1] else pts
                for i, (x, y) in enumerate(pts):
                    if i == 0:
                        g += varint(1 << 3 | 1)
                    elif i == 1:
                        g += varint((len(pts) - 1) << 3 | 2)
                    g += zigzag(x - cx) + zigzag(y - cy)
                    cx, cy = x, y
                if kind == 3:
                    g += varint(1 << 3 | 7)
            body += field(2, field(2, t) + number(3, kind) + field(4, g))
        out += field(3, number(15, 2) + field(1, name.encode()) + body +
                     b"".join(field(3, k.encode()) for k in keys) +
                     b"".join(field(4, field(1, v.encode())) for v in vals) + number(5, 4096))
    return out


STREET = {"trunk": ("roads", 2, {"kind": "major_road", "kind_detail": "trunk", "name": "Concord Turnpike"}),
          "road": ("roads", 2, {"kind": "major_road", "kind_detail": "secondary", "name": "Walden Street"}),
          "minor": ("roads", 2, {"kind": "minor_road", "kind_detail": "residential"}),
          "path": ("roads", 2, {"kind": "path", "kind_detail": "footway"}),
          "rail": ("roads", 2, {"kind": "rail"}), "water": ("water", 3, {"kind": "lake"}),
          "wet": ("landuse", 3, {"kind": "wetland"}), "bld": ("buildings", 3, {"kind": "building"})}


def street_tile(hike, z, x, y):
    def at(p):
        lon, lat = lonlat(*p)
        mx, my = mercator(lat, lon, z)
        return round((mx - x) * 4096), round((my - y) * 4096)

    def near(pts):
        return (max(p[0] for p in pts) > -256 and min(p[0] for p in pts) < 4352 and
                max(p[1] for p in pts) > -256 and min(p[1] for p in pts) < 4352)
    full = [[(-64, -64), (4160, -64), (4160, 4160), (-64, 4160), (-64, -64)]]
    w, h = EXTENT
    wood = [at(p) for p in ((0, 0), (0, h), (w, h), (w, 0), (0, 0))]
    out = {"earth": [(3, full, {"kind": "earth"})], "landuse": [(3, [wood], {"kind": "wood"})] if near(wood) else []}
    for kind, (layer, typ, tags) in STREET.items():
        for line in hike["V"].get(kind, []):
            pts = [at(p) for p in line]
            if len(pts) > 1 and near(pts):
                out.setdefault(layer, []).append((typ, [pts], tags))
    for layer, name, p in (("water", "Walden Pond", (1060, 800)), ("places", "Lincoln", (2000, 1100))):
        q = at(p)
        if 0 <= q[0] < 4096 and 0 <= q[1] < 4096:
            out.setdefault(layer, []).append((1, [[q]], {"kind": "lake" if layer == "water" else "locality", "name": name}))
    return mvt(out)


def png(rows, palette):
    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b))
    raw = b"".join(b"\0" + bytes(r) for r in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, 8, 3, 0, 0, 0)) +
            chunk(b"PLTE", bytes(c for p in palette for c in p)) + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


def drawn_tile(layer, z, x, y):
    """Pretend hills: contours for terrain, dark shades for satellite, land and sea for default."""
    rows = []
    k = 2 ** (15 - z) if layer != "default" else 2 ** (6 - z) / 9
    for j in range(256):
        b = (y + j / 256) * k
        sb = math.sin(b * 5.1)
        row = []
        for i in range(256):
            a = (x + i / 256) * k
            h = math.sin(a * 4.3 + sb) + sb * .7 + math.sin((a + b) * 9) * .3
            if layer == "default":
                row.append(1 if h > .3 else 0)
            elif layer == "terrain":
                row.append(2 if (h * 8) % 1 < .12 else 1 if h > .2 else 0)
            else:
                row.append(max(0, min(7, int((h + 2) * 2 + ((i * 7 + j * 13) % 5) / 5))))
        rows.append(row)
    return png(rows, {"default": [(205, 214, 219), (240, 238, 232)],
                      "terrain": [(232, 240, 214), (205, 226, 190), (168, 120, 78)]}.get(
                          layer, [(28 + 11 * n, 40 + 10 * n, 24 + 8 * n) for n in range(8)]))


def photo_tile(path, z, x, y):
    import io
    from PIL import Image
    im = Image.open(path)
    n, w = unmercator(x, y, z)
    s, e = unmercator(x + 1, y + 1, z)
    fx, fy = im.width / EXTENT[0], im.height / EXTENT[1]
    box = [(w - ORIGIN[1]) * KX * fx, im.height - (n - ORIGIN[0]) * KY * fy,
           (e - ORIGIN[1]) * KX * fx, im.height - (s - ORIGIN[0]) * KY * fy]
    if box[2] < 0 or box[0] > im.width or box[3] < 0 or box[1] > im.height:
        return None
    out = io.BytesIO()
    im.transform((256, 256), Image.Transform.EXTENT, box, Image.Resampling.BILINEAR, fillcolor=(236, 234, 228)).save(out, "JPEG", quality=80)
    return out.getvalue()


# ---------------------------------------------------------------- the search
class Mock:
    def __init__(self, hike=None, speed=1.0, at=0.0, state="running", images=None):
        self.hike, self.images = hike or demo_hike(), images
        self.lock = threading.Lock()
        self.knob = {"fix": "1", "still": "0", "air": "1", "clipped": "0", "down": "0", "legacy": "0", "big": "0",
                     "bare": "", "problem": "", "layers": "street,terrain,satellite"}
        self.state, self.walked, self.speed, self.mark, self.n = state, at, speed, time.time(), 1
        self.areas = [{"name": "Walden", "bbox": lonlat(0, 0) + lonlat(*EXTENT),
                       "layers": ["street", "terrain", "satellite"], "bytes": 31400000}]
        self.job, self.tune = None, {"freq": 88900000, "mode": "WFM"}

    def secs(self):
        """Seconds of hike so far."""
        t = time.time()
        if self.state == "running" and self.knob["still"] == "0":
            self.walked += (t - self.mark) * self.speed
        self.mark = t
        return min(self.walked, (len(self.hike["track"]) - 1) * 5 / WALK)

    def set(self, q):
        with self.lock:
            self.secs()
            for k, v in q.items():
                if k == "at":
                    self.walked = float(v)
                elif k == "speed":
                    self.speed = float(v)
                elif k == "state":
                    self.state = v
                elif k in self.knob:
                    self.knob[k] = v

    def index(self):
        return int(self.secs() * WALK / 5)

    def find(self):
        with self.lock:
            tr, k, i, t = self.hike["track"], self.knob, self.index(), self.secs()
            doc = {"state": self.state, "id": None, "hz": self.tune["freq"], "mode": self.tune["mode"], "started": None,
                   "elapsed_s": 0, "distance_m": 0, "readings": 0, "seq": 0, "target_on_air": None, "position": None,
                   "heading": None, "signal": None, "area": None, "resumable": self.state == "stopped",
                   "problems": [k["problem"]] if k["problem"] else []}
            f = min(t * WALK / 5 - i, 1) if i + 1 < len(tr) else 0
            a, b = tr[i], tr[min(i + 1, len(tr) - 1)]
            x, y = a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f
            lon, lat = lonlat(x, y)
            if k["fix"] == "1" and self.state == "running":   # the GPS is only read while it runs
                doc["position"] = {"lat": lat, "lon": lon, "accuracy_m": 4.5,
                                   "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            if self.state == "idle":
                return doc
            p = tr[max(0, i - 8)]
            if k["still"] == "0" and k["fix"] == "1" and self.state == "running" and i:
                doc["heading"] = {"deg": round(math.degrees(math.atan2(x - p[0], y - p[1])) % 360, 1), "source": "gps"}
            d = a[2] - tr[max(0, i - 20)][2]
            doc.update(id="hike-%d" % self.n, seq=self.seq(i), elapsed_s=round(t), distance_m=i * 5, readings=i * 35,
                       started=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - t)),
                       target_on_air={"1": True, "0": False}.get(k["air"]))
            if k["air"] == "1" and self.state == "running":
                doc["signal"] = {"db": a[2], "trend": "rising" if d > 2 else "falling" if d < -2 else "steady",
                                 "clipped": k["clipped"] == "1"}
            seen = [s for s in self.hike["st"] if s["i"] <= i]
            if seen:
                s, at = seen[-1], tr[seen[-1]["i"]]
                r = math.radians(s["to"][1])
                cx, cy = at[0] + s["to"][0] * math.sin(r), at[1] + s["to"][0] * math.cos(r)
                clon, clat = lonlat(cx, cy)
                doc["area"] = {
                    "km2": s["km2"], "previous_km2": seen[-2]["km2"] if len(seen) > 1 else None, "confidence": .9,
                    "outline": [[lonlat(*q) for q in ring] for ring in s["A"][0]],
                    "core": [[lonlat(*q) for q in ring] for ring in s["A"][1]],
                    "center": {"lat": clat, "lon": clon}, "distance_m": round(math.hypot(cx - x, cy - y), 1),
                    "bearing_deg": round(math.degrees(math.atan2(cx - x, cy - y)) % 360, 1), "vague": s["km2"] > 2}
            return doc

    def seq(self, i):
        return i + 1 + (36000 if self.knob["big"] == "1" else 0)

    def track(self, after):
        with self.lock:
            tr, i, out, n = self.hike["track"], self.index(), [], 0
            t0 = time.time() - self.secs()
            if self.knob["big"] == "1":          # a long drive before the walk
                for n in range(36000):
                    a = n / 36000 * 9
                    out.append([n + 1, *lonlat(tr[0][0] + 2500 * a * math.sin(a), tr[0][1] + 2500 * a * (math.cos(a) - 1))[::-1],
                                -100.0, t0 - 36000 + n])
                n = 36000
            if self.state != "idle":
                out += [[n + j + 1, *lonlat(*p[:2])[::-1], p[2], round(t0 + j * 5 / WALK, 2)] for j, p in enumerate(tr[:i + 1])]
            points = [p for p in out if p[0] > after][:5000]
            return {"id": "hike-%d" % self.n, "seq": points[-1][0] if points else after, "points": points}

    def act(self, action):
        want = {"start": ("idle", "running"), "stop": ("running", "stopped"),
                "resume": ("stopped", "running"), "discard": ("stopped", "idle")}.get(action)
        if not want:
            return 400, {"error": "action must be start, stop, discard or resume"}
        if self.state != want[0]:
            return 409, {"error": "the search is " + self.state}
        with self.lock:
            self.secs()
            self.state = want[1]
            if action == "start":
                self.walked, self.n = 0.0, self.n + 1
        return 200, self.find()

    def maps(self):
        with self.lock:
            if self.job and self.job["state"] == "running":
                self.job["done"] = min(self.job["total"], int((time.time() - self.job["t0"]) * 60))
                if self.job["done"] >= self.job["total"]:
                    self.areas.append(self.job["area"])
                    self.knob["layers"] = ",".join(sorted(set(self.knob["layers"].split(",")) | set(self.job["area"]["layers"])))
                    self.job["state"] = "done"
            have = self.knob["layers"].split(",") + ["default"]
            return {"layers": [
                {"id": n, "name": n.title(), "available": n in have, "format": f, "min": lo, "max": hi, "attribution": by}
                for n, f, lo, hi, by in (("default", "png", 1, 6, "Natural Earth"), ("street", "mvt", 0, 15, "© OpenStreetMap"),
                                         ("terrain", "png", 5, 16, "USGS Topo"), ("satellite", "jpg", 5, 16, "USGS, USDA"))],
                "areas": self.areas, "job": {k: self.job[k] for k in ("name", "done", "total", "error", "state")} if self.job else None}

    def maps_post(self, b):
        what = b.get("action")
        if what == "cancel":
            if self.job:
                self.job["state"] = "cancelled"
        elif what == "delete":
            self.areas = [a for a in self.areas if a["name"] != b.get("name")]
        elif what == "preload":
            lat, lon = b["center"]
            if not b.get("estimate") and self.state == "running":
                return 409, {"error": "a search is running"}
            per = {"street": .05, "terrain": .11, "satellite": .22}
            size = int(b["km"] ** 2 * 1e6 * sum(per[n] for n in b["layers"]))
            if b.get("estimate"):
                return 200, {"estimate": {"bytes": size, "tiles": size // 18000, "layers": {}}}
            if any(a["name"] == b["name"] for a in self.areas):
                return 409, {"error": "there is already an area called " + b["name"]}
            dy, dx = b["km"] * 500 / KY, b["km"] * 500 / KX
            self.job = {"name": b["name"], "done": 0, "total": max(1, size // 18000), "error": None, "state": "running", "t0": time.time(),
                        "area": {"name": b["name"], "bbox": [lon - dx, lat - dy, lon + dx, lat + dy],
                                 "layers": b["layers"], "bytes": size}}
            return 202, self.maps()
        else:
            return 400, {"error": "action must be preload, cancel or delete"}
        return 200, self.maps()

    def tile(self, layer, z, x, y):
        k = self.knob
        if layer not in k["layers"].split(",") + ["default"] or layer in k["bare"].split(","):
            return None
        if layer == "default":
            return (drawn_tile(layer, z, x, y), "image/png") if 1 <= z <= 6 else None
        # only what was preloaded: the pretend country, and a little round it
        n, w = unmercator(x, y, z)
        s, e = unmercator(x + 1, y + 1, z)
        a, b = lonlat(-300, -300), lonlat(EXTENT[0] + 300, EXTENT[1] + 300)
        if e < a[0] or w > b[0] or n < a[1] or s > b[1]:
            return None
        if layer == "street":
            return street_tile(self.hike, z, x, y), "application/vnd.mapbox-vector-tile"
        if self.images:
            t = photo_tile(os.path.join(self.images, "topo.jpg" if layer == "terrain" else "sat.jpg"), z, x, y)
            return (t, "image/jpeg") if t else None
        return drawn_tile(layer, z, x, y), "image/png"

    def status(self):
        return {"api_version": 1, "version": "0.0.0-mock", "running": True, "error": None, "blocks": int(time.time() * 10),
                "dropped": 0, "dsp_cpu": .2, "level_dbfs": -42.0, "gains": [0, 20, 40], "gain_db": 20, "volume": 0,
                "bandwidth": 150000, "view_hz": None, "upconverter_hz": 0, "offset_mode": "auto", "squelch": None,
                "profile": "fm", "decoder": None, "station": {"call": "KA1PID", "grid": "FN42hk"},
                "clock": {"synced": True, "source": "GPS"}, **self.tune}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", extra=()):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.server.count = getattr(self.server, "count", 0) + 1
        self.send_response(code)
        for k, v in (("Content-Type", ctype), ("Content-Length", str(len(body))), *extra):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def route(self, body=None):
        m, u = self.server.mock, urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
        path = u.path
        if path == "/mock":
            m.set(q)
            return self.send(200, dict(m.knob, state=m.state, at=m.secs(), requests=getattr(self.server, "count", 0)))
        if m.knob["down"] == "1":
            self.close_connection = True
            return self.connection.close()
        if path == "/":
            with open(PAGE, "rb") as fh:
                return self.send(200, fh.read(), "text/html; charset=utf-8", [("Cache-Control", "no-store")])
        path = path[len("/api/v1"):] if path.startswith("/api/v1/") else ""
        if path == "/status":
            return self.send(200, m.status())
        if path == "/tune" and body is not None:
            m.tune.update({k: v for k, v in body.items() if k in m.tune})
            return self.send(200, m.status())
        if path == "/profiles":
            return self.send(200, {"active": "fm", "profiles": [
                {"name": "fm", "freq": 88900000, "mode": "WFM", "description": "Public radio 88.9", "group": "Broadcast FM"},
                {"name": "wx1", "freq": 162550000, "mode": "FM", "description": "NOAA weather WX1", "group": "Weather"}]})
        if m.knob["legacy"] == "0":
            if path == "/find":
                return self.send(*(m.act(body.get("action")) if body is not None else (200, m.find())))
            if path == "/find/track":
                return self.send(200, m.track(int(q.get("after", 0))))
            if path == "/find/export":
                return self.send(200, {"type": "FeatureCollection", "features": []}, extra=[("Content-Disposition", "attachment")])
            if path == "/maps":
                return self.send(*(m.maps_post(body) if body is not None else (200, m.maps())))
            p = path.split("/")
            if path.startswith("/tiles/") and len(p) == 6 and all(s.isdigit() for s in p[3:]):
                t = m.tile(p[2], *map(int, p[3:]))
                if t:
                    body, kind, gz = t[0], t[1], p[2] == "street"
                    return self.send(200, gzip.compress(body) if gz else body, kind,
                                     [("Cache-Control", "no-store")] + [("Content-Encoding", "gzip")] * gz)
        self.send(404, {"error": "not found"})

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}"))


def serve(port=0, **kw):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    srv.mock = Mock(**kw)
    return srv


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--speed", type=float, default=1)
    ap.add_argument("--at", type=float, default=0, help="seconds into the hike")
    ap.add_argument("--state", default="running", choices=("idle", "running", "stopped"))
    ap.add_argument("--hike", help="a hike's JSON, instead of the invented one")
    ap.add_argument("--images", help="a folder with topo.jpg and sat.jpg")
    a = ap.parse_args()
    hike = None
    if a.hike:
        with open(a.hike, encoding="utf-8") as fh:
            hike = json.load(fh)
    srv = serve(a.port, hike=hike, speed=a.speed, at=a.at, state=a.state, images=a.images)
    print("http://localhost:%d/" % srv.server_port, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
