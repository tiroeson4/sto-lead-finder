"""Тести скорингу, відсутніх даних, дедуплікації, експорту та обробки помилок CLI."""

import csv
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import lead_finder as lf
from overpass_client import OverpassError


def item(tags=None, **extra):
    base = {"type": "node", "id": 1, "lat": 49.84, "lon": 24.03, "timestamp": "", "tags": {"name": "СТО Тест", **(tags or {})}}
    base.update(extra)
    return base


def scored(tags=None, website_status=None, **extra):
    lead = lf.make_lead(item(tags, **extra), "lviv")
    lead["website_status"] = website_status or ("absent" if not lead["website"] else "not_checked")
    return lf.score(lead)


class MakeLeadTest(unittest.TestCase):
    def test_missing_data_does_not_crash_and_is_not_invented(self):
        lead = lf.make_lead({"type": "way", "id": 5, "tags": {"name": "X"}}, "lviv")
        self.assertEqual((lead["phone"], lead["website"], lead["social"], lead["address"], lead["opening_hours"]), ("", "", "", "", ""))
        self.assertIsNone(lead["latitude"])
        self.assertIsNone(lead["osm_age_days"])
        lf.score(lead)  # не падає без координат і дати

    def test_way_uses_center_coords(self):
        lead = lf.make_lead({"type": "way", "id": 5, "center": {"lat": 1.5, "lon": 2.5}, "tags": {"name": "X"}}, "lviv")
        self.assertEqual((lead["latitude"], lead["longitude"]), (1.5, 2.5))

    def test_unnamed_and_disused_skipped(self):
        self.assertIsNone(lf.make_lead({"type": "node", "id": 1, "tags": {}}, "lviv"))
        self.assertIsNone(lf.make_lead(item({"disused:shop": "car_repair"}), "lviv"))

    def test_social_website_moved_to_social(self):
        lead = lf.make_lead(item({"website": "instagram.com/sto"}), "lviv")
        self.assertEqual(lead["website"], "")
        self.assertEqual(lead["social"], "https://www.instagram.com/sto/")


class ScoreTest(unittest.TestCase):
    def test_no_website_full_contacts(self):
        lead = scored({"phone": "+380671234567", "contact:instagram": "https://instagram.com/x", "addr:street": "Городоцька", "addr:housenumber": "1", "opening_hours": "Mo-Fr 09:00-18:00"})
        self.assertEqual(lead["sales_score"], 4 + 2 + 1 + 1)
        self.assertEqual(lead["activity_score"], 2 + 1 + 1)
        # Телефон і графік не доводять, що СТО працює, — тому не HIGH, а MEDIUM.
        self.assertEqual(lead["sales_priority"], "medium")

    def test_broken_website_statuses(self):
        for status in ("unreachable", "404", "410", "500", "503", "521"):
            lead = scored({"website": "https://sto.example"}, website_status=status)
            self.assertEqual(lead["sales_score"], 3, status)

    def test_bot_protection_is_not_broken(self):
        lead = scored({"website": "https://sto.example"}, website_status="403")
        self.assertEqual(lead["sales_score"], 0)
        self.assertIn("блокує", lead["reason"])

    def test_working_site_without_form_and_prices(self):
        lead = scored({"website": "https://sto.example"}, website_status="200")
        self.assertEqual(lead["sales_score"], 2)
        self.assertEqual(lead["activity_score"], 2)

    def test_closed_marker_zeroes_sales(self):
        lead = scored({"disused": "yes", "phone": "123"})
        self.assertEqual(lead["activity_status"], "possibly_closed")
        self.assertEqual(lead["sales_score"], 0)
        self.assertEqual(lead["sales_priority"], "low")

    def test_bare_record_is_low(self):
        lead = scored()
        self.assertEqual(lead["sales_score"], 4)
        self.assertEqual(lead["activity_score"], 0)
        self.assertEqual(lead["sales_priority"], "low")


class DedupTest(unittest.TestCase):
    def lead(self, name, phone="", lat=49.84, lon=24.03, address=""):
        return {"name": name, "phone": phone, "latitude": lat, "longitude": lon, "address": address}

    def test_same_phone_in_different_formats(self):
        self.assertEqual(lf.dedup_key(self.lead("СТО", "+380 67 123 45 67")), lf.dedup_key(self.lead("сто ", "067-123-45-67")))

    def test_branches_without_phone_not_merged(self):
        self.assertNotEqual(lf.dedup_key(self.lead("Bosch Service", lat=49.80)), lf.dedup_key(self.lead("Bosch Service", lat=49.85)))

    def test_multiple_phones_use_first(self):
        self.assertEqual(lf.phone_key("+380671234567; +380501112233"), "671234567")


class FetchOsmTest(unittest.TestCase):
    def test_filters_bbox_corners_by_distance(self):
        near = {"type": "node", "id": 1, "lat": 49.8397, "lon": 24.0297}
        corner = {"type": "node", "id": 2, "lat": 49.8397 + 0.07, "lon": 24.0297 + 0.1}  # ~11 км
        no_coords = {"type": "way", "id": 3}
        with mock.patch.object(lf, "fetch_elements", return_value=[near, corner, no_coords]):
            result = lf.fetch_osm(mock.Mock(), 49.8397, 24.0297, 8000, cache_hours=0, log=lambda *_: None)
        self.assertEqual([e["id"] for e in result], [1])


class ExportTest(unittest.TestCase):
    def test_csv_is_excel_friendly_and_keeps_unicode(self):
        lead = scored({"name": "СТО «Ґанок» ; тест", "phone": "+380671234567"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "out.csv"
            lf.write_csv([lead], path)
            raw = path.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # BOM для Excel
            with path.open(encoding="utf-8-sig", newline="") as fp:
                rows = list(csv.DictReader(fp, delimiter=";"))
        self.assertEqual(rows[0]["name"], "СТО «Ґанок» ; тест")  # ";" у назві екрановано лапками
        self.assertEqual(list(rows[0].keys()), lf.FIELDNAMES)

    def test_summary_counts(self):
        leads = [scored({"phone": "1"}), scored({"website": "https://a.example"}, website_status="unreachable"), scored({"disused": "yes"})]
        s = lf.summarize(leads)
        self.assertEqual(s["Знайдено СТО"], 3)
        self.assertEqual(s["Мають власний сайт"], 1)
        self.assertEqual(s["Сайт недоступний/помилка"], 1)
        self.assertEqual(s["Можливо закриті"], 1)


class MainErrorHandlingTest(unittest.TestCase):
    def test_overpass_failure_exits_cleanly_without_writing_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "leads.csv"
            argv = ["lead_finder.py", "--city", "lviv", "--source", "osm", "--output", str(out), "--cache-hours", "0"]
            err = io.StringIO()
            with mock.patch.object(sys, "argv", argv), mock.patch.object(lf, "fetch_elements", side_effect=OverpassError("усі сервери недоступні")), redirect_stdout(io.StringIO()), redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    lf.main()
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("ПОМИЛКА", err.getvalue())
            self.assertFalse(out.exists())  # не створюємо порожній CSV, наче СТО не знайдено


if __name__ == "__main__":
    unittest.main()


class DotenvTest(unittest.TestCase):
    def test_reads_keys_without_overriding_system(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text('# коментар\nGOOGLE_MAPS_API_KEY="abc123"\nexport BRAVE_API_KEY=br\nEMPTY=\nSTO_TEST_KEEP=from_file\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"STO_TEST_KEEP": "from_system"}, clear=True):
                lf.load_dotenv(env)
                self.assertEqual(os.environ["GOOGLE_MAPS_API_KEY"], "abc123")
                self.assertEqual(os.environ["BRAVE_API_KEY"], "br")
                self.assertEqual(os.environ["STO_TEST_KEEP"], "from_system")
                self.assertNotIn("EMPTY", os.environ)

    def test_missing_file_is_fine(self):
        lf.load_dotenv(Path("definitely_missing.env"))
