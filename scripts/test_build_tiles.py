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


if __name__ == "__main__":
    unittest.main()
