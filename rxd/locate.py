#!/usr/bin/env python3
"""locate: where a fixed transmitter probably is, from how strong it was where.

rxd's Find (find.py) runs this as a process of its own, at low priority:

  locate.py --worker     one JSON request per line in, one JSON answer out

A request holds the places measured, in metres east and north of an origin,
with the strength at each. The answer is where one transmitter that stays put
would have to be to explain them: the smallest area holding 90% of the
probability (and the 50% one inside it), as rings ready for a map.

How it works. Strength falls with the log of distance, and terrain, buildings
and reflections move it about by an unknown amount. Every candidate position
is scored by how well that explains all the places at once, without knowing
the transmitter's power, how fast strength falls here (an exponent of 2 to 4)
or how rough the terrain is: each is averaged over, not guessed. Roughness
left unknown (Student's t, not a fixed spread) is what keeps the area honest
in clutter.

Places near each other fade together, so they aren't separate evidence: one
place per cell of ground counts, and only one in DIV of those. Standing still
or walking the same street again therefore adds nothing.

Candidates cover everything from beside the track to REACH away, on grids
that coarsen with distance, so the target is never forced inside a map too
small for it. Beforehand, each doubling of distance is taken as a little less
likely than the last (seven tenths), so 100 km away is never ruled out.
Then one finer grid covers just the part that matters.
"""
import json
import math
import os
import sys

for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

import numpy as np  # noqa: E402

EXPONENTS = np.arange(2.0, 4.01, 0.25)
DIV = 10.0              # ground cells per independent reading: see docs/reference.md#find
SPREAD, NU = 6.0, 4.0   # the terrain's prior spread, dB, and how little it's trusted
REACH = 100e3           # metres: as far as a target is looked for
GROUND = (20.0, 200.0)  # metres: the ground cell's limits
FAR = 1.25              # the prior's density falls as distance to the power 2 * FAR
NEAR = 500.0            # metres about the track where it's flat
CELL_MIN = 15.0         # metres: the finest candidate cell
WIDE, FINE = 48, 72     # candidate cells across each coarse grid, and the fine one
MIN_PLACES = 6          # ground cells before there's an area at all
EARTH = 6371008.8


# ------------------------------------------------------------------- places

def plane(lat, lon, lat0, lon0):
    """Degrees -> metres (east, north) of the origin. Flat: good for a search."""
    k = math.radians(1) * EARTH
    return ((np.asarray(lon) - lon0) * k * math.cos(math.radians(lat0)),
            (np.asarray(lat) - lat0) * k)


def unplane(x, y, lat0, lon0):
    k = math.radians(1) * EARTH
    return lat0 + y / k, lon0 + x / (k * math.cos(math.radians(lat0)))


def ground_cell(xy):
    """The ground cell's size: 20 m on a walk, up to 200 m once the track is
    20 km across, as what shapes the signal out there is hills, not houses."""
    extent = float(np.max(np.ptp(xy, axis=0)))
    return min(max(extent / 100.0, GROUND[0]), GROUND[1])


def places(points):
    """Rows of (x, y, db, clipped) -> one row per ground cell, averaged.
    Clipped readings (a lower bound) are kept apart from real ones."""
    p = np.asarray(points, float).reshape(-1, 4)
    if not len(p):
        return p
    size = ground_cell(p[:, :2])
    key = np.column_stack([np.floor(p[:, :2] / size), p[:, 3] > 0.5]).astype(np.int64)
    _, idx = np.unique(key, axis=0, return_inverse=True)
    idx = idx.ravel()
    n = np.bincount(idx)
    return np.column_stack([np.bincount(idx, p[:, k]) / n for k in range(4)])


# ------------------------------------------------------------------ scoring

def score(gx, gy, cell, b):
    """Log likelihood of a transmitter at each candidate (gx, gy), whose cells
    are cell metres across, given places b."""
    out = np.empty(len(gx))
    hard = b[:, 3] > 0.5
    step = max(1, 400000 // len(b))
    r = b[~hard, 2].astype(np.float32)
    rm = float(r.mean())
    rc = r - rm
    for i in range(0, len(gx), step):
        dx = gx[i:i + step, None].astype(np.float32) - b[None, :, 0].astype(np.float32)
        dy = gy[i:i + step, None].astype(np.float32) - b[None, :, 1].astype(np.float32)
        # 5 m up, and no nearer than a candidate cell is sharp
        fall = 5 * np.log10(dx * dx + dy * dy + np.float32(25 + cell * cell / 12))
        f = fall[:, ~hard]
        fm = f.mean(axis=1)
        f = f - fm[:, None]
        # strength = power - n * fall: squared error, any n, without another pass
        ff, fr, rr = (f * f).sum(axis=1), f @ rc, float(rc @ rc)
        n = EXPONENTS[:, None]
        sq = np.maximum(rr + 2 * n * fr + n * n * ff, 0)
        if hard.any():
            for k, e in enumerate(EXPONENTS):
                want = rm + e * (fm[:, None] - fall[:, hard])
                short = np.maximum(b[hard, 2] - want, 0)     # only being weaker is wrong
                sq[k] += (short * short).sum(axis=1)
        ne = max(1.0, len(b) / DIV)
        ll = -(ne + NU) / 2 * np.log(NU * SPREAD ** 2 + ne * sq / len(b))
        out[i:i + step] = np.logaddexp.reduce(ll, axis=0)
    return out


def prior(gx, gy, mid, near):
    """Log density before any reading: flat among the places walked, then
    falling, so a doubling of distance holds 2 ** (2 - 2 * FAR) as much."""
    r2 = (gx - mid[0]) ** 2 + (gy - mid[1]) ** 2
    return np.where(r2 <= REACH ** 2, -FAR * np.log(r2 + near ** 2), -np.inf)


def square(mid, half, n):
    """Cell centres of an n x n grid about mid, and the cells' size."""
    cell = 2 * half / n
    a = (np.arange(n) + 0.5) * cell - half
    gx, gy = np.meshgrid(mid[0] + a, mid[1] + a)
    return gx.ravel(), gy.ravel(), cell


def level(logp, area, share):
    """The log density above which cells hold share of the probability."""
    o = np.argsort(logp)[::-1]
    m = np.exp(logp[o] - logp[o[0]]) * area[o]
    c = np.cumsum(m)
    return float(logp[o[min(int(np.searchsorted(c, share * c[-1])), len(o) - 1)]])


def posterior(b):
    """(x0, y0, cell, log density [ny, nx], log densities and areas outside it)
    of the target's position: a fine grid over the part that matters."""
    lo, hi = b[:, :2].min(axis=0), b[:, :2].max(axis=0)
    mid, extent = (lo + hi) / 2, float((hi - lo).max())
    near = extent / 2 + NEAR
    half, grids, inner = extent / 2 + 400.0, [], 0.0
    while True:
        gx, gy, cell = square(mid, min(half, REACH), WIDE)
        keep = np.maximum(abs(gx - mid[0]), abs(gy - mid[1])) >= inner
        gx, gy = gx[keep], gy[keep]
        grids.append((gx, gy, score(gx, gy, cell, b) + prior(gx, gy, mid, near),
                      np.full(len(gx), cell)))
        if half >= REACH:
            break
        inner, half = half, half * 2
    gx, gy, lp, size = (np.concatenate(c) for c in zip(*grids))
    top = level(lp, size ** 2, 0.985)
    k = lp >= top
    x0, x1 = (gx[k] - 1.5 * size[k]).min(), (gx[k] + 1.5 * size[k]).max()
    y0, y1 = (gy[k] - 1.5 * size[k]).min(), (gy[k] + 1.5 * size[k]).max()
    cell = max(max(x1 - x0, y1 - y0) / FINE, CELL_MIN)
    nx, ny = int(math.ceil((x1 - x0) / cell)), int(math.ceil((y1 - y0) / cell))
    fx, fy = np.meshgrid(x0 + (np.arange(nx) + 0.5) * cell, y0 + (np.arange(ny) + 0.5) * cell)
    fine = score(fx.ravel(), fy.ravel(), cell, b) + prior(fx.ravel(), fy.ravel(), mid, near)
    out = (gx < x0) | (gx > x0 + nx * cell) | (gy < y0) | (gy > y0 + ny * cell)
    return x0, y0, cell, fine.reshape(ny, nx), lp[out], size[out] ** 2


# ----------------------------------------------------------------- outlines

# Marching squares: corner bits (1 SW, 2 SE, 4 NE, 8 NW) -> edges crossed,
# walking with the inside on the left. Edges: 0 S, 1 E, 2 N, 3 W.
_WALK = {1: ((0, 3),), 2: ((1, 0),), 3: ((1, 3),), 4: ((2, 1),), 6: ((2, 0),), 7: ((2, 3),),
         8: ((3, 2),), 9: ((0, 2),), 11: ((1, 2),), 12: ((3, 1),), 13: ((0, 1),), 14: ((3, 0),)}


def rings(z, at):
    """Closed rings around where z >= at, in cells from the first cell's
    centre, the inside on the left (so holes run clockwise)."""
    z = np.pad(np.maximum(z - at, -6.0), 1, constant_values=-6.0)
    inside = z >= 0
    case = (inside[:-1, :-1] * 1 + inside[:-1, 1:] * 2 + inside[1:, 1:] * 4 + inside[1:, :-1] * 8)
    go = {}
    for j, i in zip(*np.nonzero((case > 0) & (case < 15))):
        c = int(case[j, i])
        if c in (5, 10):   # two corners: joined through the middle, or not
            joined = z[j:j + 2, i:i + 2].mean() >= 0
            walk = (((0, 1), (2, 3)) if joined else ((0, 3), (2, 1))) if c == 5 else \
                   (((3, 0), (1, 2)) if joined else ((1, 0), (3, 2)))
        else:
            walk = _WALK[c]
        name = ((0, j, i), (1, j, i + 1), (0, j + 1, i), (1, j, i))   # an edge, as both cells see it
        for a, e in walk:
            go[name[a]] = name[e]

    def spot(edge):
        up, j, i = edge
        a, c = z[j, i], z[j + 1, i] if up else z[j, i + 1]
        t = a / (a - c) if a != c else 0.5
        return (i - 1.0, j - 1.0 + t) if up else (i - 1.0 + t, j - 1.0)

    out = []
    while go:
        first, e = next(iter(go.items()))
        ring = [first]
        del go[first]
        while e != first and e in go:
            ring.append(e)
            e = go.pop(e)
        pts = [spot(x) for x in ring]
        out.append(pts + [pts[0]])
    return out


def ring_area(r):
    a = np.asarray(r)
    return float(np.sum(a[:-1, 0] * a[1:, 1] - a[1:, 0] * a[:-1, 1]) / 2)


def simplify(ring, tol):
    """Douglas and Peucker's, on a closed ring."""
    p = np.asarray(ring, float)
    far = int(np.argmax(np.hypot(*(p - p[0]).T)))
    keep = {0, far, len(p) - 1}
    todo = [(0, far), (far, len(p) - 1)]
    while todo:
        a, b = todo.pop()
        if b - a < 2:
            continue
        d = p[b] - p[a]
        q = p[a + 1:b] - p[a]
        n = math.hypot(*d)
        off = np.abs(d[0] * q[:, 1] - d[1] * q[:, 0]) / n if n else np.hypot(*q.T)
        i = int(np.argmax(off))
        if off[i] > tol:
            keep.add(a + 1 + i)
            todo += [(a, a + 1 + i), (a + 1 + i, b)]
    return p[sorted(keep)]


def inside(rs, x, y):
    """Whether (x, y) is in the rings, by the even-odd rule."""
    odd = False
    for r in rs:
        for (x1, y1), (x2, y2) in zip(r[:-1], r[1:]):
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                odd = not odd
    return odd


# ----------------------------------------------------------------- an answer

def main_part(z, at):
    """The cells of the likeliest single piece of where z >= at."""
    from scipy import ndimage
    lab, n = ndimage.label(z >= at, structure=np.ones((3, 3)))
    w = np.exp(z - z.max())
    best = 1 + int(np.argmax(ndimage.sum(w, lab, range(1, n + 1))))
    return np.where(lab == best, w, 0.0)


def estimate(points, here=None):
    """Where the target probably is, in metres, or None when there's too
    little to say. here is (x, y), what the directions are from."""
    b = places(points)
    if len(b) < MIN_PLACES or (b[:, 3] < 0.5).sum() < 3:
        return None
    x0, y0, cell, z, rest, rest_area = posterior(b)
    lp = np.concatenate([z.ravel(), rest])
    area = np.concatenate([np.full(z.size, cell ** 2), rest_area])
    out = {"cell_m": cell, "places": len(b)}
    for name, share in (("outline", 0.9), ("core", 0.5)):
        at = min(level(lp, area, share), float(z.max()) - 1e-9)
        rs = [r for r in rings(z, at)]
        whole = sum(ring_area(r) for r in rs)
        # specks under 1% of it only clutter a map
        rs = [simplify(r, 0.3) for r in rs if abs(ring_area(r)) >= 0.01 * whole]
        out[name] = [[(x0 + (x + 0.5) * cell, y0 + (y + 0.5) * cell) for x, y in r] for r in rs]
        if share == 0.9:
            out["km2"] = whole * cell ** 2 / 1e6
            w = main_part(z, at)
    gx = x0 + (np.arange(z.shape[1]) + 0.5) * cell
    gy = y0 + (np.arange(z.shape[0]) + 0.5) * cell
    out["center"] = (float((w.sum(axis=0) * gx).sum() / w.sum()),
                     float((w.sum(axis=1) * gy).sum() / w.sum()))
    # A direction means something when most of the probability lies that way.
    hx, hy = here if here is not None else b[-1, :2]
    p = np.exp(z - z.max())
    dx, dy = gx[None, :] - hx, gy[:, None] - hy
    d = np.hypot(dx, dy) + 1e-6
    out["agree"] = float(np.hypot((p * dx / d).sum(), (p * dy / d).sum()) / p.sum())
    return out


# ---------------------------------------------------------------- the worker

def answer(doc):
    """{"lat0", "lon0", "points": [[lat, lon, db, clipped], ...], "here": [lat,
    lon] or null} -> {"area": {...} or null}, in degrees."""
    lat0, lon0 = doc["lat0"], doc["lon0"]
    p = np.asarray(doc["points"], float).reshape(-1, 4)
    x, y = plane(p[:, 0], p[:, 1], lat0, lon0)
    here = doc.get("here")
    if here:
        here = tuple(float(v) for v in plane(here[0], here[1], lat0, lon0))
    e = estimate(np.column_stack([x, y, p[:, 2:]]), here or None)
    if e is None:
        return {"area": None}

    def deg(xy, digits=6):
        lat, lon = unplane(xy[0], xy[1], lat0, lon0)
        return [round(lon, digits), round(lat, digits)]
    lon, lat = deg(e["center"])
    return {"area": {"km2": e["km2"], "center": [lat, lon], "agree": e["agree"],
                     "outline": [[deg(q) for q in r] for r in e["outline"]],
                     "core": [[deg(q) for q in r] for r in e["core"]]}}


def worker():
    try:
        os.nice(15)
    except OSError:
        pass
    for line in sys.stdin:
        try:
            out = answer(json.loads(line))
        except Exception as e:  # noqa: BLE001 - say so, and take the next
            out = {"error": "%s: %s" % (e.__class__.__name__, e)}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker()
    else:
        sys.exit(__doc__)
