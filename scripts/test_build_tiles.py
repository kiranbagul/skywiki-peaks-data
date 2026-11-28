import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import build_tiles as bt  # noqa: E402


class ParseTests(unittest.TestCase):
    def test_ele(self):
        cases = {
            "8848": "8848", "8848 m": "8848", "8,848": "8848", "8848.86": "8849",
            "29032 ft": "8849", "29032'": "8849", "~1200": "1200", "1234,5": "1235",
            "8,848.86": "8849", "-120": "-120", "1200;1300": "", "abc": "",
            "9500": "", "-900": "", "": "", "8.848": "", "1.234.567": "",
        }
        for src, want in cases.items():
            self.assertEqual(bt.parse_ele(src), want, src)

    def test_cell_name(self):
        self.assertEqual(bt.cell_name(27.98, 86.92), "N27/E086")
        self.assertEqual(bt.cell_name(-2.3, -70.2), "S03/W071")
        self.assertEqual(bt.cell_name(0.0, 0.0), "N00/E000")

    def test_row(self):
        el = {"type": "node", "id": 10, "lat": 1.000004, "lon": 2.0,
              "tags": {"name": "A\tB", "name:en": "A B", "natural": "saddle",
                       "mountain_pass": "yes", "alt_name": "X;A B;X;Y",
                       "wikidata": "Q513", "wikipedia": "en:Foo", "ele": "100 m"}}
        r = bt.make_row(el)
        self.assertEqual(r["kind"], "pass")
        self.assertEqual(r["osm_id"], 40)
        self.assertEqual(r["name"], "A B")
        self.assertEqual(r["name_en"], "")
        self.assertEqual(r["alt_names"], "X;Y")
        self.assertEqual(len(bt.row_line(r).split("\t")), 12)

    def test_range_index(self):
        sq = [{"lat": 0, "lon": 0}, {"lat": 0, "lon": 2}, {"lat": 2, "lon": 2},
              {"lat": 2, "lon": 0}, {"lat": 0, "lon": 0}]
        line = [{"lat": 10, "lon": 10}, {"lat": 10, "lon": 12}]
        idx = bt.RangeIndex([
            {"type": "way", "tags": {"name": "Box"}, "geometry": sq},
            {"type": "way", "tags": {"name": "Linea", "name:en": "Line"}, "geometry": line},
        ])
        self.assertEqual(idx.find(1, 1, set()), "Box")
        self.assertEqual(idx.find(5, 5, set()), "")
        self.assertEqual(idx.find(10.05, 11, set()), "Line")
        self.assertEqual(idx.find(10.2, 11, set()), "")


class KindTests(unittest.TestCase):
    def kind(self, tags, typ="node"):
        return bt.feature_kind(tags, typ)

    def test_kinds(self):
        cases = [
            ({"natural": "peak"}, "node", "peak"),
            ({"natural": "peak", "historic": "fort"}, "node", "fort"),
            ({"natural": "hill", "historic": "castle", "castle_type": "fortress"}, "way", "fort"),
            ({"historic": "castle", "castle_type": "defensive"}, "way", "fort"),
            ({"natural": "volcano", "historic": "fort"}, "node", "volcano"),
            ({"natural": "saddle", "mountain_pass": "yes"}, "node", "pass"),
            ({"natural": "peak", "mountain_pass": "yes"}, "node", "peak"),
            ({"natural": "cave_entrance"}, "node", "cave"),
            ({"natural": "spring"}, "node", "spring"),
            ({"waterway": "waterfall"}, "node", "waterfall"),
            ({"natural": "waterfall"}, "node", "waterfall"),
            ({"natural": "water", "water": "lake"}, "relation", "lake"),
            ({"natural": "water", "water": "pond"}, "way", "lake"),
            ({"natural": "water", "water": "river"}, "way", None),
            ({"natural": "water"}, "way", None),
            ({"landuse": "reservoir"}, "way", "lake"),
            ({"amenity": "shelter"}, "node", "shelter"),
            ({"tourism": "alpine_hut"}, "way", "shelter"),
            ({"tourism": "wilderness_hut"}, "node", "shelter"),
            ({"tourism": "viewpoint"}, "node", "viewpoint"),
            ({"place": "village"}, "node", "village"),
            ({"place": "hamlet"}, "node", "village"),
            ({"place": "village"}, "way", None),
            ({"place": "town"}, "node", None),
            ({"place": "city"}, "node", None),
        ]
        for tags, typ, want in cases:
            self.assertEqual(self.kind(tags, typ), want, (tags, typ))

    def test_row_hamlet_and_ele(self):
        r = bt.build_row("node", 5, {"name": "H", "place": "hamlet", "ele": "310"}, 1.5, 2.5)
        self.assertEqual((r["kind"], r["hamlet"], r["ele_m"], r["osm_id"]), ("village", True, "310", 20))
        r = bt.build_row("node", 5, {"name": "V", "place": "village"}, 1.5, 2.5)
        self.assertFalse(r["hamlet"])
        self.assertEqual(r["ele_m"], "")
        self.assertIsNone(bt.build_row("node", 5, {"place": "village"}, 1.5, 2.5))

    def test_sort_order(self):
        def row(kind, ele, name):
            return {"osm_id": 1, "kind": kind, "ele_m": ele, "name": name}
        rows = [row("village", "900", "v"), row("pass", "3000", "p"), row("lake", "", "l"),
                row("hill", "500", "h"), row("fort", "1500", "f"), row("peak", "1000", "k"),
                row("volcano", "", "x"), row("shelter", "2000", "s"), row("saddle", "100", "d")]
        got = [r["name"] for r in sorted(rows, key=bt.sort_key)]
        self.assertEqual(got, ["f", "k", "h", "x", "p", "d", "l", "s", "v"])

    def test_cell_cap_drops_hamlets(self):
        rows = []
        for i in range(20000):
            rows.append(bt.build_row("node", i, {"name": "Hamlet number %d" % i, "place": "hamlet"}, 1.0, 1.0))
        rows.append(bt.build_row("node", 99999, {"name": "Big Village", "place": "village"}, 1.0, 1.0))
        rows.append(bt.build_row("node", 99998, {"name": "Peak", "natural": "peak"}, 1.0, 1.0))
        text, dropped, before = bt.cell_text(rows)
        self.assertGreater(before, bt.CELL_MAX_BYTES)
        self.assertEqual(dropped, 20000)
        self.assertEqual(len(text.splitlines()), 3)
        small, dropped, _ = bt.cell_text(rows[:10])
        self.assertEqual(dropped, 0)


class GeometryTests(unittest.TestCase):
    def test_points(self):
        self.assertEqual(bt.representative_point({"type": "Point", "coordinates": [10, 20]}), (20, 10))
        self.assertEqual(bt.representative_point({"type": "LineString", "coordinates": [[0, 0], [0, 2]]}), (1.0, 0.0))
        self.assertIsNone(bt.representative_point(None))

    def test_polygon_inside(self):
        sq = [[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]]
        lat, lon = bt.representative_point({"type": "Polygon", "coordinates": [sq]})
        self.assertEqual((lat, lon), (2.0, 2.0))
        # C shape: bbox centre (2, 2) is outside, result must be inside
        c = [[0, 0], [4, 0], [4, 1], [1, 1], [1, 3], [4, 3], [4, 4], [0, 4], [0, 0]]
        lat, lon = bt.representative_point({"type": "Polygon", "coordinates": [c]})
        self.assertTrue(bt._inside_rings(lat, lon, [c]), (lat, lon))
        # ring with a hole around the centre
        hole = [[1, 1], [3, 1], [3, 3], [1, 3], [1, 1]]
        lat, lon = bt.representative_point({"type": "Polygon", "coordinates": [sq, hole]})
        self.assertTrue(bt._inside_rings(lat, lon, [sq, hole]), (lat, lon))

    def test_range_geojson(self):
        idx = bt.RangeIndex()
        idx.add_geojson({"name": "Box"}, {"type": "Polygon", "coordinates": [
            [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]})
        idx.add_geojson({"name": "Linea", "name:en": "Line"}, {"type": "LineString",
                        "coordinates": [[10, 10], [12, 10]]})
        idx.finalize()
        self.assertEqual(idx.find(1, 1, set()), "Box")
        self.assertEqual(idx.find(10.05, 11, set()), "Line")


class VersionTests(unittest.TestCase):
    def test_next_version(self):
        import datetime, json, tempfile
        now = datetime.datetime(2026, 11, 28, 12, 0, 0)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(bt.next_version(d, now), 2026112801)
            for prev, want in ((20261128, 2026112801), (2026112802, 2026112803),
                               (2026112701, 2026112801), (2026112899, 2026112900)):
                with open(d + "/index.json", "w") as f:
                    json.dump({"version": prev}, f)
                self.assertEqual(bt.next_version(d, now), want, prev)
            self.assertEqual(bt.next_version(d, now, forced=2026112803), 2026112803)


if __name__ == "__main__":
    unittest.main()
