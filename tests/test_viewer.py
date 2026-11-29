"""Тести переглядача: читання CSV, захист від виходу за межі results, HTTP API."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from argparse import Namespace
from http.server import ThreadingHTTPServer
from pathlib import Path

import lead_finder as lf
import viewer


def write(path, text):
    path.write_text(text, encoding="utf-8-sig")


class ReadCsvTest(unittest.TestCase):
    def test_semicolon_and_comma_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a.csv", Path(tmp) / "b.csv"
            write(a, "name;phone\nСТО «Ґ»;+380\n")
            write(b, "name,phone\nСТО Б,067\n")
            self.assertEqual(viewer.read_csv(a), [{"name": "СТО «Ґ»", "phone": "+380"}])
            self.assertEqual(viewer.read_csv(b), [{"name": "СТО Б", "phone": "067"}])

    def test_resolve_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            write(d / "lviv.csv", "name\n")
            self.assertEqual(viewer.resolve_result_file(d, "lviv.csv"), d / "lviv.csv")
            for bad in ("../lviv.csv", "..\\lviv.csv", "sub/lviv.csv", "lviv.txt", "", "missing.csv"):
                self.assertIsNone(viewer.resolve_result_file(d, bad), bad)

    def test_list_counts_rows_and_high(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            write(d / "kyiv.csv", "name;sales_priority\nA;high\nB;low\nC;high\n")
            files = viewer.list_result_files(d)
            self.assertEqual([(f["city"], f["rows"], f["high"]) for f in files], [("kyiv", 3, 2)])


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        write(d / "lutsk.csv", "name;sales_priority\nСТО Луцьк;medium\n")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), viewer.make_handler(d))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.status, r.read()

    def test_index_and_api(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Lead Finder", body)
        _, body = self.get("/api/files")
        self.assertEqual(json.loads(body)[0]["file"], "lutsk.csv")
        _, body = self.get("/api/file?name=lutsk.csv")
        self.assertEqual(json.loads(body)["rows"][0]["name"], "СТО Луцьк")

    def test_traversal_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/file?name=..%2Flead_finder.py")
        self.assertEqual(ctx.exception.code, 404)


class DefaultOutputTest(unittest.TestCase):
    def test_per_city_file(self):
        self.assertEqual(lf.default_output(Namespace(city="kyiv", lat=None, lon=None)), Path("results/kyiv.csv"))

    def test_custom_coords_do_not_overwrite_city(self):
        self.assertEqual(lf.default_output(Namespace(city="lviv", lat=49.8, lon=24.0)), Path("results/lviv_49.800_24.000.csv"))


if __name__ == "__main__":
    unittest.main()
