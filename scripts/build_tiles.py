#!/usr/bin/env python3
"""Build per-1-degree-cell TSV tiles of named terrain features from OpenStreetMap.

Two sources:
  * Geofabrik extracts (.osm.pbf) filtered with osmium  (--pbf / --geofabrik),
    the reliable way to build large areas;
  * the Overpass API, in 10x10 degree chunks (--bbox alone), for small fixes.
Writes <out>/v1/tiles/N27/E086.tsv style files plus <out>/index.json.

Python 3.9, standard library only (plus the `osmium` command line tool for the
PBF source).  See README.md for the data format.
"""

import argparse
import datetime
import gzip
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "skywiki-peaks-data/1.0 (bluestreaklabs@gmail.com)"
ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]

HEADER = ["osm_id", "kind", "lat", "lon", "ele_m", "name", "name_en",
          "alt_names", "wikidata", "wikipedia", "prominence_m", "range"]

# Kinds in the order used for index.json counts and as the tie-break inside a group.
KIND_ORDER = ["peak", "volcano", "fort", "hill", "pass", "saddle", "ridge", "glacier",
              "range", "cave", "spring", "waterfall", "lake", "viewpoint", "shelter",
              "village"]
KIND_RANK = {k: i for i, k in enumerate(KIND_ORDER)}

# Row order inside a cell: group first, then (see sort_key) height / kind.
#   0 summits (peak, volcano, fort, hill): mixed, by height descending
#   1 passes
#   2 landforms and features (saddle ... viewpoint): by kind, then height
#   3 places (shelter, village): by kind, then height
SUMMIT_KINDS = ("peak", "volcano", "fort", "hill")
KIND_GROUP = {"peak": 0, "volcano": 0, "fort": 0, "hill": 0, "pass": 1,
              "saddle": 2, "ridge": 2, "glacier": 2, "range": 2, "cave": 2,
              "spring": 2, "waterfall": 2, "lake": 2, "viewpoint": 2,
              "shelter": 3, "village": 3}

NATURAL_TO_KIND = {
    "peak": "peak",
    "volcano": "volcano",
    "hill": "hill",
    "saddle": "saddle",
    "ridge": "ridge",
    "mountain_range": "range",
    "glacier": "glacier",
    "cave_entrance": "cave",
    "spring": "spring",
    "waterfall": "waterfall",
}
FORT_HISTORIC = ("fort", "castle")
LAKE_WATER = ("lake", "reservoir", "pond")
SHELTER_TOURISM = ("alpine_hut", "wilderness_hut")
TYPE_CODE = {"node": 0, "way": 1, "relation": 2}

# A cell file larger than this (bytes, uncompressed) loses its hamlets.
CELL_MAX_BYTES = 1000000

CHUNK_DEG = 10
DEFAULT_BBOX = (-60, -180, 84, 180)
RANGE_MAX_KM = 10.0
RANGE_QUERY_MARGIN_DEG = 0.25
MIN_SPLIT_DEG = 0.25  # never split a box smaller than this

ELE_MIN, ELE_MAX = -500, 9000


def log(msg):
    print("%s %s" % (datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), msg),
          flush=True)


# ---------------------------------------------------------------------------
# Value parsing
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(
    r"^[~\u2248]?\s*(-?\d[\d.,]*)\s*(m|meters?|metres?|ft|feet|foot|')?\s*$",
    re.IGNORECASE)


def _to_number(s):
    """Parse a digit string that may contain , or . separators. None if ambiguous."""
    has_c, has_d = "," in s, "." in s
    if has_c and has_d:
        # "8,848.86" (comma thousands) is the only layout we accept.
        if s.rfind(",") < s.rfind(".") and re.fullmatch(r"-?\d{1,3}(,\d{3})+\.\d+", s):
            return float(s.replace(",", ""))
        return None
    if has_c:
        if re.fullmatch(r"-?\d{1,3}(,\d{3})+", s):
            return float(s.replace(",", ""))
        if s.count(",") == 1 and re.fullmatch(r"-?\d+,\d+", s):
            return float(s.replace(",", "."))  # decimal comma
        return None
    if has_d:
        if s.count(".") == 1 and not re.fullmatch(r"-?\d{1,3}\.\d{3}", s):
            return float(s)
        # "8.848" / "1.234.567": thousands dot or decimal, can't tell -> unknown.
        return None
    return float(s)


def parse_metres(value, lo, hi):
    """Parse an OSM ele/prominence value to integer metres, or '' if unusable."""
    if value is None:
        return ""
    m = _NUM_RE.match(value.strip())
    if not m:
        return ""
    num = _to_number(m.group(1))
    if num is None:
        return ""
    unit = (m.group(2) or "").lower()
    if unit in ("ft", "feet", "foot", "'"):
        num *= 0.3048
    metres = int(math.floor(num + 0.5))
    if metres < lo or metres > hi:
        return ""
    return str(metres)


def parse_ele(value):
    return parse_metres(value, ELE_MIN, ELE_MAX)


def parse_prominence(value):
    return parse_metres(value, 0, 9000)


def clean(value):
    """Make a value safe for a TSV cell: no tab/newline, trimmed."""
    if value is None:
        return ""
    out = re.sub(r"[\t\r\n\v\f\u2028\u2029\x00-\x08\x0e-\x1f]", " ", value)
    return out.strip()


_WD_RE = re.compile(r"^Q\d+$")
_WP_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*:\S.*$")


def parse_wikidata(value):
    v = clean(value)
    return v if _WD_RE.match(v) else ""


def parse_wikipedia(value):
    v = clean(value)
    return v if _WP_RE.match(v) else ""


def feature_kind(tags, typ="node"):
    """Kind id for an OSM element's tags, or None.  Names are checked by the caller."""
    natural = tags.get("natural")
    nat_kind = NATURAL_TO_KIND.get(natural)
    # Forts win over peak/hill (many Sahyadri summits are forts).
    if tags.get("historic") in FORT_HISTORIC and nat_kind in (None, "peak", "hill"):
        return "fort"
    if tags.get("mountain_pass") == "yes" and (nat_kind is None or natural == "saddle"):
        return "pass"
    if nat_kind:
        return nat_kind
    if tags.get("waterway") == "waterfall":
        return "waterfall"
    if (natural == "water" and tags.get("water") in LAKE_WATER) \
            or tags.get("landuse") == "reservoir":
        return "lake"
    if tags.get("amenity") == "shelter" or tags.get("tourism") in SHELTER_TOURISM:
        return "shelter"
    if tags.get("tourism") == "viewpoint":
        return "viewpoint"
    if typ == "node" and tags.get("place") in ("village", "hamlet"):
        return "village"
    return None


def build_row(typ, osm_id, tags, lat, lon):
    """Row dict for one element with a resolved point, or None if it is skipped."""
    name = clean(tags.get("name"))
    if not name:
        return None
    kind = feature_kind(tags, typ)
    if kind is None or typ not in TYPE_CODE:
        return None
    if lat is None or lon is None:
        return None
    lat, lon = round(float(lat), 5), round(float(lon), 5)

    name_en = clean(tags.get("name:en"))
    if name_en == name:
        name_en = ""
    alts, seen = [], {name, name_en, ""}
    for key in ("alt_name", "official_name", "int_name"):
        for part in clean(tags.get(key)).split(";"):
            part = part.strip()
            if part not in seen:
                seen.add(part)
                alts.append(part)

    return {
        "osm_id": int(osm_id) * 4 + TYPE_CODE[typ],
        "kind": kind,
        "lat": lat,
        "lon": lon,
        "ele_m": parse_ele(tags.get("ele")),
        "name": name,
        "name_en": name_en,
        "alt_names": ";".join(alts),
        "wikidata": parse_wikidata(tags.get("wikidata")),
        "wikipedia": parse_wikipedia(tags.get("wikipedia")),
        "prominence_m": parse_prominence(tags.get("prominence")),
        "range": "",
        "hamlet": tags.get("place") == "hamlet" and kind == "village",
    }


def make_row(el):
    """Overpass element -> row dict, or None if it should be skipped."""
    tags = el.get("tags") or {}
    typ = el.get("type")
    if typ == "node":
        lat, lon = el.get("lat"), el.get("lon")
    else:
        c = el.get("center") or {}
        lat, lon = c.get("lat"), c.get("lon")
    if typ not in TYPE_CODE:
        return None
    return build_row(typ, el["id"], tags, lat, lon)


def cell_name(lat, lon):
    """Cell path part for a point, e.g. (27.98, 86.92) -> 'N27/E086'."""
    la, lo = int(math.floor(lat)), int(math.floor(lon))
    ns = "N" if la >= 0 else "S"
    ew = "E" if lo >= 0 else "W"
    return "%s%02d/%s%03d" % (ns, abs(la), ew, abs(lo))


def row_line(r):
    return "\t".join([
        str(r["osm_id"]), r["kind"], "%.5f" % r["lat"], "%.5f" % r["lon"],
        r["ele_m"], r["name"], r["name_en"], r["alt_names"], r["wikidata"],
        r["wikipedia"], r["prominence_m"], r["range"],
    ])


def sort_key(r):
    ele = int(r["ele_m"]) if r["ele_m"] != "" else -10**9
    g = KIND_GROUP[r["kind"]]
    if g == 0:  # summits: one list by height, no height last
        return (0, -ele, KIND_RANK[r["kind"]], r["name"], r["osm_id"])
    return (g, KIND_RANK[r["kind"]], -ele, r["name"], r["osm_id"])


# ---------------------------------------------------------------------------
# Range (mountain_range) assignment
# ---------------------------------------------------------------------------

def _stitch(ways):
    """Join way point lists end to end. Returns (closed_rings, open_chains)."""
    remaining = [w for w in ways if len(w) >= 2]
    rings, chains = [], []
    while remaining:
        cur = remaining.pop()
        while cur[0] != cur[-1]:
            joined = False
            for i, s in enumerate(remaining):
                if s[0] == cur[-1]:
                    cur = cur + s[1:]
                elif s[-1] == cur[-1]:
                    cur = cur + s[::-1][1:]
                elif s[-1] == cur[0]:
                    cur = s + cur[1:]
                elif s[0] == cur[0]:
                    cur = s[::-1] + cur[1:]
                else:
                    continue
                remaining.pop(i)
                joined = True
                break
            if not joined:
                break
        if cur[0] == cur[-1] and len(cur) >= 4:
            rings.append(cur)
        else:
            chains.append(cur)
    return rings, chains


def _geom(g):
    return [(p["lat"], p["lon"]) for p in g if p is not None and "lat" in p]


def _ring_area(ring):
    a = 0.0
    for i in range(len(ring) - 1):
        a += ring[i][1] * ring[i + 1][0] - ring[i + 1][1] * ring[i][0]
    return abs(a) / 2.0


def _in_ring(lat, lon, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        yi, xi = ring[i]
        yj, xj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


class _Poly(object):
    __slots__ = ("name", "ring", "holes", "bbox", "area")

    def __init__(self, name, ring, holes):
        self.name, self.ring, self.holes = name, ring, holes
        lats = [p[0] for p in ring]
        lons = [p[1] for p in ring]
        self.bbox = (min(lats), min(lons), max(lats), max(lons))
        self.area = _ring_area(ring)

    def contains(self, lat, lon):
        b = self.bbox
        if lat < b[0] or lat > b[2] or lon < b[1] or lon > b[3]:
            return False
        if not _in_ring(lat, lon, self.ring):
            return False
        for h in self.holes:
            if _in_ring(lat, lon, h):
                return False
        return True


class RangeIndex(object):
    """Finds the mountain range a point lies in or next to.

    Closed polygons (smallest containing polygon wins) are tried first, then
    linestrings within RANGE_MAX_KM (nearest wins).  Uses plain grids, no shapely.
    """

    POLY_CELL = 1.0
    LINE_CELL = 0.1
    PIECE_DEG = 0.05

    def __init__(self, range_elements=()):
        self.polys = []
        self.poly_grid = {}
        self.line_grid = {}
        self.names = {}
        for el in range_elements:
            self._add(el)
        self.finalize()

    def finalize(self):
        """Build the polygon grid.  Call once after the last add_* call."""
        self.polys.sort(key=lambda p: p.area)
        self.poly_grid = {}
        for idx, p in enumerate(self.polys):
            b = p.bbox
            for i in range(int(math.floor(b[0] / self.POLY_CELL)),
                           int(math.floor(b[2] / self.POLY_CELL)) + 1):
                for j in range(int(math.floor(b[1] / self.POLY_CELL)),
                               int(math.floor(b[3] / self.POLY_CELL)) + 1):
                    self.poly_grid.setdefault((i, j), []).append(idx)

    def add_geojson(self, tags, geom):
        """Add a range from an osmium GeoJSON feature (coordinates are lon,lat)."""
        label = self._label(tags)
        if not label or not geom:
            return
        names = {clean(tags.get("name")), clean(tags.get("name:en"))}
        names.discard("")
        t, c = geom.get("type"), geom.get("coordinates")

        def ring(r):
            return [(p[1], p[0]) for p in r]

        def poly(rings):
            if rings and len(rings[0]) >= 4:
                self._add_poly(label, names, ring(rings[0]),
                               [ring(h) for h in rings[1:] if len(h) >= 4])

        if t == "Polygon":
            poly(c)
        elif t == "MultiPolygon":
            for rings in c:
                poly(rings)
        elif t == "LineString":
            if len(c) >= 2:
                self._add_line(label, names, ring(c))
        elif t == "MultiLineString":
            for line in c:
                if len(line) >= 2:
                    self._add_line(label, names, ring(line))

    @staticmethod
    def _label(tags):
        return clean(tags.get("name:en")) or clean(tags.get("name"))

    def _add(self, el):
        tags = el.get("tags") or {}
        label = self._label(tags)
        if not label:
            return
        names = {clean(tags.get("name")), clean(tags.get("name:en"))}
        names.discard("")
        typ = el.get("type")
        if typ == "way":
            pts = _geom(el.get("geometry") or [])
            if len(pts) < 2:
                return
            if pts[0] == pts[-1] and len(pts) >= 4:
                self._add_poly(label, names, pts, [])
            else:
                self._add_line(label, names, pts)
        elif typ == "relation":
            outers, inners = [], []
            for m in el.get("members") or []:
                if m.get("type") != "way" or not m.get("geometry"):
                    continue
                pts = _geom(m["geometry"])
                (inners if m.get("role") == "inner" else outers).append(pts)
            if tags.get("type") in ("multipolygon", "boundary") and len(outers) + len(inners) <= 3000:
                o_rings, o_open = _stitch(outers)
                i_rings, _ = _stitch(inners)
                for r in o_rings:
                    self._add_poly(label, names, r, i_rings)
                for c in o_open:
                    self._add_line(label, names, c)
            else:
                for w in outers:
                    self._add_line(label, names, w)

    def _add_poly(self, label, names, ring, holes):
        p = _Poly(label, ring, holes)
        self.names[id(p)] = names
        self.polys.append(p)

    def _add_line(self, label, names, pts):
        cs = self.LINE_CELL
        for k in range(len(pts) - 1):
            (a_lat, a_lon), (b_lat, b_lon) = pts[k], pts[k + 1]
            n = max(1, int(math.ceil(max(abs(b_lat - a_lat), abs(b_lon - a_lon))
                                     / self.PIECE_DEG)))
            for s in range(n):
                t0, t1 = s / float(n), (s + 1) / float(n)
                p0 = (a_lat + (b_lat - a_lat) * t0, a_lon + (b_lon - a_lon) * t0)
                p1 = (a_lat + (b_lat - a_lat) * t1, a_lon + (b_lon - a_lon) * t1)
                mlat = RANGE_MAX_KM / 111.0
                cosl = max(math.cos(math.radians(max(abs(p0[0]), abs(p1[0])))), 0.05)
                mlon = mlat / cosl
                seg = (label, names, p0[0], p0[1], p1[0], p1[1])
                for i in range(int(math.floor((min(p0[0], p1[0]) - mlat) / cs)),
                               int(math.floor((max(p0[0], p1[0]) + mlat) / cs)) + 1):
                    for j in range(int(math.floor((min(p0[1], p1[1]) - mlon) / cs)),
                                   int(math.floor((max(p0[1], p1[1]) + mlon) / cs)) + 1):
                        self.line_grid.setdefault((i, j), []).append(seg)

    def find(self, lat, lon, own_names):
        # 1. smallest containing polygon
        key = (int(math.floor(lat / self.POLY_CELL)), int(math.floor(lon / self.POLY_CELL)))
        for idx in self.poly_grid.get(key, ()):
            p = self.polys[idx]
            if self.names[id(p)] & own_names:
                continue
            if p.contains(lat, lon):
                return p.name
        # 2. nearest linestring within RANGE_MAX_KM
        segs = self.line_grid.get((int(math.floor(lat / self.LINE_CELL)),
                                   int(math.floor(lon / self.LINE_CELL))))
        if not segs:
            return ""
        kx = math.cos(math.radians(lat)) * 111.0
        ky = 111.0
        best, best_d = "", RANGE_MAX_KM
        for label, names, alat, alon, blat, blon in segs:
            if names & own_names:
                continue
            ax, ay = (alon - lon) * kx, (alat - lat) * ky
            bx, by = (blon - lon) * kx, (blat - lat) * ky
            dx, dy = bx - ax, by - ay
            L2 = dx * dx + dy * dy
            t = 0.0 if L2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / L2))
            d = math.hypot(ax + t * dx, ay + t * dy)
            if d <= best_d:
                best, best_d = label, d
        return best


# ---------------------------------------------------------------------------
# Overpass access
# ---------------------------------------------------------------------------

class TooBig(Exception):
    """Query too large for the server (timeout / memory): split the box."""


class Fatal(Exception):
    pass


def features_ql(box):
    b = "(%s,%s,%s,%s)" % box
    parts = [
        'nwr["natural"~"^(peak|volcano|hill|saddle|ridge|mountain_range|glacier|cave_entrance|spring|waterfall)$"]["name"]',
        'nwr["mountain_pass"="yes"]["name"]',
        'nwr["historic"~"^(fort|castle)$"]["name"]',
        'nwr["waterway"="waterfall"]["name"]',
        'nwr["natural"="water"]["water"~"^(lake|reservoir|pond)$"]["name"]',
        'nwr["landuse"="reservoir"]["name"]',
        'nwr["amenity"="shelter"]["name"]',
        'nwr["tourism"~"^(alpine_hut|wilderness_hut|viewpoint)$"]["name"]',
        'node["place"~"^(village|hamlet)$"]["name"]',
    ]
    return ('[out:json][timeout:300];\n(\n%s\n);\nout tags center;\n'
            % "\n".join("  %s%s;" % (p, b) for p in parts))


def ranges_ql(box):
    s, w, n, e = box
    m = RANGE_QUERY_MARGIN_DEG
    b = "(%.4f,%.4f,%.4f,%.4f)" % (s - m, w - m, n + m, e + m)
    return ('[out:json][timeout:300];\n(\n'
            '  way["natural"="mountain_range"]["name"]%s;\n'
            '  relation["natural"="mountain_range"]["name"]%s;\n'
            ');\nout geom;\n' % (b, b))


class Overpass(object):
    def __init__(self, endpoints, pause):
        self.endpoints = endpoints
        self.ep = 0
        self.pause = pause
        self.requests = 0
        self.request_seconds = 0.0
        self.last_end = 0.0

    def _post(self, ql):
        wait = self.pause - (time.time() - self.last_end)
        if wait > 0:
            time.sleep(wait)
        data = urllib.parse.urlencode({"data": ql}).encode("utf-8")
        req = urllib.request.Request(
            self.endpoints[self.ep], data=data,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip",
                     "Content-Type": "application/x-www-form-urlencoded"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=400) as resp:
                body = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
        finally:
            self.requests += 1
            self.last_end = time.time()
            self.request_seconds += self.last_end - t0
        return json.loads(body.decode("utf-8"))

    def query(self, ql):
        delay = 30
        soft_fails = 0
        for attempt in range(10):
            ep = self.endpoints[self.ep]
            try:
                data = self._post(ql)
            except urllib.error.HTTPError as e:
                if e.code == 400:
                    raise Fatal("bad query (400): %s" % e.read()[:500])
                if e.code == 504:
                    soft_fails += 1
                    if soft_fails >= 3:
                        raise TooBig("HTTP 504 x%d" % soft_fails)
                reason = "HTTP %d" % e.code
            except (socket.timeout, urllib.error.URLError, ConnectionError,
                    http.client.HTTPException, ValueError, OSError) as e:
                soft_fails += 1
                if soft_fails >= 3:
                    raise TooBig("network/timeout x%d: %r" % (soft_fails, e))
                reason = repr(e)
            else:
                remark = data.get("remark", "") or ""
                if "runtime error" in remark:
                    low = remark.lower()
                    if "timed out" in low or "out of memory" in low or "memory" in low:
                        raise TooBig(remark)
                    reason = remark
                else:
                    return data
            log("  overpass problem on %s (%s); retry in %ds" % (ep, reason, delay))
            time.sleep(delay)
            delay = min(delay * 2, 600)
            if attempt % 2 == 1 and len(self.endpoints) > 1:
                self.ep = (self.ep + 1) % len(self.endpoints)
                log("  switching endpoint to %s" % self.endpoints[self.ep])
        raise Fatal("giving up after repeated Overpass failures")

    def fetch(self, ql_func, box):
        """Elements for box, splitting into 4 sub-boxes on TooBig (recursive)."""
        try:
            return self.query(ql_func(box))["elements"]
        except TooBig as e:
            s, w, n, e2 = box
            if (n - s) <= MIN_SPLIT_DEG or (e2 - w) <= MIN_SPLIT_DEG:
                raise Fatal("box %s too big even at minimum size: %s" % (box, e))
            log("  box %s too big (%s); splitting in 4" % (box, e))
            ms, mw = (s + n) / 2.0, (w + e2) / 2.0
            merged = {}
            for sub in ((s, w, ms, mw), (s, mw, ms, e2), (ms, w, n, mw), (ms, mw, n, e2)):
                for el in self.fetch(ql_func, sub):
                    merged[(el["type"], el["id"])] = el
            return list(merged.values())


# ---------------------------------------------------------------------------
# Chunk handling
# ---------------------------------------------------------------------------

def make_chunks(s, w, n, e):
    boxes = []
    la = int(math.floor(s / float(CHUNK_DEG))) * CHUNK_DEG
    while la < n:
        lo = int(math.floor(w / float(CHUNK_DEG))) * CHUNK_DEG
        while lo < e:
            box = (max(la, s), max(lo, w), min(la + CHUNK_DEG, n), min(lo + CHUNK_DEG, e))
            boxes.append(box)
            lo += CHUNK_DEG
        la += CHUNK_DEG
    return boxes


def box_name(box):
    return "%d_%d_%d_%d" % box


def atomic_write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def fetch_chunk(op, box, raw_dir, resume):
    path = os.path.join(raw_dir, box_name(box) + ".json")
    if resume and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            return raw, True
        except (ValueError, OSError):
            log("  corrupt checkpoint %s, refetching" % path)
    feats = op.fetch(features_ql, box)
    ranges = op.fetch(ranges_ql, box)
    raw = {"box": list(box),
           "fetched": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
           "features": feats, "ranges": ranges}
    atomic_write_json(path, raw)
    return raw, False


def cell_text(rows):
    """TSV text of a cell.  Over CELL_MAX_BYTES the hamlets are dropped (villages stay).

    Returns (text, dropped_hamlets, size_before).
    """
    rows = sorted(rows, key=sort_key)
    header = "\t".join(HEADER) + "\n"
    lines = [row_line(r) + "\n" for r in rows]
    size = len(header.encode("utf-8")) + sum(len(l.encode("utf-8")) for l in lines)
    before, dropped = size, 0
    if size > CELL_MAX_BYTES:
        keep = [l for r, l in zip(rows, lines) if not r.get("hamlet")]
        dropped = len(lines) - len(keep)
        lines = keep
    return header + "".join(lines), dropped, before


def write_cell(path, rows):
    text, dropped, before = cell_text(rows)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)
    if dropped:
        log("  cell %s was %d bytes: dropped %d hamlets" % (path.split("tiles/")[-1], before, dropped))
    return dropped


def process_chunk(box, raw, out_dir):
    """Raw Overpass data -> TSV cell files for the cells inside box. Returns (cells, rows)."""
    s, w, n, e = box
    rows = {}
    for el in raw["features"]:
        r = make_row(el)
        if r is None:
            continue
        # Chunks own the points inside [S,N) x [W,E): no duplicates across chunks.
        if not (s <= r["lat"] < n and w <= r["lon"] < e):
            continue
        rows[r["osm_id"]] = r

    index = RangeIndex(raw["ranges"])
    for r in rows.values():
        if r["kind"] == "range":
            continue
        own = {r["name"]}
        if r["name_en"]:
            own.add(r["name_en"])
        r["range"] = index.find(r["lat"], r["lon"], own)

    cells = {}
    for r in rows.values():
        cells.setdefault(cell_name(r["lat"], r["lon"]), []).append(r)

    tiles = os.path.join(out_dir, "v1", "tiles")
    for cell, rs in cells.items():
        write_cell(os.path.join(tiles, cell + ".tsv"), rs)

    # Remove stale files of this chunk's cells that no longer have features.
    for la in range(int(math.floor(s)), int(math.ceil(n))):
        for lo in range(int(math.floor(w)), int(math.ceil(e))):
            name = cell_name(la + 0.5, lo + 0.5)
            if name not in cells:
                stale = os.path.join(tiles, name + ".tsv")
                if os.path.exists(stale):
                    os.remove(stale)
    return len(cells), len(rows)


def next_version(out_dir, now, forced=None):
    """YYYYMMDD*100 + build number of the day; always above the index.json already in out_dir."""
    if forced:
        return int(forced)
    base = int(now.strftime("%Y%m%d")) * 100
    prev = 0
    try:
        with open(os.path.join(out_dir, "index.json"), encoding="utf-8") as f:
            prev = int(json.load(f).get("version", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return max(base + 1, prev + 1)


def write_index(out_dir, version=None):
    tiles = os.path.join(out_dir, "v1", "tiles")
    counts, cells, features, total, biggest = {}, 0, 0, 0, (0, "")
    if os.path.isdir(tiles):
        for d in sorted(os.listdir(tiles)):
            dp = os.path.join(tiles, d)
            if not os.path.isdir(dp):
                continue
            for fn in sorted(os.listdir(dp)):
                if not fn.endswith(".tsv"):
                    continue
                p = os.path.join(dp, fn)
                size = os.path.getsize(p)
                cells += 1
                total += size
                if size > biggest[0]:
                    biggest = (size, "%s/%s" % (d, fn))
                with open(p, encoding="utf-8") as f:
                    next(f, None)
                    for line in f:
                        parts = line.split("\t", 2)
                        if len(parts) > 1:
                            counts[parts[1]] = counts.get(parts[1], 0) + 1
                            features += 1
    now = datetime.datetime.utcnow()
    index = {
        "schema": 1,
        "version": next_version(out_dir, now, version),
        "built": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cells": cells,
        "features": features,
        "bytes": total,
        "counts": {k: counts[k] for k in KIND_ORDER if k in counts},
    }
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, indent=2)
        f.write("\n")
    return index, biggest


# ---------------------------------------------------------------------------
# Geometry helpers (centre points for ways and relations)
# ---------------------------------------------------------------------------

def _line_midpoint(coords):
    """Point halfway along a GeoJSON line (list of [lon, lat]); (lat, lon)."""
    if len(coords) == 1:
        return coords[0][1], coords[0][0]
    kx = math.cos(math.radians(coords[0][1]))
    segs, total = [], 0.0
    for a, b in zip(coords, coords[1:]):
        d = math.hypot((b[0] - a[0]) * kx, b[1] - a[1])
        segs.append(d)
        total += d
    half = total / 2.0
    for (a, b), d in zip(zip(coords, coords[1:]), segs):
        if d >= half and d > 0:
            t = half / d
            return a[1] + (b[1] - a[1]) * t, a[0] + (b[0] - a[0]) * t
        half -= d
    return coords[-1][1], coords[-1][0]


def _inside_rings(lat, lon, rings):
    """Even-odd test against all rings of a polygon (outer ring first, then holes)."""
    inside = False
    for r in rings:
        j = len(r) - 1
        for i in range(len(r)):
            xi, yi = r[i]
            xj, yj = r[j]
            if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
    return inside


def _polygon_point(rings):
    """A point inside a polygon: the bbox centre if it is inside, else the middle of
    the widest inside interval on the horizontal line through the bbox centre."""
    outer = rings[0]
    lons = [p[0] for p in outer]
    lats = [p[1] for p in outer]
    clat = (min(lats) + max(lats)) / 2.0
    clon = (min(lons) + max(lons)) / 2.0
    if _inside_rings(clat, clon, rings):
        return clat, clon
    xs = []
    for r in rings:
        j = len(r) - 1
        for i in range(len(r)):
            xi, yi = r[i]
            xj, yj = r[j]
            if (yi > clat) != (yj > clat):
                xs.append((xj - xi) * (clat - yi) / (yj - yi) + xi)
            j = i
    xs.sort()
    best, best_w = None, -1.0
    for k in range(0, len(xs) - 1, 2):
        w = xs[k + 1] - xs[k]
        if w > best_w:
            best, best_w = (xs[k] + xs[k + 1]) / 2.0, w
    if best is None:
        return clat, clon
    return clat, best


def _bbox_area(ring):
    lons = [p[0] for p in ring]
    lats = [p[1] for p in ring]
    return (max(lons) - min(lons)) * (max(lats) - min(lats))


def representative_point(geom):
    """(lat, lon) for an osmium GeoJSON geometry, or None.

    Point: itself.  Line: its midpoint along the line (so it lies on the line).
    Polygon: the bbox centre if inside, else a point inside (see _polygon_point).
    Multi-geometries use their largest / longest part.
    """
    if not geom:
        return None
    t, c = geom.get("type"), geom.get("coordinates")
    try:
        if t == "Point":
            return c[1], c[0]
        if t == "LineString":
            return _line_midpoint(c)
        if t == "MultiLineString":
            return _line_midpoint(max(c, key=len))
        if t == "Polygon":
            return _polygon_point(c)
        if t == "MultiPolygon":
            return _polygon_point(max(c, key=lambda rings: _bbox_area(rings[0])))
        if t == "GeometryCollection":
            for g in geom.get("geometries") or []:
                r = representative_point(g)
                if r:
                    return r
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    return None


# ---------------------------------------------------------------------------
# PBF source: Geofabrik download -> osmium filter -> GeoJSON stream -> spool
# ---------------------------------------------------------------------------

GEOFABRIK_BASE = "https://download.geofabrik.de/"
# Continents in processing order (asia and europe first).  Russia has its own
# top-level extract on Geofabrik and is in neither asia nor europe.
WORLD_REGIONS = ["asia", "europe", "russia", "north-america", "south-america",
                 "africa", "australia-oceania", "central-america", "antarctica"]

# osmium tags-filter expressions: every tag combination that can yield a kind.
FILTER_EXPRESSIONS = [
    "nwr/natural=peak,volcano,hill,saddle,ridge,mountain_range,glacier,"
    "cave_entrance,spring,waterfall",
    "nwr/mountain_pass=yes",
    "nwr/historic=fort,castle",
    "nwr/waterway=waterfall",
    "nwr/water=lake,reservoir,pond",
    "nwr/landuse=reservoir",
    "nwr/amenity=shelter",
    "nwr/tourism=alpine_hut,wilderness_hut,viewpoint",
    "n/place=village,hamlet",
]
SPOOL_BLOCK_DEG = 10
SPOOL_COLUMNS = len(HEADER) + 1  # 12 tile columns + hamlet flag (0/1)


def geofabrik_url(region):
    region = region.strip("/")
    return "%s%s/%s-latest.osm.pbf" % (GEOFABRIK_BASE, region, region.split("/")[-1])


def extract_name(region):
    return region.strip("/").replace("/", "_")


def run_cmd(cmd, ok_codes=(0,), **kw):
    log("  $ %s" % " ".join(cmd))
    t0 = time.time()
    r = subprocess.run(cmd, **kw)
    if r.returncode not in ok_codes:
        raise subprocess.CalledProcessError(r.returncode, cmd)
    log("    done in %.0fs" % (time.time() - t0))


def osmium_bin():
    exe = shutil.which("osmium")
    if not exe:
        raise Fatal("osmium not found; install osmium-tool (brew install osmium-tool / apt install osmium-tool)")
    return exe


def _open(req, timeout=60):
    return urllib.request.urlopen(req, timeout=timeout)


def download_pbf(region, dest, min_free_gb=0.0):
    """Download a Geofabrik extract to dest.  Resumable (Range), md5 verified."""
    part, meta = dest + ".part", dest + ".url"
    final = None
    if os.path.exists(part) and os.path.exists(meta):
        final = open(meta).read().strip()
    if not final:
        # 'latest' redirects to a dated file; pin it so a resume continues the same snapshot.
        for attempt in range(5):
            try:
                with _open(urllib.request.Request(geofabrik_url(region), method="HEAD",
                                                  headers={"User-Agent": USER_AGENT})) as r:
                    final = r.geturl()
                    total = int(r.headers.get("Content-Length") or 0)
                break
            except (urllib.error.URLError, OSError) as e:
                log("  resolve failed: %r" % e)
                time.sleep(10 * (attempt + 1))
        if not final:
            raise Fatal("cannot resolve %s" % geofabrik_url(region))
        if os.path.exists(part):
            os.remove(part)
        with open(meta, "w") as f:
            f.write(final)
        free = shutil.disk_usage(os.path.dirname(dest)).free / 1e9
        if total and free < total / 1e9 + min_free_gb:
            raise Fatal("not enough disk: %.1f GB free, need %.1f GB + %.0f GB" %
                        (free, total / 1e9, min_free_gb))
    log("downloading %s -> %s" % (final, dest))
    t0, last_log, attempt = time.time(), 0.0, 0
    while True:
        have = os.path.getsize(part) if os.path.exists(part) else 0
        headers = {"User-Agent": USER_AGENT}
        if have:
            headers["Range"] = "bytes=%d-" % have
        try:
            with _open(urllib.request.Request(final, headers=headers)) as r:
                if r.status == 200 and have:
                    have = 0  # server ignored Range: start over
                mode = "ab" if have else "wb"
                size = int(r.headers.get("Content-Length") or 0) + have
                with open(part, mode) as f:
                    while True:
                        buf = r.read(1 << 20)
                        if not buf:
                            break
                        f.write(buf)
                        have += len(buf)
                        if time.time() - last_log > 120:
                            last_log = time.time()
                            log("  %s: %.2f/%.2f GB (%.1f MB/s avg)" % (
                                region, have / 1e9, size / 1e9,
                                have / 1e6 / max(1.0, time.time() - t0)))
            if size and have < size:
                raise OSError("short read %d < %d" % (have, size))
            break
        except urllib.error.HTTPError as e:
            if e.code == 416:  # already complete
                break
            attempt += 1
            reason = "HTTP %d" % e.code
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            attempt += 1
            reason = repr(e)
        if attempt > 40:
            raise Fatal("download of %s keeps failing: %s" % (region, reason))
        wait = min(120, 10 * attempt)
        log("  download problem (%s); retry %d in %ds" % (reason, attempt, wait))
        time.sleep(wait)
    # md5 check against Geofabrik's .md5 file (skipped when it cannot be fetched)
    try:
        with _open(urllib.request.Request(final + ".md5", headers={"User-Agent": USER_AGENT})) as r:
            want = r.read().decode().split()[0].lower()
    except (urllib.error.URLError, OSError, IndexError):
        want = None
    if want:
        h = hashlib.md5()
        with open(part, "rb") as f:
            for buf in iter(lambda: f.read(1 << 22), b""):
                h.update(buf)
        if h.hexdigest() != want:
            os.remove(part)
            raise Fatal("md5 mismatch for %s (got %s, want %s); deleted, re-run" %
                        (region, h.hexdigest(), want))
        log("  md5 ok")
    os.replace(part, dest)
    os.remove(meta)
    log("downloaded %s: %.2f GB in %.0fs" % (region, os.path.getsize(dest) / 1e9, time.time() - t0))


def filter_pbf(src, dst, workdir):
    """src.pbf -> dst: only named objects of the wanted kinds, plus the nodes/ways
    needed for their geometry (all other tags removed from those helper objects).

    1. tags-filter -R: objects matching a kind expression (one pass, no references)
    2. tags-filter -R: of those, the ones that have a name
    3. getid -r -t: those objects with their members/nodes, taken from src
    """
    osm = osmium_bin()
    f1 = os.path.join(workdir, "f1.osm.pbf")
    f2 = os.path.join(workdir, "f2.osm.pbf")
    tmp = dst + ".tmp"
    fmt = ["-f", "pbf,add_metadata=false", "--overwrite", "--no-progress"]
    run_cmd([osm, "tags-filter", "-R"] + fmt + ["-o", f1, src] + FILTER_EXPRESSIONS)
    run_cmd([osm, "tags-filter", "-R"] + fmt + ["-o", f2, f1, "nwr/name"])
    # getid exits 1 when some referenced members are not in the extract (normal at a regional border)
    run_cmd([osm, "getid", "-r", "-t"] + fmt + ["-I", f2, "-o", tmp, src], ok_codes=(0, 1))
    for f in (f1, f2):
        if os.path.exists(f):
            os.remove(f)
    os.replace(tmp, dst)


def iter_features(pbf, errlog):
    """Stream GeoJSON features (dicts) from `osmium export` without holding them."""
    cmd = [osmium_bin(), "export", "--no-progress", "-f", "geojsonseq",
           "--add-unique-id=type_id", pbf]
    with open(errlog, "w") as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err)
        try:
            for line in proc.stdout:
                line = line.strip(b"\x1e\r\n \t")
                if not line:
                    continue
                try:
                    yield json.loads(line.decode("utf-8"))
                except ValueError:
                    continue
        finally:
            proc.stdout.close()
            rc = proc.wait()
    if rc != 0:
        raise Fatal("osmium export failed (rc=%d), see %s" % (rc, errlog))


_TYPE_OF_PREFIX = {"n": "node", "w": "way", "r": "relation"}


class BlockWriter(object):
    """Appends lines to one file per 10-degree block, keeping few files open."""

    def __init__(self, directory, max_open=100):
        self.dir, self.max_open, self.files = directory, max_open, {}
        os.makedirs(directory, exist_ok=True)

    def write(self, lat, lon, line):
        key = "%d_%d" % (int(math.floor(lat / SPOOL_BLOCK_DEG)), int(math.floor(lon / SPOOL_BLOCK_DEG)))
        f = self.files.get(key)
        if f is None:
            if len(self.files) >= self.max_open:
                self.close()
            f = open(os.path.join(self.dir, key + ".tsv"), "a", encoding="utf-8", newline="\n")
            self.files[key] = f
        f.write(line)

    def close(self):
        for f in self.files.values():
            f.close()
        self.files = {}


def spool_extract(filtered, ext_dir):
    """Filtered PBF -> spool/<block>.tsv (13 columns, range assigned).  Returns stats."""
    pending = os.path.join(ext_dir, "pending.tsv")
    ranges = RangeIndex()
    counts, skipped = {}, 0
    with open(pending, "w", encoding="utf-8", newline="\n") as pf:
        for feat in iter_features(filtered, os.path.join(ext_dir, "export.err")):
            tags = feat.get("properties") or {}
            fid = str(feat.get("id") or "")
            typ = _TYPE_OF_PREFIX.get(fid[:1])
            if typ is None or not tags.get("name"):
                continue
            kind = feature_kind(tags, typ)
            if kind is None:
                continue
            pt = representative_point(feat.get("geometry"))
            if pt is None:
                skipped += 1
                continue
            row = build_row(typ, fid[1:], tags, pt[0], pt[1])
            if row is None:
                continue
            if kind == "range":
                ranges.add_geojson(tags, feat.get("geometry"))
            pf.write(row_line(row) + "\t" + ("1" if row["hamlet"] else "0") + "\n")
    ranges.finalize()
    log("  %d range polygons, %d range line pieces" % (len(ranges.polys), sum(len(v) for v in ranges.line_grid.values())))

    spool = os.path.join(ext_dir, "spool.tmp")
    if os.path.isdir(spool):
        shutil.rmtree(spool)
    bw = BlockWriter(spool)
    with open(pending, encoding="utf-8") as pf:
        for line in pf:
            f = line.rstrip("\n").split("\t")
            if f[1] != "range":
                f[11] = ranges.find(float(f[2]), float(f[3]),
                                    {x for x in (f[5], f[6]) if x})
            counts[f[1]] = counts.get(f[1], 0) + 1
            bw.write(float(f[2]), float(f[3]), "\t".join(f) + "\n")
    bw.close()
    os.remove(pending)
    final = os.path.join(ext_dir, "spool")
    if os.path.isdir(final):
        shutil.rmtree(final)
    os.replace(spool, final)
    return {"counts": counts, "rows": sum(counts.values()), "no_geometry": skipped}


def process_extract(name, region, local_pbf, pbf_dir, keep_pbf, min_free_gb):
    """Download (unless local), filter and spool one extract.  Skips finished ones."""
    ext_dir = os.path.join(pbf_dir, name)
    done = os.path.join(ext_dir, "DONE.json")
    if os.path.exists(done):
        log("[%s] already done, skipping" % name)
        return True
    os.makedirs(ext_dir, exist_ok=True)
    t0 = time.time()
    filtered = os.path.join(ext_dir, "filtered.osm.pbf")
    if not os.path.exists(filtered):
        if local_pbf:
            src, downloaded = local_pbf, False
        else:
            src, downloaded = os.path.join(ext_dir, "source.osm.pbf"), True
            if not os.path.exists(src):
                download_pbf(region, src, min_free_gb)
        log("[%s] filtering %s (%.2f GB)" % (name, src, os.path.getsize(src) / 1e9))
        filter_pbf(src, filtered, ext_dir)
        if downloaded and not keep_pbf:
            os.remove(src)
            log("[%s] deleted %s" % (name, src))
    log("[%s] filtered file %.0f MB; exporting" % (name, os.path.getsize(filtered) / 1e6))
    stats = spool_extract(filtered, ext_dir)
    stats.update({"name": name, "seconds": round(time.time() - t0),
                  "finished": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")})
    with open(done, "w") as f:
        json.dump(stats, f)
    log("[%s] done: %s" % (name, json.dumps(stats)))
    return True


def list_spools(pbf_dir):
    """Names of finished extracts, continents first (WORLD_REGIONS order), then the rest."""
    names = []
    if os.path.isdir(pbf_dir):
        for d in sorted(os.listdir(pbf_dir)):
            if os.path.exists(os.path.join(pbf_dir, d, "DONE.json")):
                names.append(d)
    world = [extract_name(r) for r in WORLD_REGIONS]
    names.sort(key=lambda n: (world.index(n) if n in world else len(world), n))
    return names


def cells_of_bboxes(bboxes):
    cells = set()
    for s, w, n, e in bboxes:
        for la in range(s, n):
            for lo in range(w, e):
                cells.add((la, lo))
    return cells


def merge_spools(pbf_dir, out_dir, bboxes=None, keep_existing=False):
    """Write tiles from all finished extracts' spools.  With bboxes only those cells
    are rewritten (cells in a bbox without features are removed).  Rows seen in more
    than one extract are kept once (the first one; one with a range beats one without).
    keep_existing: rows of the tile files already in out_dir (for the cells being
    rewritten) whose osm_id is not in the new data are kept.  Use it when the extracts
    do not cover whole cells (regional extracts at a border), so that data published
    earlier is not lost; the new data wins for every osm_id it has.
    Returns the set of cell names written.
    """
    names = list_spools(pbf_dir)
    if not names:
        raise Fatal("no finished extracts under %s" % pbf_dir)
    log("merging extracts %s -> %s%s" % (names, out_dir, " bboxes %s" % bboxes if bboxes else ""))
    wanted = cells_of_bboxes(bboxes) if bboxes else None
    blocks = set()
    for n in names:
        sd = os.path.join(pbf_dir, n, "spool")
        if os.path.isdir(sd):
            for fn in os.listdir(sd):
                if fn.endswith(".tsv"):
                    blocks.add(fn[:-4])
    tiles = os.path.join(out_dir, "v1", "tiles")
    written = set()
    dup = 0
    for key in sorted(blocks):
        bla, blo = [int(x) for x in key.split("_")]
        if wanted is not None and not any(
                (la, lo) in wanted
                for la in range(bla * SPOOL_BLOCK_DEG, (bla + 1) * SPOOL_BLOCK_DEG)
                for lo in range(blo * SPOOL_BLOCK_DEG, (blo + 1) * SPOOL_BLOCK_DEG)):
            continue
        rows = {}
        for n in names:
            path = os.path.join(pbf_dir, n, "spool", key + ".tsv")
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as f:
                for line in f:
                    p = line.rstrip("\n").split("\t")
                    if len(p) != SPOOL_COLUMNS:
                        continue
                    lat, lon = float(p[2]), float(p[3])
                    if wanted is not None and (int(math.floor(lat)), int(math.floor(lon))) not in wanted:
                        continue
                    oid = int(p[0])
                    old = rows.get(oid)
                    if old is not None:
                        dup += 1
                        if old[11] or not p[11]:
                            continue
                    rows[oid] = p
        if keep_existing and wanted is not None:
            kept = 0
            for la in range(bla * SPOOL_BLOCK_DEG, (bla + 1) * SPOOL_BLOCK_DEG):
                for lo in range(blo * SPOOL_BLOCK_DEG, (blo + 1) * SPOOL_BLOCK_DEG):
                    if (la, lo) not in wanted:
                        continue
                    path = os.path.join(tiles, cell_name(la + 0.5, lo + 0.5) + ".tsv")
                    if not os.path.exists(path):
                        continue
                    with open(path, encoding="utf-8") as f:
                        next(f, None)
                        for line in f:
                            p = line.rstrip("\n").split("\t")
                            if len(p) == len(HEADER) and int(p[0]) not in rows:
                                rows[int(p[0])] = p + ["0"]
                                kept += 1
            if kept:
                log("  block %s: kept %d existing rows not in the new data" % (key, kept))
        cells = {}
        for p in rows.values():
            r = {"osm_id": int(p[0]), "kind": p[1], "lat": float(p[2]), "lon": float(p[3]),
                 "ele_m": p[4], "name": p[5], "name_en": p[6], "alt_names": p[7],
                 "wikidata": p[8], "wikipedia": p[9], "prominence_m": p[10],
                 "range": p[11], "hamlet": p[12] == "1"}
            cells.setdefault(cell_name(r["lat"], r["lon"]), []).append(r)
        for cell, rs in cells.items():
            write_cell(os.path.join(tiles, cell + ".tsv"), rs)
            written.add(cell)
        log("  block %s: %d rows, %d cells" % (key, len(rows), len(cells)))
    log("merge: %d cells written, %d duplicate rows across extracts" % (len(written), dup))

    if wanted is not None:  # remove stale cells inside the requested boxes
        for la, lo in wanted:
            name = cell_name(la + 0.5, lo + 0.5)
            path = os.path.join(tiles, name + ".tsv")
            if name not in written and os.path.exists(path):
                os.remove(path)
    return written


def summarize(out_dir, bboxes):
    """Per bbox: counts per kind, cell count, largest cell.  For reports."""
    res = []
    for box in bboxes:
        cells = cells_of_bboxes([box])
        counts, n, big = {}, 0, (0, "")
        for la, lo in sorted(cells):
            name = cell_name(la + 0.5, lo + 0.5)
            path = os.path.join(out_dir, "v1", "tiles", name + ".tsv")
            if not os.path.exists(path):
                continue
            n += 1
            size = os.path.getsize(path)
            if size > big[0]:
                big = (size, name)
            with open(path, encoding="utf-8") as f:
                next(f, None)
                for line in f:
                    k = line.split("\t", 2)[1]
                    counts[k] = counts.get(k, 0) + 1
        res.append((box, counts, n, big))
        log("bbox %s: %d cells, largest %s = %d bytes, counts %s"
            % (box, n, big[1], big[0], json.dumps({k: counts[k] for k in KIND_ORDER if k in counts})))
    return res


def parse_bbox(text):
    try:
        s, w, n, e = [float(x) for x in text.split(",")]
    except ValueError:
        raise SystemExit("--bbox must be S,W,N,E")
    s, w, n, e = int(math.floor(s)), int(math.floor(w)), int(math.ceil(n)), int(math.ceil(e))
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        raise SystemExit("--bbox out of range")
    return s, w, n, e


def run_pbf_mode(args, bboxes):
    """--pbf / --geofabrik / --merge-pbf.  Returns the exit code."""
    start = time.time()
    jobs = []  # (name, region or None, local file or None)
    for f in args.pbf or []:
        name = re.sub(r"\.osm\.pbf$|\.pbf$", "", os.path.basename(f))
        jobs.append((name, None, os.path.abspath(f)))
    regions = list(args.geofabrik or [])
    if args.geofabrik_world:
        regions += [r for r in WORLD_REGIONS if r not in regions]
    for r in regions:
        jobs.append((extract_name(r), r.strip("/"), None))

    failed = []
    for i, (name, region, local) in enumerate(jobs, 1):
        log("[%d/%d] extract %s" % (i, len(jobs), name))
        try:
            process_extract(name, region, local, args.pbf_dir, args.keep_pbf, args.min_free_gb)
        except (Fatal, subprocess.CalledProcessError, OSError) as e:
            log("[%s] FAILED: %r" % (name, e))
            failed.append(name)
    if jobs and args.no_merge:
        log("extracts processed, merge skipped (--no-merge); failed: %s" % (failed or "none"))
        return 2 if failed else 0
    try:
        merge_spools(args.pbf_dir, args.out, bboxes, args.keep_existing)
    except Fatal as e:
        log("merge FAILED: %s" % e)
        return 2
    idx, big = write_index(args.out, args.version)
    log("index: %s; largest cell %s = %d bytes" % (json.dumps(idx), big[1], big[0]))
    if bboxes:
        summarize(args.out, bboxes)
    log("elapsed %.0fs, failed extracts: %s" % (time.time() - start, failed or "none"))
    return 2 if failed else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bbox", action="append",
                    help="S,W,N,E (rounded outwards to whole degrees), repeatable; "
                         "Overpass default: world -60..84; PBF mode: limits the cells written")
    ap.add_argument("--out", default="site", help="output site directory (default: site)")
    ap.add_argument("--index-only", action="store_true", help="only regenerate index.json")
    ap.add_argument("--version", type=int,
                    help="force index.json version (default: YYYYMMDD*100 + build of the day, above the current one)")
    g = ap.add_argument_group("Overpass source (small areas)")
    g.add_argument("--raw", default="build/raw", help="raw checkpoint directory")
    g.add_argument("--resume", action="store_true", help="reuse existing raw checkpoints")
    g.add_argument("--pause", type=float, default=2.0, help="min seconds between requests")
    g.add_argument("--max-seconds", type=float, default=0,
                   help="stop starting new chunks after this many seconds (exit 3)")
    g.add_argument("--endpoint", action="append", help="Overpass endpoint (repeatable)")
    g = ap.add_argument_group("PBF source (Geofabrik extracts + osmium)")
    g.add_argument("--pbf", action="append", metavar="FILE", help="local .osm.pbf file (repeatable)")
    g.add_argument("--geofabrik", action="append", metavar="REGION",
                   help="download a Geofabrik extract, e.g. asia, europe/alps, asia/india (repeatable, one at a time)")
    g.add_argument("--geofabrik-world", action="store_true",
                   help="all continents: " + ", ".join(WORLD_REGIONS))
    g.add_argument("--merge-pbf", action="store_true",
                   help="only merge the finished extracts under --pbf-dir into --out")
    g.add_argument("--keep-existing", action="store_true",
                   help="with --bbox: keep rows of the tiles already in --out that the extracts do not have "
                        "(for regional extracts that do not cover whole cells)")
    g.add_argument("--no-merge", action="store_true", help="do not merge into --out after processing")
    g.add_argument("--pbf-dir", default="build/pbf", help="work directory for extracts (default: build/pbf)")
    g.add_argument("--keep-pbf", action="store_true", help="keep downloaded .osm.pbf files")
    g.add_argument("--min-free-gb", type=float, default=15.0,
                   help="extra free disk required on top of the download size (default 15)")
    args = ap.parse_args(argv)

    if args.index_only:
        idx, big = write_index(args.out, args.version)
        log("index: %s" % json.dumps(idx))
        return 0

    bboxes = [parse_bbox(b) for b in args.bbox] if args.bbox else None
    if args.pbf or args.geofabrik or args.geofabrik_world or args.merge_pbf:
        return run_pbf_mode(args, bboxes)

    boxes = []
    for bbox in (bboxes or [DEFAULT_BBOX]):
        boxes += make_chunks(*bbox)
    bbox = bboxes or [DEFAULT_BBOX]
    op = Overpass(args.endpoint or ENDPOINTS, args.pause)
    start = time.time()
    log("building bbox S,W,N,E=%s: %d chunks -> %s (resume=%s)"
        % (bbox, len(boxes), args.out, args.resume))

    failed, stopped = [], False
    done_new = 0
    for i, box in enumerate(boxes, 1):
        if args.max_seconds and time.time() - start > args.max_seconds:
            log("time budget reached, stopping before chunk %d/%d" % (i, len(boxes)))
            stopped = True
            break
        t0 = time.time()
        try:
            raw, cached = fetch_chunk(op, box, args.raw, args.resume)
            cells, rows = process_chunk(box, raw, args.out)
        except Fatal as e:
            log("[%d/%d] %s FAILED: %s" % (i, len(boxes), box_name(box), e))
            failed.append(box)
            continue
        if not cached:
            done_new += 1
        log("[%d/%d] %s %s: %d elements, %d rows, %d cells, %.1fs (requests so far %d, %.0fs in requests)"
            % (i, len(boxes), box_name(box), "cached" if cached else "fetched",
               len(raw["features"]), rows, cells, time.time() - t0,
               op.requests, op.request_seconds))

    idx, big = write_index(args.out, args.version)
    log("index: %s; largest cell %s = %d bytes" % (json.dumps(idx), big[1], big[0]))
    if bboxes:
        summarize(args.out, bboxes)
    log("elapsed %.0fs, %d requests, %.0fs in requests, %d new chunks, %d failed"
        % (time.time() - start, op.requests, op.request_seconds, done_new, len(failed)))
    if failed:
        log("failed boxes: %s" % ", ".join(box_name(b) for b in failed))
        return 2
    return 3 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
