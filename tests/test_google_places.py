"""Тести Google Places: захист від платежів, поділ квадратів, перетворення в лід, скоринг."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import google_places as gp
import lead_finder as lf


def ok(payload):
    return mock.Mock(status_code=200, json=mock.Mock(return_value=payload))


def place(pid, days_ago=None, **extra):
    p = {"id": pid, "displayName": {"text": f"СТО {pid}"}, "location": {"latitude": 49.84, "longitude": 24.03}, "businessStatus": "OPERATIONAL"}
    if days_ago is not None:
        p["reviews"] = [{"publishTime": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")}, {"publishTime": "2019-01-01T00:00:00Z"}]
    p.update(extra)
    return p


class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.usage = Path(self.tmp.name) / "usage.json"
        self.cache = mock.patch.object(gp, "CACHE_DIR", Path(self.tmp.name) / "cache")
        self.cache.start()

    def tearDown(self):
        self.cache.stop()
        self.tmp.cleanup()

    def client(self, session, **kw):
        return gp.PlacesClient(session, "key", usage_file=self.usage, cache_hours=0, log=lambda *_: None, sleep=lambda *_: None, **kw)

    def test_monthly_limit_blocks_before_sending(self):
        self.usage.write_text(json.dumps({gp.current_month(): 900}), encoding="utf-8")
        session = mock.Mock()
        with self.assertRaises(gp.BudgetExceeded):
            self.client(session, monthly_limit=900).search_tile((49.8, 24.0, 49.9, 24.1))
        session.post.assert_not_called()  # жодного запиту в Google

    def test_requests_are_counted_across_runs(self):
        session = mock.Mock()
        session.post.return_value = ok({"places": [place("a")]})
        self.client(session).search_tile((49.8, 24.0, 49.9, 24.1))
        self.client(session).search_tile((49.8, 24.0, 49.9, 24.1))
        self.assertEqual(gp.used_this_month(self.usage), 2)

    def test_failed_requests_also_counted(self):
        session = mock.Mock()
        session.post.return_value = mock.Mock(status_code=403, json=mock.Mock(return_value={"error": {"message": "API not enabled"}}))
        with self.assertRaises(gp.GooglePlacesError) as ctx:
            self.client(session).search_tile((49.8, 24.0, 49.9, 24.1))
        self.assertIn("Places API (New)", str(ctx.exception))
        self.assertEqual(gp.used_this_month(self.usage), 1)

    def test_budget_stop_keeps_partial_results(self):
        session = mock.Mock()
        session.post.return_value = ok({"places": [place("a")]})
        c = self.client(session, max_requests=1)
        found = c.search_area(49.84, 24.03, 3000, tile_m=2000)  # 9 квадратів, але дозволено лише 1 запит
        self.assertEqual([p["id"] for p in found], ["a"])
        self.assertIn("не оброблено квадратів", c.incomplete)
        self.assertEqual(session.post.call_count, 1)

    def test_cache_does_not_spend_budget(self):
        session = mock.Mock()
        session.post.return_value = ok({"places": [place("a")]})
        c = gp.PlacesClient(session, "key", usage_file=self.usage, cache_hours=12, log=lambda *_: None, sleep=lambda *_: None)
        c.search_tile((49.8, 24.0, 49.9, 24.1))
        c.search_tile((49.8, 24.0, 49.9, 24.1))
        self.assertEqual(session.post.call_count, 1)
        self.assertEqual(gp.used_this_month(self.usage), 1)

    def test_cache_never_longer_than_30_days(self):
        c = gp.PlacesClient(mock.Mock(), "key", cache_hours=10_000)
        self.assertEqual(c.cache_hours, 30 * 24)

    def test_full_tile_is_split(self):
        session = mock.Mock()
        page = lambda ids, token=None: ok({"places": [place(i) for i in ids], **({"nextPageToken": token} if token else {})})
        # Перший квадрат: 3 сторінки і ще є продовження → ділимо на 4; підквадрати — по одному місцю.
        session.post.side_effect = [page(["a"], "t1"), page(["b"], "t2"), page(["c"], "t3"), page(["d"]), page(["e"]), page(["a"]), page(["f"])]
        c = self.client(session)
        found = c.search_area(49.84, 24.03, 1000, tile_m=2000)
        self.assertEqual(sorted(p["id"] for p in found), ["a", "b", "c", "d", "e", "f"])
        self.assertEqual(session.post.call_count, 7)
        body = session.post.call_args_list[0].kwargs["json"]
        self.assertEqual((body["includedType"], body["strictTypeFiltering"]), ("car_repair", True))
        self.assertIn("places.nationalPhoneNumber", session.post.call_args_list[0].kwargs["headers"]["X-Goog-FieldMask"])

    def test_cli_rejects_paid_monthly_limit(self):
        with mock.patch("sys.argv", ["lead_finder.py", "--google-monthly-limit", "5000"]), mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                lf.parse_args()


class GoogleLeadTest(unittest.TestCase):
    def test_fields_mapped_and_nothing_invented(self):
        lead = lf.make_lead_from_google(place("x", days_ago=20, nationalPhoneNumber="067 123 4567", websiteUri="https://instagram.com/sto_x", userRatingCount=42, rating=4.7, googleMapsUri="https://maps.google.com/?cid=1"), "lviv")
        self.assertEqual(lead["phone"], "067 123 4567")
        self.assertEqual((lead["website"], lead["social"]), ("", "https://www.instagram.com/sto_x/"))
        self.assertEqual(lead["last_review_days"], 20)  # найсвіжіший з відгуків
        self.assertEqual(lead["lead_id"], "google:x")
        self.assertEqual(lead["email"], "")
        bare = lf.make_lead_from_google({"id": "y", "displayName": {"text": "Y"}}, "lviv")
        self.assertEqual((bare["phone"], bare["address"], bare["last_review_days"]), ("", "", None))

    def score(self, **kw):
        lead = lf.make_lead_from_google(place("x", **kw), "lviv")
        lead["website_status"] = "absent" if not lead["website"] else "not_checked"
        return lf.score(lead)

    def test_fresh_review_makes_high(self):
        lead = self.score(days_ago=30, nationalPhoneNumber="0671234567", websiteUri="https://instagram.com/x", shortFormattedAddress="вул. Городоцька, 1")
        self.assertEqual(lead["activity_status"], "likely_active")
        self.assertEqual(lead["sales_priority"], "high")

    def test_no_fresh_review_not_high(self):
        lead = self.score(days_ago=400, nationalPhoneNumber="0671234567", websiteUri="https://instagram.com/x", shortFormattedAddress="вул. Городоцька, 1")
        self.assertNotEqual(lead["sales_priority"], "high")

    def test_closed_permanently_excluded(self):
        lead = self.score(days_ago=10, businessStatus="CLOSED_PERMANENTLY", nationalPhoneNumber="0671234567")
        self.assertEqual((lead["activity_status"], lead["sales_priority"], lead["sales_score"]), ("closed", "excluded", 0))

    def test_temporarily_closed(self):
        lead = self.score(businessStatus="CLOSED_TEMPORARILY")
        self.assertEqual(lead["activity_status"], "possibly_closed")


if __name__ == "__main__":
    unittest.main()
