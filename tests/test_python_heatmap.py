import json
import threading
import unittest
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen
from wsgiref.simple_server import make_server
from wsgiref.util import setup_testing_defaults

from python_heatmap import (Cache, ORG, PARAMS, TTL, Unavailable, canonical,
                            checked_url, make_app, next_url, parse_date, snapshot)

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
        clock[0]=119
        self.assertEqual(cache.get()["state"],"UNKNOWN")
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
