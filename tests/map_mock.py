"""A made-up map server on this machine, for the end-to-end tests of Preload
maps: a Protomaps archive whose every tile is the same crossroads by the same
town, and picture tiles, over HTTP as the real ones are.

    with MapServer() as srv:
        live.Live(..., env=srv.env)
"""
import gzip
import http.server
import json
import os
import re
import struct
import threading
import time
import zlib

import maps
from test_maps import packed, varint


def field(n, body):
    return varint(n << 3 | 2) + varint(len(body)) + body


def feature(kind, tags, moves):
    """A vector tile's feature; moves are [(command, [(dx, dy), ...])]."""
    geo = b""
    for cmd, steps in moves:
        geo += varint(len(steps) << 3 | cmd)
        for step in steps:
            geo += b"".join(varint(v << 1 if v >= 0 else -v * 2 - 1) for v in step)
    return field(2, field(2, b"".join(map(varint, tags))) + b"\x18" + bytes([kind]) + field(4, geo))


def layer(name, keys, values, features):
    return field(3, field(1, name) + b"".join(features) + b"".join(field(3, k) for k in keys) +
                 b"".join(field(4, field(1, v)) for v in values) + b"\x28" + varint(4096) + b"\x78\x02")


TILE = gzip.compress(
    layer(b"roads", [b"kind"], [b"highway", b"minor_road"], [
        feature(2, [0, 0], [(1, [(0, 2048)]), (2, [(4096, 0)])]),
        feature(2, [0, 1], [(1, [(1024, 0)]), (2, [(0, 4096)])])]) +
    layer(b"places", [b"kind", b"kind_detail", b"name"], [b"locality", b"town", b"Exampleton"],
          [feature(1, [0, 0, 1, 1, 2, 2], [(1, [(2048, 1500)])])]), mtime=0)


def archive():
    """A PMTiles v3 archive of the whole world: a run of tiles for each zoom."""
    root = packed([(maps.tile_id(z, 0, 0), 4 ** z, len(TILE), 0) for z in range(16)])
    meta = gzip.compress(json.dumps({"version": "4.0.0"}).encode())
    a = 127 + len(root)
    b = a + len(meta)
    head = b"PMTiles\x03" + struct.pack("<8Q", 127, len(root), a, len(meta), b, 0, b, len(TILE))
    head += struct.pack("<3Q", 0, 0, 0) + bytes([1, 2, 2, 1, 0, 15])
    return head.ljust(127, b"\0") + root + meta + TILE


def picture(rgb):
    def chunk(name, body):
        return struct.pack(">I", len(body)) + name + body + struct.pack(">I", zlib.crc32(name + body))
    rows = b"".join(b"\0" + bytes(rgb) * 256 for _ in range(256))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def world(top, zooms=range(1, 5)):
    """A world map as rx installs one, less deep: $RXD_TILES for a Live."""
    first = os.path.join(top, "tile")
    with open(first, "wb") as fh:
        fh.write(picture((200, 210, 205)))
    for z in zooms:
        for x in range(2 ** z):
            os.makedirs(os.path.join(top, str(z), str(x)))
            for y in range(2 ** z):
                os.link(first, os.path.join(top, str(z), str(x), "%d.png" % y))
    return top


class MapServer:
    """asked is every path so far. status answers with that code instead, and
    delay holds each answer up."""

    def __init__(self):
        srv = self
        self.asked, self.status, self.delay = [], None, 0
        pm, pics = archive(), {"USGSTopo": picture((222, 214, 190)),
                               "USGSImageryOnly": picture((70, 90, 60))}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                srv.asked.append(self.path)
                time.sleep(srv.delay)
                code, body = 200, pics.get(self.path.split("/")[1])
                if self.path.endswith(".pmtiles"):
                    first, last = map(int, re.match(r"bytes=(\d+)-(\d+)$", self.headers["Range"]).groups())
                    code, body = 206, pm[first:last + 1]
                if srv.status:
                    code, body = srv.status, b""
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d/" % self.http.server_port
        self.env = {"RXD_PROTOMAPS": url + "%s.pmtiles", "RXD_USGS": url + "%s/%d/%d/%d"}

    def close(self):
        self.http.shutdown()
        self.http.server_close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
