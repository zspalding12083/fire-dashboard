"""Which municipality (Census county subdivision: town, city, township, ...) a point falls in.

Standard library only: an even-odd ray test over each polygon's rings (so holes work), with a bounding
box check first. A state has at most a few thousand subdivisions and a few thousand points to place,
which takes well under a second.
"""

import math


# Census LSAD names for county subdivisions that read better as "Town of X" than as "X town"
_KINDS = ("town", "city", "township", "borough", "village", "plantation", "charter township")


def label(name):
    """'Esopus town' -> 'Town of Esopus'; names without a known kind are kept as they are."""
    name = (name or "").strip()
    for kind in sorted(_KINDS, key=len, reverse=True):
        if name.lower().endswith(" " + kind):
            return f"{kind.title()} of {name[:-len(kind) - 1]}"
    return name


def _inside(x, y, rings):
    hit = False
    for ring in rings:
        j = len(ring) - 1
        for i in range(len(ring)):
            xi, yi = ring[i]
            xj, yj = ring[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                hit = not hit
            j = i
    return hit


class Locator:
    def __init__(self, features):
        """features: (geoid, rings) with rings as lists of [lon, lat]."""
        self.polys = []
        for geoid, rings in features:
            pts = [p for r in rings for p in r]
            if not pts:
                continue
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            self.polys.append((min(xs), min(ys), max(xs), max(ys), geoid, rings))

    def find(self, lon, lat):
        if lon is None or lat is None:
            return None
        for x0, y0, x1, y1, geoid, rings in self.polys:
            if x0 <= lon <= x1 and y0 <= lat <= y1 and _inside(lon, lat, rings):
                return geoid
        return None


# ---------- how much of each department's jurisdiction is land in each municipality ----------
# Scanline overlay: each jurisdiction is cut by evenly spaced rows, and along each row the stretches
# inside the jurisdiction, inside each municipality and inside water are measured exactly. Shares
# are land length in a municipality over the jurisdiction's land length, summed over the rows.

def _bbox(rings):
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    return min(xs), min(ys), max(xs), max(ys)


class _Index:
    """Polygons bucketed by 0.25-degree cells, to find the ones near a box quickly."""
    CELL = 0.25

    def __init__(self, features):
        self.items, self.cells = [], {}
        for key, rings in features:
            if not rings:
                continue
            b = _bbox(rings)
            n = len(self.items)
            self.items.append((key, rings, b))
            for cx in range(int(b[0] // self.CELL), int(b[2] // self.CELL) + 1):
                for cy in range(int(b[1] // self.CELL), int(b[3] // self.CELL) + 1):
                    self.cells.setdefault((cx, cy), []).append(n)

    def near(self, b):
        seen = set()
        for cx in range(int(b[0] // self.CELL), int(b[2] // self.CELL) + 1):
            for cy in range(int(b[1] // self.CELL), int(b[3] // self.CELL) + 1):
                seen.update(self.cells.get((cx, cy), ()))
        for n in seen:
            key, rings, ib = self.items[n]
            if ib[0] <= b[2] and ib[2] >= b[0] and ib[1] <= b[3] and ib[3] >= b[1]:
                yield key, rings


def _edges(rings, b):
    """Edges that can cross rows inside box b: (left, mid). `left` lie wholly west of the box and only
    set whether a row starts inside; `mid` overlap the box in x."""
    left, mid = [], []
    for ring in rings:
        for i in range(len(ring)):
            xa, ya = ring[i - 1]
            xb, yb = ring[i]
            if ya == yb or max(ya, yb) < b[1] or min(ya, yb) > b[3]:
                continue
            if max(xa, xb) < b[0]:
                left.append((xa, ya, xb, yb))
            elif min(xa, xb) <= b[2]:
                mid.append((xa, ya, xb, yb))
    return left, mid


def _row(edges, y, x0, x1):
    """Stretches [a, b] of the row at height y, within x0..x1, that are inside the polygon."""
    left, mid = edges
    inside = sum(1 for xa, ya, xb, yb in left if (ya > y) != (yb > y)) % 2 == 1
    xs = sorted(xa + (y - ya) * (xb - xa) / (yb - ya) for xa, ya, xb, yb in mid if (ya > y) != (yb > y))
    out, start = [], x0 if inside else None
    for x in xs:
        if x <= x0:
            inside = not inside
            start = x0 if inside else None
            continue
        if x >= x1:
            break
        if inside:
            out.append((start, x))
            start = None
        else:
            start = x
        inside = not inside
    if inside and start is not None:
        out.append((start, x1))
    return out


def _cut(a, b):
    """Stretches of a that are not in b (both sorted, non-overlapping)."""
    out = []
    for s, e in a:
        for bs, be in b:
            if be <= s or bs >= e:
                continue
            if bs > s:
                out.append((s, bs))
            s = max(s, be)
            if s >= e:
                break
        if s < e:
            out.append((s, e))
    return out


def _overlap(a, b):
    total, i, j = 0.0, 0, 0
    while i < len(a) and j < len(b):
        s, e = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if e > s:
            total += e - s
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return total


def land_areas(polygons, munis, water, rows=150):
    """{polygon key: (land km², {municipality geoid: land km² inside it})}, rivers and lakes left out.
    polygons, munis: (key, rings); water: rings. munis may be empty to measure land alone."""
    mi = _Index(munis)
    wi = _Index([(None, r) for r in water])
    out = {}
    for key, rings in polygons:
        b = _bbox(rings)
        if b[2] <= b[0] or b[3] <= b[1]:
            continue
        je = _edges(rings, b)
        me = [(g, _edges(r, b)) for g, r in mi.near(b)] if munis else []
        we = [_edges(r, b) for _, r in wi.near(b)]
        h = (b[3] - b[1]) / rows
        land, by = 0.0, {}
        for k in range(rows):
            y = b[1] + h * (k + 0.5)
            seg = _row(je, y, b[0], b[2])
            if not seg:
                continue
            for w in we:
                if seg:
                    seg = _cut(seg, _row(w, y, b[0], b[2]))
            if not seg:
                continue
            km2 = 111.32 * math.cos(math.radians(y)) * 110.574 * h   # km² per degree of longitude in this row
            land += sum(e - s for s, e in seg) * km2
            for g, e in me:
                v = _overlap(seg, _row(e, y, b[0], b[2]))
                if v:
                    by[g] = by.get(g, 0.0) + v * km2
        if land:
            out[key] = (land, by)
    return out


def land_shares(jurisdictions, munis, water, rows=150):
    """{jurisdiction key: {municipality geoid: share of the jurisdiction's land}}."""
    return {k: {g: v / land for g, v in by.items()} for k, (land, by) in land_areas(jurisdictions, munis, water, rows).items()}


def containing(polygons, points):
    """[(point key, polygon key)] for every point inside every polygon. polygons: (key, rings);
    points: (key, lon, lat)."""
    idx = _Index(polygons)
    out = []
    for pk, x, y in points:
        for key, rings in idx.near((x, y, x, y)):
            if _inside(x, y, rings):
                out.append((pk, key))
    return out


# ---------- shapes for the department map ----------

def bbox(rings):
    """(west, south, east, north) of rings, or None when there are no points."""
    pts = [p for r in rings for p in r]
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def area_m2(rings):
    """Rough area in square metres (outer rings minus holes, by the even-odd sign of each ring)."""
    tot = 0.0
    for r in rings:
        if len(r) < 3:
            continue
        k = math.cos(math.radians(r[0][1]))
        s = 0.0
        for (x0, y0), (x1, y1) in zip(r, r[1:] + r[:1]):
            s += (x0 * k) * y1 - (x1 * k) * y0
        tot += s / 2
    return abs(tot) * 111_320 ** 2


def _clip_edge(pts, inside, cross):
    out = []
    for i, cur in enumerate(pts):
        prev = pts[i - 1]
        if inside(cur):
            if not inside(prev):
                out.append(cross(prev, cur))
            out.append(cur)
        elif inside(prev):
            out.append(cross(prev, cur))
    return out


def clip(rings, box):
    """Rings cut to the box (west, south, east, north), edge by edge (Sutherland-Hodgman). Good enough
    for drawing: a ring that leaves and comes back can gain a stretch along the box edge, so callers
    cut to a box a little larger than what is shown."""
    x0, y0, x1, y1 = box

    def at_x(x):
        return lambda a, b: [x, a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0])]

    def at_y(y):
        return lambda a, b: [a[0] + (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]), y]

    out = []
    for r in rings:
        b = bbox([r])
        if not b or b[2] < x0 or b[0] > x1 or b[3] < y0 or b[1] > y1:
            continue
        if b[0] >= x0 and b[2] <= x1 and b[1] >= y0 and b[3] <= y1:
            out.append(r)
            continue
        pts = list(r[:-1] if len(r) > 1 and r[0] == r[-1] else r)
        for inside, cross in ((lambda p: p[0] >= x0, at_x(x0)), (lambda p: p[0] <= x1, at_x(x1)),
                              (lambda p: p[1] >= y0, at_y(y0)), (lambda p: p[1] <= y1, at_y(y1))):
            if not pts:
                break
            pts = _clip_edge(pts, inside, cross)
        if len(pts) >= 3:
            out.append(pts)
    return out


def simplify(rings, tol, lines=False):
    """Rings with points closer than `tol` degrees to the line through their neighbours dropped
    (Ramer-Douglas-Peucker, longitude scaled by the cosine of the latitude); rings that shrink below a
    triangle are left out. With lines=True they are open lines (roads), kept down to two points."""
    out = []
    for r in rings:
        if len(r) < (2 if lines else 4):
            continue
        k = math.cos(math.radians(r[0][1]))
        pts = [(p[0] * k, p[1]) for p in r]
        keep = [False] * len(pts)
        keep[0] = keep[-1] = True
        stack = [(0, len(pts) - 1)]
        while stack:
            a, b = stack.pop()
            (ax, ay), (bx, by) = pts[a], pts[b]
            dx, dy = bx - ax, by - ay
            norm = math.hypot(dx, dy)
            far, best = None, tol
            for i in range(a + 1, b):
                px, py = pts[i]
                d = abs(dx * (ay - py) - dy * (ax - px)) / norm if norm else math.hypot(px - ax, py - ay)
                if d > best:
                    far, best = i, d
            if far is not None:
                keep[far] = True
                stack += [(a, far), (far, b)]
        s = [r[i] for i in range(len(r)) if keep[i]]
        if lines or len(s) >= 4 or (len(s) == 3 and s[0] != s[-1]):
            out.append(s)
    return out
