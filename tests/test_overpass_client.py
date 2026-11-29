"""Тести мережевої логіки Overpass з моками — без реальних запитів."""

import unittest
from unittest import mock

import requests

from overpass_client import OverpassError, OverpassQueryError, build_car_repair_query, fetch_elements

A, B = "https://a.example/api/interpreter", "https://b.example/api/interpreter"


def resp(status=200, payload=None, content_type="application/json", headers=None, json_error=False):
    r = mock.Mock(status_code=status, headers={"Content-Type": content_type, **(headers or {})}, text="err")
    if json_error:
        r.json.side_effect = ValueError("no json")
    else:
        r.json.return_value = payload
    return r


def fetch(session, endpoints=(A, B), **kw):
    sleeps = []
    result = fetch_elements(session, "q", endpoints=endpoints, log=lambda *_: None, sleep=sleeps.append, **kw)
    return result, sleeps


class FetchElementsTest(unittest.TestCase):
    def test_success_first_server(self):
        s = mock.Mock()
        s.post.return_value = resp(payload={"elements": [{"id": 1}]})
        result, sleeps = fetch(s)
        self.assertEqual(result, [{"id": 1}])
        self.assertEqual(s.post.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_timeout_falls_back_to_next_server(self):
        s = mock.Mock()
        s.post.side_effect = [requests.exceptions.ReadTimeout("slow"), resp(payload={"elements": [{"id": 2}]})]
        result, _ = fetch(s)
        self.assertEqual(result, [{"id": 2}])
        self.assertEqual([c.args[0] for c in s.post.call_args_list], [A, B])

    def test_connection_error_falls_back(self):
        s = mock.Mock()
        s.post.side_effect = [requests.exceptions.ConnectionError("dns"), resp(payload={"elements": []})]
        result, _ = fetch(s)
        self.assertEqual(result, [])

    def test_separate_connect_and_read_timeouts(self):
        s = mock.Mock()
        s.post.return_value = resp(payload={"elements": []})
        fetch(s, connect_timeout=7, read_timeout=55)
        self.assertEqual(s.post.call_args.kwargs["timeout"], (7, 55))

    def test_429_and_5xx_retry_with_pause(self):
        s = mock.Mock()
        s.post.side_effect = [resp(429), resp(504), resp(payload={"elements": [{"id": 3}]})]
        result, sleeps = fetch(s, rounds=2, backoff=5)
        self.assertEqual(result, [{"id": 3}])
        self.assertEqual(sleeps, [5])  # одна пауза між раундами

    def test_retry_after_is_respected_but_capped(self):
        s = mock.Mock()
        s.post.side_effect = [resp(429, headers={"Retry-After": "999"}), resp(503), resp(payload={"elements": []})]
        _, sleeps = fetch(s, rounds=2, max_wait=40)
        self.assertEqual(sleeps, [40])

    def test_all_servers_fail_raises_not_empty_list(self):
        s = mock.Mock()
        s.post.side_effect = requests.exceptions.ReadTimeout("slow")
        with self.assertRaises(OverpassError) as ctx:
            fetch(s, rounds=2)
        self.assertEqual(s.post.call_count, 4)  # 2 сервери × 2 раунди, не більше
        self.assertIn("a.example", str(ctx.exception))
        self.assertIn("b.example", str(ctx.exception))

    def test_bad_request_is_not_retried(self):
        s = mock.Mock()
        s.post.return_value = resp(400)
        with self.assertRaises(OverpassQueryError):
            fetch(s)
        self.assertEqual(s.post.call_count, 1)

    def test_html_instead_of_json_is_error(self):
        s = mock.Mock()
        s.post.side_effect = [resp(content_type="text/html", json_error=True), resp(payload={"elements": [{"id": 4}]})]
        result, _ = fetch(s)
        self.assertEqual(result, [{"id": 4}])

    def test_json_without_elements_is_error(self):
        s = mock.Mock()
        s.post.side_effect = [resp(payload={"foo": 1}), resp(payload={"elements": []})]
        result, _ = fetch(s)
        self.assertEqual(result, [])
        self.assertEqual(s.post.call_count, 2)

    def test_partial_result_with_runtime_error_remark_is_rejected(self):
        s = mock.Mock()
        partial = {"elements": [{"id": 1}], "remark": "runtime error: Query timed out in \"query\" at line 1 after 60 seconds."}
        s.post.side_effect = [resp(payload=partial), resp(payload={"elements": [{"id": 1}, {"id": 2}]})]
        result, _ = fetch(s)
        self.assertEqual(len(result), 2)

    def test_406_explains_user_agent_and_tries_next(self):
        s = mock.Mock()
        s.post.side_effect = [resp(406), resp(406)]
        with self.assertRaises(OverpassError) as ctx:
            fetch(s, rounds=1)
        self.assertIn("--user-agent", str(ctx.exception))
        self.assertEqual(s.post.call_count, 2)

    def test_no_endpoints(self):
        with self.assertRaises(OverpassError):
            fetch(mock.Mock(), endpoints=())


class QueryTest(unittest.TestCase):
    def test_query_contains_both_tags_and_bbox(self):
        q = build_car_repair_query(49.84, 24.03, 8000, server_timeout=60)
        self.assertIn('nwr["shop"="car_repair"]', q)
        self.assertIn('nwr["craft"="car_repair"]', q)
        self.assertIn("[timeout:60]", q)
        self.assertIn("[bbox:", q)
        self.assertIn("out center meta", q)


if __name__ == "__main__":
    unittest.main()
