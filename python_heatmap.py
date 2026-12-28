"""Public, read-only release heatmap for local Python WSGI verification."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html import escape
import json
import math
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

ORG = "SZLHOLDINGS"
ORIGIN = "https://huggingface.co"
PARAMS = {"author": ORG, "full": "true", "limit": "100"}
URL = ORIGIN + "/api/models?" + urlencode(PARAMS)
PAGE_SIZE = 100
MAX_PAGES = 20
MAX_BYTES = 8 * 1024 * 1024
BUDGET = 35
TTL = 60
MONTHS = 18
FAMILIES = 24
MODEL_ID = re.compile(r"SZLHOLDINGS/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})\Z")
_DAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_LONG_DAY = r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_TIME = r"[0-9]{2}:[0-9]{2}:[0-9]{2}"
HTTP_DATE = re.compile(
    rf"(?:{_DAY}, [0-9]{{2}} {_MONTH} [0-9]{{4}} {_TIME} GMT|"
    rf"{_LONG_DAY}, [0-9]{{2}}-{_MONTH}-(?P<year2>[0-9]{{2}}) {_TIME} GMT|"
    rf"(?P<asctime>{_DAY} {_MONTH} (?:[0-9]{{2}}| [0-9]) {_TIME} [0-9]{{4}}))"
)
_FETCH_SLOT = threading.Lock()


class Unavailable(Exception):
    def __init__(self, reason, retry_after=0):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def checked_url(value, require_cursor=False):
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 33 for c in value):
        raise Unavailable("INVALID_PAGINATION")
    try:
        parsed = urlsplit(value)
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise Unavailable("INVALID_PAGINATION") from None
    values = dict(pairs)
    if (parsed.scheme != "https" or parsed.netloc != "huggingface.co"
            or parsed.path != "/api/models" or parsed.fragment
            or len(values) != len(pairs) or any(values.get(k) != v for k, v in PARAMS.items())
            or set(values) - set(PARAMS) - {"cursor"}
            or (require_cursor and not values.get("cursor"))):
        raise Unavailable("INVALID_PAGINATION_SCOPE")
    # Canonical form detects loops independent of query parameter order.
    return ORIGIN + "/api/models?" + urlencode(sorted(pairs))


def unique_keys(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON key")
    return value


def reject_constant(_token):
    raise ValueError("non-finite JSON number")


def retry_after_seconds(value, now=None):
    """Convert a bounded Retry-After value to a nonnegative relative hold."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 128:
        return TTL
    value = value.strip(" \t")
    if value.isdecimal() and len(value) < 12:
        return int(value)
    match = HTTP_DATE.fullmatch(value)
    if not match:
        return TTL
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        if match.group("year2") is not None:
            # RFC 850 uses the latest matching year no more than 50 years ahead.
            # Parse using a leap year first; choose the century relative to now.
            start, end = match.span("year2")
            date = parsedate_to_datetime(value[:start] + "2000" + value[end:])
            year = current.year // 100 * 100 + int(match.group("year2"))
            tail = (date.month, date.day, date.hour, date.minute, date.second)
            upper = (current.year + 50, current.month, current.day,
                     current.hour, current.minute, current.second)
            if (year + 100, *tail) <= upper:
                year += 100
            elif (year, *tail) > upper:
                year -= 100
            date = date.replace(year=year)
        else:
            date = parsedate_to_datetime(value)
        if match.group("asctime") is not None:
            date = date.replace(tzinfo=timezone.utc)
        # Round up: never allow a fractional-second hold to expire early.
        return max(0, math.ceil((date - current).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return TTL


def fetch(url, timeout):
    """Fixed-origin GET with a caller-side elapsed-time deadline.

    urllib's socket timeout is not a total deadline (DNS and individual
    reads can run longer). An expired worker cannot publish a result or
    spawn further workers. Keep the single slot until its I/O unwinds.
    """
    url = checked_url(url)
    deadline = time.monotonic() + timeout
    if timeout <= 0:
        raise Unavailable("TIME_BUDGET")
    if not _FETCH_SLOT.acquire(blocking=False):
        raise Unavailable("UPSTREAM_BUSY")

    outcome = []

    def run():
        try:
            outcome.append((True, _fetch_blocking(url, deadline)))
        except Exception as error:
            outcome.append((False, error))
        finally:
            _FETCH_SLOT.release()

    worker = threading.Thread(target=run, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _FETCH_SLOT.release()
        raise Unavailable("TRANSPORT_OR_JSON_ERROR") from None
    worker.join(max(0, deadline - time.monotonic()))
    if worker.is_alive() or time.monotonic() >= deadline:
        raise Unavailable("TIME_BUDGET")
    if not outcome:
        raise Unavailable("TRANSPORT_OR_JSON_ERROR")
    success, value = outcome[0]
    if not success:
        raise value
    return value


def _fetch_blocking(url, deadline):
    """Run the socket operation in the single bounded worker."""
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "SZL-Release-Heatmap/1"})
    try:
        if time.monotonic() >= deadline:
            raise Unavailable("TIME_BUDGET")
        opener = build_opener(ProxyHandler(), NoRedirect())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unavailable("TIME_BUDGET")
        with opener.open(request, timeout=remaining) as response:
            if time.monotonic() >= deadline:
                raise Unavailable("TIME_BUDGET")
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise Unavailable("INVALID_HTTP_OR_MIME")
            raw = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise Unavailable("TIME_BUDGET")
                chunk = response.read1(min(65536, MAX_BYTES + 1 - len(raw)))
                if time.monotonic() >= deadline:
                    raise Unavailable("TIME_BUDGET")
                raw.extend(chunk)
                if len(raw) > MAX_BYTES:
                    raise Unavailable("BODY_LIMIT")
                if not chunk:
                    links = response.headers.get_all("Link", [])
                    return (json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys,
                                       parse_constant=reject_constant), ",".join(links))
    except HTTPError as error:
        with error:
            retry = error.headers.get("Retry-After", "")
            delay = retry_after_seconds(retry)
            raise Unavailable(f"HTTP_{error.code}", delay) from None
    except (URLError, TimeoutError, OSError, UnicodeError, ValueError, RecursionError):
        raise Unavailable("TRANSPORT_OR_JSON_ERROR") from None


def next_url(header):
    if not header:
        return None
    if not isinstance(header, str) or len(header) > 16384:
        raise Unavailable("INVALID_LINK")
    match = re.fullmatch(r'\s*<([^<>]+)>\s*;\s*rel\s*=\s*"next"\s*', header)
    if not match:
        raise Unavailable("INVALID_LINK")
    return checked_url(match[1], require_cursor=True)


def model_id(row):
    if type(row) is not dict or row.get("private") is not False:
        raise Unavailable("INVALID_PUBLIC_RECORD")
    model = row.get("id")
    alias = row.get("modelId")
    rid = model if model is not None else alias
    if (not isinstance(rid, str) or not MODEL_ID.fullmatch(rid)
            or (model is not None and alias is not None and model != alias)):
        raise Unavailable("INVALID_PUBLIC_IDENTITY")
    return rid


def collect(transport, deadline):
    url, seen_urls, rows = checked_url(URL), set(), {}
    for page in range(1, MAX_PAGES + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unavailable("TIME_BUDGET")
        if url in seen_urls:
            raise Unavailable("PAGINATION_LOOP")
        seen_urls.add(url)
        payload, header = transport(url, min(8, remaining))
        if time.monotonic() >= deadline:
            raise Unavailable("TIME_BUDGET")
        if not isinstance(payload, list) or len(payload) > PAGE_SIZE:
            raise Unavailable("INVALID_PAGE")
        for row in payload:
            rid = model_id(row)
            if rid in rows:
                raise Unavailable("DUPLICATE_ID")
            rows[rid] = row.get("createdAt")
        url = next_url(header)
        if url is None:
            if time.monotonic() >= deadline:
                raise Unavailable("TIME_BUDGET")
            return rows, page
        if not payload:
            raise Unavailable("EMPTY_PAGE_WITH_CURSOR")
    raise Unavailable("PAGE_CAP")


def parse_date(value, observed):
    if not isinstance(value, str) or len(value) > 64 or not DATE.fullmatch(value):
        return None
    if value[-1] != "Z" and (int(value[-5:-3]) > 23 or int(value[-2:]) > 59):
        return None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        return instant if instant.year >= 100 and instant <= observed else None
    except (ValueError, OverflowError):
        return None


def month_keys(now):
    month = now.year * 12 + now.month - 1
    return [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(month - MONTHS + 1, month + 1)]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def snapshot(transport=fetch, now=None):
    if now is not None and (not isinstance(now, datetime) or now.utcoffset() is None):
        raise ValueError("observation clock requires an offset")
    start = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    result = {"schema": "szl.public-release-heatmap/v1", "source": "public HF organization model listing",
              "org": ORG, "observed_from": start.isoformat(), "state": "UNKNOWN",
              "months": month_keys(start), "families": [], "counts": None}
    retry = 0
    try:
        rows, pages = collect(transport, time.monotonic() + BUDGET)
        end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if end < start:
            raise Unavailable("CLOCK_BACKWARD")
        # Observation is non-atomic. Classify against completion time while
        # preserving the same month window throughout this single response.
        result["months"] = month_keys(end)
        months = set(result["months"])
        earlier, unknown, per = 0, [], {}
        for rid, value in rows.items():
            instant = parse_date(value, end)
            if instant is None:
                unknown.append(rid)
                continue
            month = f"{instant.year:04d}-{instant.month:02d}"
            if month not in months:
                earlier += 1
                continue
            family = "-".join(rid.split("/", 1)[1].split("-")[:2]).upper()
            per.setdefault(family, {}).setdefault(month, []).append(rid)
        count = lambda name: sum(map(len, per[name].values()))
        families = sorted(per, key=lambda name: (-count(name), name))[:FAMILIES]
        shown = sum(map(count, families))
        result.update(state="PARTIAL_DATES" if unknown else "OBSERVED", pages=pages,
                      counts={"observed": len(rows), "shown": shown, "earlier": earlier,
                              "unknown_dates": len(unknown),
                              "other_families": len(rows)-shown-earlier-len(unknown)},
                      unknown_date_ids=sorted(unknown),
                      families=[{"family": name, "cells": [sorted(per[name].get(m, []))
                                                           for m in result["months"]]} for name in families])
    except Unavailable as error:
        result["reason"] = error.reason
        retry = error.retry_after
    result["observed_until"] = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    result["snapshot_sha256"] = sha256(canonical(result)).hexdigest()
    return result, retry


class Cache:
    """Keep local snapshot expiry independent from the upstream retry hold."""
    def __init__(self, collector=snapshot, clock=time.monotonic):
        self.collector, self.clock = collector, clock
        self.lock, self.value, self.until = threading.Lock(), None, 0
        self.retry_at = 0

    def get(self, refresh=True):
        now = self.clock()
        if self.value is not None and now < self.until:
            return self.value
        if not refresh or now < self.retry_at or not self.lock.acquire(blocking=False):
            return None
        try:
            now = self.clock()
            if self.value is not None and now < self.until:
                return self.value
            if now < self.retry_at:
                return None
            value, retry = self.collector()
            finished = self.clock()
            self.value = value
            self.until = finished + TTL
            self.retry_at = finished + max(TTL, retry)
            return value
        finally:
            self.lock.release()


STYLE = """body{background:#0b0f14;color:#e2e8f0;font-family:system-ui,sans-serif;max-width:1120px;margin:auto;padding:20px}a{color:#80dfff}a:focus-visible{outline:3px solid #facc15}h1{font-size:clamp(1.5rem,5vw,2.2rem)}.muted{color:#cbd5e1}.scroll{overflow-x:auto}table{border-collapse:separate;border-spacing:3px;width:100%}th,td{font-size:12px;white-space:nowrap;text-align:center}th[scope=row]{text-align:left}.count{display:block;text-align:center;background:#263d83;color:white;padding:6px;border-radius:4px}.empty{background:#162031}.stats{display:flex;flex-wrap:wrap;gap:1rem;margin:1rem 0}.stats span{display:block}.stats b{display:block;font-size:22px}caption{text-align:left;font-weight:bold;margin:0.75rem 0}li{margin:.3rem 0}"""


def render(value, selection=None):
    data = value or {"state": "UNKNOWN", "reason": "NO_FRESH_SNAPSHOT"}
    months = data.get("months", [])
    counts = data.get("counts")
    esc = lambda v: escape(str(v), quote=True)
    detail = '<p>Select a month count to list the observed models.</p>'
    heading = '<h1>SZL Estate Release Heatmap</h1><p class="muted">Public Hugging Face model listing. UTC creation month. The observation is non-atomic and does not cover private inventory.</p>'
    heading += f'<p role="status">Evidence state: {esc(data["state"])} · {esc(data.get("observed_until", "UNKNOWN"))}</p>'
    if counts is None:
        body = f'<p role="alert">Listing unavailable: {esc(data.get("reason", "UNKNOWN"))}</p>'
    else:
        labels = {"observed": "Public records", "shown": "Releases shown", "earlier": "Earlier releases",
                  "unknown_dates": "Unknown dates", "other_families": "Other families"}
        body = '<div class="stats">' + "".join(f'<span><b>{counts[k]}</b>{label}</span>' for k,label in labels.items()) + '</div>'
        if data["families"]:
            body += '<div class="scroll"><table><caption>Observed releases by UTC creation month</caption><thead><tr><th scope="col">Family</th>'
            body += "".join(f'<th scope="col">{esc(m)}</th>' for m in months) + '</tr></thead><tbody>'
            for row in data["families"]:
                f = row["family"]
                body += f'<tr><th scope="row">{esc(f)}</th>'
                for month, ids in zip(months, row["cells"]):
                    count = len(ids)
                    href = "/?" + urlencode({"family": f, "month": month}) + "#detail"
                    css = "count" if count else "count empty"
                    body += f'<td><a class="{css}" href="{esc(href)}" aria-label="{esc(f)} {month}: {count} observed releases">{count}</a></td>'
                    if selection == (f, month):
                        detail = f'<h2>{esc(f)} · {month} UTC</h2><p>{count} observed releases.</p>'
                        detail += '<ul>' + "".join(f'<li><a href="{ORIGIN}/{esc(rid)}">{esc(rid)}</a></li>' for rid in ids) + '</ul>'
                body += '</tr>'
            body += '</tbody></table></div>'
        else:
            body += '<p>No observed models with known creation dates in the window.</p>'
        if data["unknown_date_ids"]:
            body += '<details><summary>Model records with unknown dates</summary><ul>' + "".join(
                f'<li><a href="{ORIGIN}/{esc(rid)}">{esc(rid)}</a></li>' for rid in data["unknown_date_ids"]) + '</ul></details>'
    tail = f'<section id="detail">{detail}</section><p><a href="/api/snapshot">JSON snapshot</a> · Digest: {esc(data.get("snapshot_sha256", "UNKNOWN"))}</p>'
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>SZL Estate Release Heatmap</title><link rel="stylesheet" href="/style.css"></head><body><main>'
            + heading + body + tail + '</main></body></html>').encode()


def make_app(cache=None):
    source = cache or Cache()

    def app(env, start):
        path, method = env.get("PATH_INFO", ""), env.get("REQUEST_METHOD", "")
        status, mime = "200 OK", "application/json; charset=utf-8"
        if method != "GET":
            status, body = "405 Method Not Allowed", b'{"status":"METHOD_NOT_ALLOWED"}'
        elif path == "/healthz":
            body = b'{"status":"ALIVE"}'
        elif path == "/style.css":
            mime, body = "text/css; charset=utf-8", STYLE.encode()
        elif path in ("/", "/api/snapshot", "/readyz"):
            value = source.get(refresh=path != "/readyz")
            if not value or value["state"] != "OBSERVED":
                status = "503 Service Unavailable"
            if path == "/":
                query = env.get("QUERY_STRING", "")
                try:
                    if len(query) > 240:
                        raise ValueError
                    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
                    fields = dict(pairs)
                    if len(fields) != len(pairs) or (fields and set(fields) != {"family", "month"}):
                        raise ValueError
                    selection = (fields["family"], fields["month"]) if fields else None
                    if selection and (value is None or not value.get("counts") or
                                      selection[0] not in {r["family"] for r in value["families"]} or selection[1] not in value["months"]):
                        raise ValueError
                except ValueError:
                    status, selection = "400 Bad Request", None
                mime, body = "text/html; charset=utf-8", render(value, selection)
            elif path == "/readyz":
                body = canonical({"status": "READY" if status.startswith("200") else "NOT_READY"})
            else:
                body = canonical(value or {"state": "UNKNOWN", "reason": "NO_FRESH_SNAPSHOT"})
        else:
            status, body = "404 Not Found", b'{"status":"NOT_FOUND"}'
        headers = [("Content-Type", mime), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                   ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                   ("Content-Security-Policy", "default-src 'none'; style-src 'self'; base-uri 'none'; frame-ancestors 'none'")]
        if status.startswith("405"):
            headers.append(("Allow", "GET"))
        start(status, headers)
        return [body]

    return app


application = make_app()


if __name__ == "__main__":
    from wsgiref.simple_server import make_server
    # Local verification only. Production runner and TLS ingress are separate.
    with make_server("127.0.0.1", 8000, application) as server:
        server.serve_forever()
