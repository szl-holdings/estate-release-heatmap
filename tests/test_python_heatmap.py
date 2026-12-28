import json
import threading
import unittest
from datetime import datetime, timezone, timedelta
from email.message import Message
from email.utils import format_datetime
from hashlib import sha256
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen
from wsgiref.simple_server import make_server
from wsgiref.util import setup_testing_defaults

from python_heatmap import (Cache, ORG, PARAMS, TTL, URL, Unavailable, canonical,
                            checked_url, collect, fetch, make_app, next_url, parse_date, retry_after_seconds, snapshot)

NOW = datetime(2026, 12, 1, 0, 15, tzinfo=timezone.utc)
BASE = "https://huggingface.co/api/models?"


def row(name, date="2026-12-01T00:10:00Z", private=False):
    return {"id": ORG + "/" + name, "private": private, "createdAt": date}


def next_page(cursor="second"):
    return '<' + BASE + urlencode({**PARAMS,"cursor":cursor}) + '>; rel="next"'


def transport(rows, header=""):
    return lambda url, timeout: (rows, header)


def request(app, path="/", method="GET", query=""):
    env = {}
    setup_testing_defaults(env)
    env.update(PATH_INFO=path, REQUEST_METHOD=method, QUERY_STRING=query)
    observed = {}

    def start(status, headers):
        observed.update(status=status, headers=dict(headers))
    observed["body"] = b"".join(app(env, start))
    return observed


class FetchDeadlineTest(unittest.TestCase):
    def test_final_blocking_read_expires_and_does_not_spawn_second_worker(self):
        # A complete JSON prefix followed by a stalled EOF read. Wait on
        # events rather than assuming that either thread is scheduled first.
        entered, release, closed = threading.Event(), threading.Event(), threading.Event()
        outcome, workers, requests = [], [], []

        class Response:
            status = 200
            headers = Message()
            headers["Content-Type"] = "application/json"

            def __enter__(self):
                return self

            def __exit__(self, *_):
                closed.set()

            def read1(self, _):
                if not workers:
                    workers.append(threading.current_thread())
                    return b'[]'
                entered.set()
                release.wait(10)
                return b''

        class Opener:
            def open(self, *_args, **_kwargs):
                requests.append(1)
                if len(requests) != 1:
                    raise AssertionError("second network request while first worker is blocked")
                return Response()

        clock = [0]
        cache = Cache(lambda: snapshot(transport([row("family-a-old")]), NOW), lambda: clock[0])
        self.assertEqual(cache.get()["state"], "OBSERVED")
        clock[0] = TTL
        cache.collector = lambda: snapshot(lambda url, _timeout: fetch(url, 1), NOW)
        app = make_app(cache)

        def caller():
            outcome.append(cache.get())

        with patch("python_heatmap.build_opener", return_value=Opener()):
            thread = threading.Thread(target=caller, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                thread.join(3)
                self.assertFalse(thread.is_alive(), "caller did not return on its deadline")
                self.assertEqual(len(outcome), 1)
                self.assertEqual(outcome[0]["state"], "UNKNOWN")
                self.assertEqual(outcome[0]["reason"], "TIME_BUDGET")
                self.assertIsNone(outcome[0]["counts"])
                self.assertEqual(request(app, "/readyz")["status"], "503 Service Unavailable")
                home = request(app)
                self.assertEqual(home["status"], "503 Service Unavailable")
                self.assertNotIn(b"family-a-old", home["body"])
                self.assertFalse(closed.is_set(), "the fixture did not stall until release")
                with self.assertRaisesRegex(Unavailable, "UPSTREAM_BUSY"):
                    fetch(URL, 1)
                self.assertEqual(requests, [1])
            finally:
                release.set()
                thread.join(3)
                for worker in workers:
                    worker.join(3)
            self.assertTrue(closed.is_set())
            self.assertTrue(all(not worker.is_alive() for worker in workers))

        # Late output cannot replace the cached failure. The slot is reusable
        # after expiry, when a new, independently complete fetch can refresh.
        self.assertIs(cache.get(), outcome[0])
        clock[0] = 2 * TTL
        with patch("python_heatmap._fetch_blocking", return_value=([], "")):
            refreshed = cache.get()
            self.assertEqual(refreshed["state"], "OBSERVED")
            self.assertEqual(refreshed["counts"]["observed"], 0)
            self.assertEqual(request(app, "/readyz")["status"], "200 OK")

    def test_late_final_page_is_not_a_complete_observation(self):
        clock = [10]

        def late(_url, _timeout):
            clock[0] = 12
            return [row("family-a-late")], ""

        with patch("python_heatmap.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(Unavailable, "TIME_BUDGET"):
                collect(late, 11)

    def test_expired_opener_builder_cannot_start_a_network_request(self):
        entered, release = threading.Event(), threading.Event()
        requests, workers, outcome = [], [], []

        class Opener:
            def open(self, *_args, **_kwargs):
                requests.append(1)
                raise AssertionError("expired builder started a request")

        def delayed_builder(*_args):
            workers.append(threading.current_thread())
            entered.set()
            release.wait(10)
            return Opener()

        def caller():
            try:
                outcome.append(fetch(URL, 1))
            except Unavailable as error:
                outcome.append(error.reason)

        with patch("python_heatmap.build_opener", side_effect=delayed_builder):
            thread = threading.Thread(target=caller, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(outcome, ["TIME_BUDGET"])
            finally:
                release.set()
                thread.join(3)
                for worker in workers:
                    worker.join(3)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(requests, [])

    def test_worker_preserves_http_retry_cooldown_and_closes_error_body(self):
        headers, body = Message(), BytesIO(b"")
        headers["Retry-After"] = "120"
        error = HTTPError(URL, 429, "Too Many Requests", headers, body)

        class Opener:
            def open(self, *_args, **_kwargs):
                raise error

        with patch("python_heatmap.build_opener", return_value=Opener()):
            with self.assertRaisesRegex(Unavailable, "HTTP_429") as result:
                fetch(URL, 2)
            self.assertEqual(result.exception.retry_after, 120)
            self.assertTrue(body.closed)


class RetryAfterTest(unittest.TestCase):
    def test_retry_after_delta_and_http_date(self):
        future = format_datetime(NOW + timedelta(seconds=121), usegmt=True)
        past = format_datetime(NOW - timedelta(seconds=1), usegmt=True)
        for value, expected in (("120", 120), ("0", 0), (" \t120\t ", 120),
                                ("9" * 11, 99999999999), (future, 121), (past, 0),
                                (format_datetime(NOW, usegmt=True), 0)):
            with self.subTest(value=value):
                self.assertEqual(retry_after_seconds(value, NOW), expected)
        self.assertEqual(retry_after_seconds(future, NOW + timedelta(microseconds=1)), 121)
        offset = timezone(timedelta(hours=-5))
        self.assertEqual(retry_after_seconds(future, NOW.astimezone(offset)), 121)

    def test_retry_after_obsolete_http_dates(self):
        # Legacy HTTP-date forms are GMT too, including timezone-less asctime.
        self.assertEqual(retry_after_seconds("Tuesday, 01-Dec-26 00:17:00 GMT", NOW), 120)
        self.assertEqual(retry_after_seconds("Tue Dec  1 00:17:00 2026", NOW), 120)
        target = datetime(2069, 11, 18, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("Monday, 18-Nov-69 00:00:00 GMT", NOW),
                         int((target - NOW).total_seconds()))
        past_pivot = "Thursday, 03-Dec-76 00:00:00 GMT"
        self.assertEqual(retry_after_seconds(past_pivot, NOW), 0)

    def test_malformed_retry_after_falls_back_to_ttl(self):
        for value in (None, "", "-1", "1.5", "１２", "1" * 12, " " * 129,
                      "Tue, 32 Dec 2026 00:15:00 GMT", "Tue, 01 Dec 2026 00:15:00 EST",
                      "Tue, 01 Dec 2026 00:15:00 GMT junk", "120\r\n", "120, 121"):
            with self.subTest(value=value):
                self.assertEqual(retry_after_seconds(value, NOW), TTL)

    def test_http_date_throttle_uses_monotonic_hold_and_expires_snapshot(self):
        clock, wall = [0], [NOW]
        cache = Cache(lambda: snapshot(transport([row("family-a-old")]), NOW),
                      lambda: clock[0])
        app = make_app(cache)
        self.assertEqual(request(app)["status"], "200 OK")
        self.assertEqual(request(app, "/readyz")["status"], "200 OK")
        clock[0] = TTL
        cache.collector = snapshot

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return wall[0].astimezone(tz)

        headers, body = Message(), BytesIO(b"")
        headers["Retry-After"] = format_datetime(NOW + timedelta(seconds=120), usegmt=True)
        error = HTTPError(URL, 429, "rate limited", headers, body)

        class Response:
            status = 200
            headers = Message()
            headers["Content-Type"] = "application/json"

            def __init__(self):
                self.chunks = iter([json.dumps([row("family-a-new")]).encode(), b""])

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def read1(self, _):
                return next(self.chunks)

        # Exercise the actual worker, HTTPError parser, cache, and WSGI contract.
        with patch("python_heatmap.build_opener") as opener, \
                patch("python_heatmap.datetime", FixedDatetime):
            opener.return_value.open.side_effect = [error, Response()]
            first = request(app, "/api/snapshot")
            self.assertEqual(first["status"], "503 Service Unavailable")
            evidence = json.loads(first["body"])
            self.assertEqual(evidence["state"], "UNKNOWN")
            self.assertEqual(evidence["reason"], "HTTP_429")
            self.assertIsNone(evidence["counts"])
            self.assertTrue(body.closed)
            self.assertEqual(cache.until, TTL * 2)
            self.assertEqual(cache.retry_at, TTL + 120)
            self.assertEqual(opener.return_value.open.call_count, 1)
            clock[0] = TTL * 2 - 0.001
            self.assertEqual(json.loads(request(app, "/api/snapshot")["body"])["reason"], "HTTP_429")
            clock[0] = TTL * 2
            wall[0] = NOW + timedelta(days=1)
            expired = request(app, "/api/snapshot")
            self.assertEqual(expired["status"], "503 Service Unavailable")
            self.assertEqual(json.loads(expired["body"]), {"state": "UNKNOWN", "reason": "NO_FRESH_SNAPSHOT"})
            self.assertNotIn(b"family-a-old", request(app)["body"])
            self.assertEqual(request(app, "/readyz")["status"], "503 Service Unavailable")
            clock[0] = TTL + 119.999
            wall[0] = NOW - timedelta(seconds=30)
            self.assertEqual(request(app, "/api/snapshot")["status"], "503 Service Unavailable")
            self.assertEqual(opener.return_value.open.call_count, 1)
            clock[0] = TTL + 120
            wall[0] = NOW + timedelta(days=1)
            recovered = request(app, "/api/snapshot")
            self.assertEqual(recovered["status"], "200 OK")
            self.assertEqual(json.loads(recovered["body"])["counts"]["observed"], 1)
            self.assertEqual(request(app, "/readyz")["status"], "200 OK")
            self.assertEqual(opener.return_value.open.call_count, 2)


class SnapshotTest(unittest.TestCase):
    def test_two_pages_utc_and_digest(self):
        calls = []
        def upstream(url, timeout):
            calls.append(url)
            if not parse_qs(urlsplit(url).query).get("cursor"):
                return [row("family-a-nov","2026-11-30T23:58:00Z")], next_page()
            return [row("family-a-dec","2026-11-30T19:05:00-05:00"),
                    row("family-a-offset","2026-12-01T02:10:00+02:00")], ""
        v,_ = snapshot(upstream, NOW)
        self.assertEqual(v["state"], "OBSERVED")
        self.assertEqual(v["months"][0], "2025-07")
        self.assertEqual(v["months"][-2:], ["2026-11","2026-12"])
        self.assertEqual(v["families"][0]["cells"][-2:],
                         [[ORG+"/family-a-nov"],[ORG+"/family-a-dec",ORG+"/family-a-offset"]])
        self.assertEqual(v["counts"]["observed"], 3)
        self.assertEqual(len(calls), 2)
        digest = v.pop("snapshot_sha256")
        self.assertEqual(sha256(canonical(v)).hexdigest(), digest)

    def test_all_records_are_partitioned_even_when_dates_are_unknown(self):
        rows = [row("family-a-no-date", None), row("family-a-future","2026-12-02T00:00:00Z"),
                row("family-a-malformed","2026-11-31T00:00:00Z"), row("family-a-old","2020-01-01T00:00:00Z")]
        rows += [row(f"set{i:02d}-model") for i in range(25)]
        v,_ = snapshot(transport(rows), NOW)
        self.assertEqual(v["state"],"PARTIAL_DATES")
        self.assertEqual(v["counts"], {"observed":29,"shown":24,"earlier":1,"unknown_dates":3,"other_families":1})
        self.assertEqual(v["families"][0]["family"],"SET00-MODEL")
        self.assertEqual(v["families"][-1]["family"],"SET23-MODEL")
        self.assertEqual(len(v["unknown_date_ids"]), 3)

    def test_dates_require_offset_and_valid_calendar(self):
        for value in [None, "", "2026-12-01", "2026-12-01T00:05:00",
                      "2026-11-31T00:05:00Z","2026-12-01T24:00:00Z",
                      "2026-12-01T01:01:00Z","2026-12-01T00:10:00+00:99"]:
            with self.subTest(value=value):
                self.assertIsNone(parse_date(value,NOW))
        self.assertEqual(parse_date("2026-12-01T02:10:00+02:00",NOW).hour,0)
        with self.assertRaisesRegex(ValueError,"offset"):
            snapshot(transport([]), NOW.replace(tzinfo=None))

    def test_empty_complete_listing_has_zero_observed(self):
        v,_ = snapshot(transport([]), NOW)
        self.assertEqual(v["state"],"OBSERVED")
        self.assertEqual(v["counts"]["observed"],0)
        self.assertEqual(v["families"],[])

    def test_malformed_identifiers_and_duplicate_records_are_held(self):
        for rows in [[row("a"),row("a")],[row("a",private=True)],[None],
                     [{"id":"other/repo","private":False}],
                     [{"id":ORG+"/a\n","private":False}],
                     [{"id":ORG+"/a","modelId":ORG+"/b","private":False}]]:
            with self.subTest(rows=rows):
                v,_=snapshot(transport(rows), NOW)
                self.assertEqual(v["state"],"UNKNOWN")
                self.assertIsNone(v["counts"])
                self.assertEqual(v["families"],[])

    def test_pagination_resists_scope_and_repetition_without_partial_render(self):
        valid = next_page()
        for header in [valid.replace("full=true","full=false"),
                       valid.replace("huggingface.co", "example.invalid"),
                       valid.replace("cursor=second","cursor="),
                       valid.replace("cursor=second","cursor=second&cursor=other"),
                       valid.replace("/api/models","/api/spaces"), '<unrecognized>; rel="prev"']:
            with self.subTest(header=header):
                v,_ = snapshot(transport([row("a")], header), NOW)
                self.assertEqual(v["state"], "UNKNOWN")
                self.assertIsNone(v["counts"])
        def loop(url, timeout):
            return [row("b" if "cursor=" in url else "a")], valid
        v,_=snapshot(loop,NOW)
        self.assertEqual(v["reason"],"PAGINATION_LOOP")
        v,_=snapshot(transport([],valid),NOW)
        self.assertEqual(v["reason"],"EMPTY_PAGE_WITH_CURSOR")

    def test_page_cap_and_page_size_hold(self):
        calls=0
        def endless(url, timeout):
            nonlocal calls
            calls += 1
            return [row(str(calls))], next_page(str(calls))
        v,_=snapshot(endless,NOW)
        self.assertEqual(v["reason"],"PAGE_CAP")
        self.assertEqual(calls,20)
        v,_=snapshot(transport([row(str(i)) for i in range(101)]),NOW)
        self.assertEqual(v["reason"],"INVALID_PAGE")

    def test_upstream_stop_and_retry_cooldown(self):
        clock=[0]
        calls=[]
        def stopped(url, timeout):
            calls.append(url)
            raise Unavailable("HTTP_429",120)
        cache=Cache(lambda: snapshot(stopped,NOW),lambda:clock[0])
        self.assertEqual(cache.get()["reason"],"HTTP_429")
        clock[0]=59.999
        self.assertEqual(cache.get()["state"],"UNKNOWN")
        clock[0]=60
        self.assertIsNone(cache.get())
        clock[0]=119
        self.assertIsNone(cache.get())
        self.assertEqual(len(calls),1)
        clock[0]=120
        self.assertIsNone(cache.get(refresh=False))
        self.assertEqual(cache.get()["state"],"UNKNOWN")
        self.assertEqual(len(calls),2)


class WsgiTest(unittest.TestCase):
    def test_server_routes_and_no_stale_success(self):
        clock=[0]
        rows=[row("family-a-one"),row("family-a-two","2026-11-30T23:59:59Z")]
        cache=Cache(lambda:snapshot(transport(rows),NOW),lambda:clock[0])
        app=make_app(cache)
        self.assertEqual(request(app,"/healthz")["status"], "200 OK")
        self.assertEqual(request(app,"/readyz")["status"], "503 Service Unavailable")
        home=request(app)
        self.assertEqual(home["status"],"200 OK")
        self.assertIn(b'aria-label="FAMILY-A 2026-12: 1 observed releases"',home["body"])
        self.assertIn(b'1</a>',home["body"])
        self.assertEqual(home["headers"]["Cache-Control"],"no-store")
        response=request(app, query="family=FAMILY-A&month=2026-12")
        self.assertIn(b'https://huggingface.co/SZLHOLDINGS/family-a-one',response["body"])
        self.assertNotIn(b'https://huggingface.co/SZLHOLDINGS/family-a-two',response["body"])
        self.assertEqual(request(app,query="family=FAMILY-A&month=2026-12&month=2026-11")["status"],"400 Bad Request")
        self.assertEqual(request(app,query="family=EMPTY&month=2026-12")["status"],"400 Bad Request")
        self.assertEqual(request(app,"/readyz")["status"],"200 OK")
        evidence=json.loads(request(app,"/api/snapshot")["body"])
        self.assertEqual(evidence["counts"]["observed"],2)
        self.assertEqual(request(app,method="POST")["headers"]["Allow"],"GET")
        self.assertEqual(request(app,"/bad-route")["status"],"404 Not Found")
        self.assertEqual(request(app,"/style.css")["status"],"200 OK")
        clock[0]=TTL
        self.assertEqual(request(app,"/readyz")["status"],"503 Service Unavailable")

    def test_partial_dates_and_unavailable_listing_return_503(self):
        app=make_app(Cache(lambda:snapshot(transport([row("no-date",None)]),NOW)))
        self.assertEqual(request(app)["status"],"503 Service Unavailable")
        self.assertIn(b'Model records with unknown dates',request(app)["body"])
        self.assertIn(b'SZLHOLDINGS/no-date',request(app)["body"])
        self.assertEqual(request(app,"/readyz")["status"],"503 Service Unavailable")
        app=make_app(Cache(lambda:snapshot(transport([None]),NOW)))
        self.assertIn(b'Listing unavailable',request(app)["body"])
        self.assertIsNone(json.loads(request(app,"/api/snapshot")["body"])["counts"])

    def test_actual_local_http_server_returns_html_and_json(self):
        app=make_app(Cache(lambda:snapshot(transport([row("family-a-one")]),NOW)))
        with make_server("127.0.0.1",0,app) as server:
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                base=f"http://127.0.0.1:{server.server_port}"
                with urlopen(base+"/?family=FAMILY-A&month=2026-12",timeout=3) as response:
                    self.assertEqual(response.status,200)
                    self.assertIn(b"https://huggingface.co/SZLHOLDINGS/family-a-one",response.read())
                with urlopen(base+"/api/snapshot",timeout=3) as response:
                    self.assertEqual(json.load(response)["counts"]["observed"],1)
            finally:
                server.shutdown()
                thread.join(timeout=2)

if __name__ == "__main__":
    unittest.main()
