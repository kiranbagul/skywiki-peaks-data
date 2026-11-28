#!/usr/bin/env python3
"""Build per-1-degree-cell TSV tiles of named terrain features from OpenStreetMap.

Pulls natural=peak/volcano/hill/saddle/ridge/mountain_range/glacier and
mountain_pass=yes (named only) from the Overpass API, in 10x10 degree chunks,
checkpoints each chunk's raw result under build/raw/, and writes
<out>/v1/tiles/N27/E086.tsv style files plus <out>/index.json.

Python 3.9, standard library only.  See README.md for the data format.
"""

import argparse
import datetime
import gzip
import http.client
import json
import math
import os
import re
import socket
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

# Row order inside a cell: kind priority, then elevation descending.
KIND_ORDER = ["peak", "volcano", "pass", "saddle", "hill", "ridge", "glacier", "range"]
KIND_RANK = {k: i for i, k in enumerate(KIND_ORDER)}

NATURAL_TO_KIND = {
    "peak": "peak",
    "volcano": "volcano",
    "hill": "hill",
    "saddle": "saddle",
    "ridge": "ridge",
    "mountain_range": "range",
    "glacier": "glacier",
}
TYPE_CODE = {"node": 0, "way": 1, "relation": 2}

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


def feature_kind(tags):
    natural = tags.get("natural")
    kind = NATURAL_TO_KIND.get(natural)
    if tags.get("mountain_pass") == "yes" and (kind is None or natural == "saddle"):
        return "pass"
    return kind


def make_row(el):
    """Overpass element -> row dict, or None if it should be skipped."""
    tags = el.get("tags") or {}
    name = clean(tags.get("name"))
    if not name:
        return None
    kind = feature_kind(tags)
    if kind is None:
        return None
    typ = el.get("type")
    if typ not in TYPE_CODE:
        return None
    if typ == "node":
        lat, lon = el.get("lat"), el.get("lon")
    else:
        c = el.get("center") or {}
        lat, lon = c.get("lat"), c.get("lon")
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
        "osm_id": int(el["id"]) * 4 + TYPE_CODE[typ],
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
    }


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
    return (KIND_RANK[r["kind"]], -ele, r["name"], r["osm_id"])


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

    def __init__(self, range_elements):
        self.polys = []
        self.poly_grid = {}
        self.line_grid = {}
        self.names = {}
        for el in range_elements:
            self._add(el)
        self.polys.sort(key=lambda p: p.area)
        for idx, p in enumerate(self.polys):
            b = p.bbox
            for i in range(int(math.floor(b[0] / self.POLY_CELL)),
                           int(math.floor(b[2] / self.POLY_CELL)) + 1):
                for j in range(int(math.floor(b[1] / self.POLY_CELL)),
                               int(math.floor(b[3] / self.POLY_CELL)) + 1):
                    self.poly_grid.setdefault((i, j), []).append(idx)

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
    return ('[out:json][timeout:300];\n(\n'
            '  nwr["natural"~"^(peak|volcano|hill|saddle|ridge|mountain_range|glacier)$"]["name"]%s;\n'
            '  nwr["mountain_pass"="yes"]["name"]%s;\n'
            ');\nout tags center;\n' % (b, b))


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
    header = "\t".join(HEADER) + "\n"
    for cell, rs in cells.items():
        rs.sort(key=sort_key)
        path = os.path.join(tiles, cell + ".tsv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(header)
            for r in rs:
                f.write(row_line(r) + "\n")
        os.replace(tmp, path)

    # Remove stale files of this chunk's cells that no longer have features.
    for la in range(int(math.floor(s)), int(math.ceil(n))):
        for lo in range(int(math.floor(w)), int(math.ceil(e))):
            name = cell_name(la + 0.5, lo + 0.5)
            if name not in cells:
                stale = os.path.join(tiles, name + ".tsv")
                if os.path.exists(stale):
                    os.remove(stale)
    return len(cells), len(rows)


def write_index(out_dir):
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
        "version": int(now.strftime("%Y%m%d")),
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


def parse_bbox(text):
    try:
        s, w, n, e = [float(x) for x in text.split(",")]
    except ValueError:
        raise SystemExit("--bbox must be S,W,N,E")
    s, w, n, e = int(math.floor(s)), int(math.floor(w)), int(math.ceil(n)), int(math.ceil(e))
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        raise SystemExit("--bbox out of range")
    return s, w, n, e


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bbox", help="S,W,N,E (rounded outwards to whole degrees); default: world -60..84")
    ap.add_argument("--out", default="site", help="output site directory (default: site)")
    ap.add_argument("--raw", default="build/raw", help="raw checkpoint directory")
    ap.add_argument("--resume", action="store_true", help="reuse existing raw checkpoints")
    ap.add_argument("--pause", type=float, default=2.0, help="min seconds between requests")
    ap.add_argument("--max-seconds", type=float, default=0,
                    help="stop starting new chunks after this many seconds (exit 3)")
    ap.add_argument("--index-only", action="store_true", help="only regenerate index.json")
    ap.add_argument("--endpoint", action="append", help="Overpass endpoint (repeatable)")
    args = ap.parse_args(argv)

    if args.index_only:
        idx, big = write_index(args.out)
        log("index: %s" % json.dumps(idx))
        return 0

    bbox = parse_bbox(args.bbox) if args.bbox else DEFAULT_BBOX
    boxes = make_chunks(*bbox)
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

    idx, big = write_index(args.out)
    log("index: %s; largest cell %s = %d bytes" % (json.dumps(idx), big[1], big[0]))
    log("elapsed %.0fs, %d requests, %.0fs in requests, %d new chunks, %d failed"
        % (time.time() - start, op.requests, op.request_seconds, done_new, len(failed)))
    if failed:
        log("failed boxes: %s" % ", ".join(box_name(b) for b in failed))
        return 2
    return 3 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
