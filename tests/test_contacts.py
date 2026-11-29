"""Тести сховища статусів, витягування email/месенджерів і API запису переглядача."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import contact_finder
import contacts_store
import lead_finder as lf
import viewer

LEAD = "https://www.openstreetmap.org/node/1"


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "sub" / "c.db")
        self.conn = contacts_store.connect(self.db)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_update_and_history(self):
        contacts_store.update(self.conn, LEAD, "no_answer", "", "СТО", "lviv")
        rec = contacts_store.update(self.conn, LEAD, "demo_sent", "скинув у Viber")
        self.assertEqual(rec["status"], "demo_sent")
        self.assertEqual(rec["note"], "скинув у Viber")
        self.assertEqual([h["status"] for h in rec["history"]], ["demo_sent", "no_answer"])  # новіші першими

    def test_same_value_does_not_spam_history(self):
        contacts_store.update(self.conn, LEAD, "callback", "завтра")
        rec = contacts_store.update(self.conn, LEAD, "callback", "завтра")
        self.assertEqual(len(rec["history"]), 1)

    def test_invalid_status_rejected(self):
        with self.assertRaises(ValueError):
            contacts_store.update(self.conn, LEAD, "hacked")
        with self.assertRaises(ValueError):
            contacts_store.update(self.conn, "", "won")

    def test_extra_contacts_kept_without_history_noise(self):
        rec = contacts_store.update(self.conn, LEAD, extra="https://www.instagram.com/sto/")
        self.assertEqual((rec["status"], rec["extra"], rec["history"]), ("not_contacted", "https://www.instagram.com/sto/", []))
        rec = contacts_store.update(self.conn, LEAD, status="demo_sent")
        self.assertEqual(rec["extra"], "https://www.instagram.com/sto/")  # не затерто
        self.assertEqual(len(rec["history"]), 1)

    def test_migration_adds_extra_column(self):
        old = str(Path(self.tmp.name) / "old.db")
        import sqlite3
        c = sqlite3.connect(old)
        c.execute("CREATE TABLE contacts (lead_id TEXT PRIMARY KEY, name TEXT, city TEXT, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)")
        c.execute("INSERT INTO contacts VALUES ('x', 'n', 'c', 'won', '', '2026-01-01')")
        c.commit(); c.close()
        conn = contacts_store.connect(old)
        self.assertEqual(contacts_store.get_all(conn)["x"]["extra"], "")
        conn.close()

    def set_status_time(self, hours_ago):
        from datetime import datetime, timedelta
        stamp = (datetime.now() - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
        self.conn.execute("UPDATE contacts SET status_at = ? WHERE lead_id = ?", (stamp, LEAD))
        self.conn.commit()

    def test_written_becomes_no_answer_after_48h(self):
        contacts_store.update(self.conn, LEAD, "written")
        self.set_status_time(49)
        rec = contacts_store.get_all(self.conn)[LEAD]
        self.assertEqual(rec["status"], "no_answer")
        self.assertIn("автоматично", rec["history"][0]["note"])

    def test_written_kept_before_48h(self):
        contacts_store.update(self.conn, LEAD, "written")
        self.set_status_time(47)
        self.assertEqual(contacts_store.get_all(self.conn)[LEAD]["status"], "written")

    def test_note_edit_does_not_reset_timer(self):
        contacts_store.update(self.conn, LEAD, "written")
        self.set_status_time(10)
        before = self.conn.execute("SELECT status_at FROM contacts WHERE lead_id = ?", (LEAD,)).fetchone()[0]
        contacts_store.update(self.conn, LEAD, note="написав в Instagram")
        after = self.conn.execute("SELECT status_at FROM contacts WHERE lead_id = ?", (LEAD,)).fetchone()[0]
        self.assertEqual(before, after)  # нотатка не скидає 48-годинний таймер

    def test_other_statuses_not_touched(self):
        contacts_store.update(self.conn, LEAD, "demo_sent")
        self.set_status_time(500)
        self.assertEqual(contacts_store.get_all(self.conn)[LEAD]["status"], "demo_sent")

    def test_load_statuses_applies_expiry(self):
        contacts_store.update(self.conn, LEAD, "written")
        self.set_status_time(72)
        self.assertEqual(contacts_store.load_statuses(self.db), {LEAD: "no_answer"})

    def test_load_statuses(self):
        contacts_store.update(self.conn, LEAD, "won")
        self.assertEqual(contacts_store.load_statuses(self.db), {LEAD: "won"})

    def test_load_statuses_missing_db_does_not_create(self):
        missing = Path(self.tmp.name) / "none" / "x.db"
        self.assertEqual(contacts_store.load_statuses(str(missing)), {})
        self.assertFalse(missing.exists())


class EmailExtractionTest(unittest.TestCase):
    def test_clean_emails_filters_junk(self):
        found = lf.clean_emails(["Info@STO.com.ua.", "logo@2x.png", "user@example.com", "a@b", "info@sto.com.ua", "x@sentry.io"])
        self.assertEqual(found, ["info@sto.com.ua"])

    def test_osm_email_and_messengers(self):
        lead = lf.make_lead({"type": "node", "id": 1, "tags": {"name": "X", "contact:email": "a@sto.ua; b@sto.ua", "contact:telegram": "@sto_lviv"}}, "lviv")
        self.assertEqual(lead["email"], "a@sto.ua; b@sto.ua")
        self.assertEqual(lead["messengers"], "telegram: @sto_lviv")

    def test_missing_contacts_are_empty(self):
        lead = lf.make_lead({"type": "node", "id": 1, "tags": {"name": "X"}}, "lviv")
        self.assertEqual((lead["email"], lead["messengers"]), ("", ""))

    def page(self, html, url="https://sto.ua/"):
        resp = mock.MagicMock(status_code=200, headers={"Content-Type": "text/html"}, url=url)
        resp.iter_content.return_value = [html.encode("utf-8")]
        resp.__enter__.return_value = resp
        return resp

    def test_website_contacts_extracted(self):
        html = '<html><head><meta charset="utf-8"><title>СТО</title></head><body><a href="mailto:Info@sto.ua?subject=hi">пошта</a> service@sto.ua <img src="logo@2x.png"><a href="https://instagram.com/sto_lviv?igsh=1">ig</a><a href="https://www.facebook.com/sharer/sharer.php?u=x">share</a><a href="https://t.me/sto_bot">tg</a><a href="viber://chat?number=%2B380671234567">v</a><a href="https://google.com">g</a><a href="https://t.me/share/url?url=x">share</a><a href="https://wa.me/?text=hi">share</a></body></html>'
        session = mock.Mock()
        session.get.return_value = self.page(html)
        contacts = lf.analyze_website(session, "https://sto.ua")["site_contacts"]
        self.assertEqual(contacts["emails"], ["info@sto.ua", "service@sto.ua"])
        self.assertEqual(contacts["socials"], ["https://www.instagram.com/sto_lviv/", "https://t.me/sto_bot"])
        self.assertEqual(contacts["messengers"], ["viber://chat?number=%2B380671234567"])
        self.assertEqual(session.get.call_count, 1)  # email знайдено на головній — сторінку контактів не чіпаємо

    def test_contact_page_fetched_when_no_email_on_home(self):
        home = '<html><body><a href="/kontakty/">Контакти</a><a href="https://other.site/contact">чужий</a></body></html>'
        contacts_html = '<html><body>Пишіть: sto@sto.ua <a href="https://www.facebook.com/sto.lviv/">fb</a></body></html>'
        session = mock.Mock()
        session.get.side_effect = [self.page(home), self.page(contacts_html, "https://sto.ua/kontakty/")]
        contacts = lf.analyze_website(session, "https://sto.ua")["site_contacts"]
        self.assertEqual(contacts["emails"], ["sto@sto.ua"])
        self.assertEqual(contacts["socials"], ["https://www.facebook.com/sto.lviv"])
        self.assertEqual(session.get.call_args_list[1].args[0], "https://sto.ua/kontakty/")
        self.assertEqual(session.get.call_count, 2)  # не більше одного додаткового запиту

    def test_merge_prefers_osm_email(self):
        lead = {"email": "osm@sto.ua", "messengers": "telegram: @a", "social": "https://www.instagram.com/a/"}
        lf.merge_site_contacts(lead, {"emails": ["site@sto.ua"], "socials": ["https://www.instagram.com/a/", "https://t.me/b"], "messengers": []})
        self.assertEqual(lead["email"], "osm@sto.ua")
        self.assertEqual(lead["social"], "https://www.instagram.com/a/; https://t.me/b")
        lead = {"email": "", "messengers": "", "social": ""}
        lf.merge_site_contacts(lead, {"emails": ["site@sto.ua"], "socials": [], "messengers": []})
        self.assertEqual(lead["email"], "site@sto.ua")

    def test_osm_social_usernames(self):
        lead = lf.make_lead({"type": "node", "id": 1, "tags": {"name": "X", "contact:instagram": "@sto.lviv", "contact:facebook": "https://facebook.com/stolviv"}}, "lviv")
        self.assertEqual(lead["social"], "https://www.instagram.com/sto.lviv/; https://www.facebook.com/stolviv")


class SocialSearchTest(unittest.TestCase):
    def test_normalize_social(self):
        n = contact_finder.normalize_social
        self.assertEqual(n("https://m.facebook.com/profile.php?id=615&ref=x"), "https://www.facebook.com/profile.php?id=615")
        self.assertEqual(n("https://www.instagram.com/p/ABC123/"), "")  # пост, не профіль
        self.assertEqual(n("https://www.facebook.com/groups/123"), "")
        self.assertEqual(n("https://www.tiktok.com/@sto.lviv?lang=uk"), "https://www.tiktok.com/@sto.lviv")
        self.assertEqual(n("https://t.me/share/url?url=x"), "")

    def test_generic_name_not_searched(self):
        session = mock.Mock()
        self.assertEqual(contact_finder.search_socials(session, "key", "СТО Автосервіс", "Львів"), [])
        session.get.assert_not_called()  # кредити не витрачаємо

    def test_search_keeps_only_matching_profiles(self):
        results = {"web": {"results": [
            {"url": "https://www.instagram.com/techdrive_lviv/", "title": "Tech Drive (@techdrive_lviv)", "description": "СТО"},
            {"url": "https://www.instagram.com/random_garage/", "title": "Random", "description": "інше СТО"},
            {"url": "https://www.facebook.com/techdrive.lviv/posts/1", "title": "Tech Drive", "description": ""},
            {"url": "https://ua.sto.example/tech-drive", "title": "Tech Drive", "description": ""},
        ]}}
        session = mock.Mock()
        session.get.return_value = mock.Mock(status_code=200, json=mock.Mock(return_value=results))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(contact_finder, "SEARCH_CACHE", Path(tmp)):
            found = contact_finder.search_socials(session, "key", 'СТО "Tech Drive"', "Львів")
            self.assertEqual(found, ["https://www.instagram.com/techdrive_lviv/", "https://www.facebook.com/techdrive.lviv"])
            contact_finder.search_socials(session, "key", 'СТО "Tech Drive"', "Львів")
        self.assertEqual(session.get.call_count, 1)  # повтор — з кешу

    def test_bad_key_raises(self):
        session = mock.Mock()
        session.get.return_value = mock.Mock(status_code=401)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(contact_finder, "SEARCH_CACHE", Path(tmp)):
            with self.assertRaises(PermissionError):
                contact_finder.search_socials(session, "bad", "Tech Drive", "Львів")

    def test_find_socials_without_key_skips(self):
        args = mock.Mock(brave_key=None, search_limit=10, city="lviv")
        with mock.patch.dict("os.environ", {}, clear=True), mock.patch("builtins.print"):
            session = mock.Mock()
            lf.find_socials_for(session, [{"name": "Tech Drive", "email": "", "social": "", "messengers": "", "activity_status": ""}], args)
        session.get.assert_not_called()

    def test_find_socials_only_for_leads_without_channel(self):
        leads = [
            {"name": "Tech Drive", "email": "", "social": "", "messengers": "", "activity_status": "", "found_socials": ""},
            {"name": "Has Mail", "email": "a@b.ua", "social": "", "messengers": "", "activity_status": "", "found_socials": ""},
            {"name": "Closed One", "email": "", "social": "", "messengers": "", "activity_status": "possibly_closed", "found_socials": ""},
        ]
        args = mock.Mock(brave_key="k", search_limit=10, city="lviv")
        with mock.patch.object(lf, "search_socials", return_value=["https://www.instagram.com/td/"]) as s, mock.patch("builtins.print"), mock.patch.object(lf.time, "sleep"):
            lf.find_socials_for(mock.Mock(), leads, args)
        self.assertEqual([c.args[2] for c in s.call_args_list], ["Tech Drive"])
        self.assertEqual(leads[0]["found_socials"], "https://www.instagram.com/td/")


class ContactsApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.db = str(d / "c.db")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), viewer.make_handler(d, self.db))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_port
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def post(self, payload, content_type="application/json", headers=None):
        req = urllib.request.Request(self.base + "/api/contacts", data=json.dumps(payload).encode(), method="POST", headers={"Content-Type": content_type, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_save_and_read_back(self):
        status, rec = self.post({"lead_id": LEAD, "status": "interested", "note": "просять ціну", "name": "СТО"}, headers={"Origin": self.base})
        self.assertEqual((status, rec["status"]), (200, "interested"))
        with urllib.request.urlopen(self.base + "/api/contacts", timeout=5) as r:
            data = json.loads(r.read())
        self.assertEqual(data["contacts"][LEAD]["note"], "просять ціну")
        self.assertIn("won", data["statuses"])

    def test_foreign_origin_rejected(self):
        status, _ = self.post({"lead_id": LEAD, "status": "won"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_non_json_rejected(self):
        status, _ = self.post({"lead_id": LEAD, "status": "won"}, content_type="text/plain")
        self.assertEqual(status, 415)

    def test_bad_status_400(self):
        status, body = self.post({"lead_id": LEAD, "status": "nope"})
        self.assertEqual(status, 400)
        self.assertIn("статус", body["error"])

    def test_foreign_host_rejected(self):
        req = urllib.request.Request(self.base + "/api/contacts", headers={"Host": "evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
