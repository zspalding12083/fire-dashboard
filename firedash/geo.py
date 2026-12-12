"""Which municipality (Census county subdivision: town, city, township, ...) a point falls in.

Standard library only: an even-odd ray test over each polygon's rings (so holes work), with a bounding
box check first. A state has at most a few thousand subdivisions and a few thousand points to place,
which takes well under a second.
"""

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
