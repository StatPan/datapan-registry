"""Bounded, credential-free live detail reads for the catalogue shadow."""

import importlib
import hashlib
import http.client
import json
import time
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import urllib.error
import urllib.parse
import urllib.request

reconciler = importlib.import_module("reconcile-drifted-specs")
PORTAL = "https://www.data.go.kr"
PROBE_HOSTS = {"apis.data.go.kr", "openapi.epost.go.kr"}


class OutOfBudget(Exception):
    pass


class Unverified(Exception):
    """A persistent detail/spec problem requiring review, not another fetch."""


class Transient(Unverified):
    """A retryable transport or upstream availability failure."""


class Throttled(OutOfBudget):
    """Stop this invocation without spending the remaining request budget."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Redirects would issue another, unaccounted physical request.
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def read_once(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": "CatalogueShadow/1.0"})
    try:
        response = OPENER.open(request, timeout=8)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        body = response.read(limit + 1)
        if len(body) > limit and limit != 1024:
            raise Unverified("detail_response_too_large")
        return response.code, body[:limit].decode("utf-8", errors="replace"), response.headers.get("Retry-After")


def retry_after_seconds(value):
    if value:
        try:
            return max(0, int(value)) if value.isascii() and value.isdecimal() else max(
                0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            pass
    return 0


class Budget:
    def __init__(self, maximum, debit, read=read_once, *, clock=time.monotonic, sleep=time.sleep):
        self.maximum, self.debit, self.read = maximum, debit, read
        self.clock, self.sleep = clock, sleep
        self.next_request = {}
        self.throttled = False
        self.used = 0

    def get(self, url, limit):
        host = urllib.parse.urlsplit(url).hostname
        for attempt in range(2):
            if self.throttled:
                raise Throttled
            if self.used >= self.maximum:
                raise OutOfBudget
            delay = self.next_request.get(host, 0) - self.clock()
            if delay > 0:
                self.sleep(delay)
            self.debit()  # Persist the accounting before the transport can send.
            self.used += 1
            self.next_request[host] = self.clock() + 1
            try:
                code, body, retry_after = self.read(url, limit)
            except (OSError, http.client.HTTPException):
                code, retry_after = 0, None
            if code and code not in {408, 425, 429} and code < 500:
                return code, body
            wait = max(2, retry_after_seconds(retry_after))
            if (attempt and code == 429) or wait > 15:
                self.throttled = True
                raise Throttled
            if attempt:
                raise Transient(f"detail_http_{code}" if code else "detail_transport_failed")
            self.next_request[host] = max(self.next_request[host], self.clock() + wait)
        raise AssertionError("unreachable")


def probe_url_allowed(url):
    if not isinstance(url, str):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        return (parts.scheme in {"https", "http"} and parts.hostname in PROBE_HOSTS
                and parts.port in {None, 80, 443} and parts.username is None
                and not parts.query and not parts.fragment)
    except ValueError:
        return False


class RequestAddress(HTMLParser):
    """Read the labelled request address of the displayed portal operation only."""

    def __init__(self):
        super().__init__()
        self.detail_depth = 0
        self.field = None
        self.capture = None
        self.addresses = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div" and (self.detail_depth or attrs.get("id") == "apiDetailFunctionDiv"):
            self.detail_depth += 1
        if not self.detail_depth:
            return
        if tag == "li":
            self.field = {"key": [], "value": []}
        elif self.field is not None:
            classes = attrs.get("class", "").split()
            if tag == "strong" and "key" in classes:
                self.capture = (tag, "key")
            elif tag == "div" and "value" in classes:
                self.capture = (tag, "value")

    def handle_data(self, data):
        if self.field is not None and self.capture:
            self.field[self.capture[1]].append(data)

    def handle_endtag(self, tag):
        if self.capture and tag == self.capture[0]:
            self.capture = None
        if tag == "li" and self.field is not None:
            if "".join(self.field["key"]).strip() == "요청주소":
                self.addresses.append("".join(self.field["value"]).strip())
            self.field = None
        if tag == "div" and self.detail_depth:
            self.detail_depth -= 1


def displayed_operation(page):
    parser = RequestAddress()
    parser.feed(page)
    parser.close()
    if len(parser.addresses) != 1:
        return []
    url = parser.addresses[0]
    if (not probe_url_allowed(url) or not url.startswith("https://")
            or any(char.isspace() for char in url) or not urllib.parse.urlsplit(url).path.strip("/")):
        raise Unverified("unsupported_displayed_request_address")
    # This is the displayed default GET route, not an inventory of the other tabs.
    return [{"method": "GET", "url": url, "evidence_type": "portal_request_address"}]


def fetch_detail(identity, kind, absence, budget):
    code, text = budget.get(f"{PORTAL}/catalog/{identity}/openapi.json", 1024 * 1024)
    catalog_digest = hashlib.sha256(text.encode()).hexdigest()
    if code == 200 and not text.lstrip().startswith("{") and reconciler.DELETED_MARKER in text:
        if not absence:
            raise Unverified("listed_dataset_detail_missing")
        return {"kind": "upstream_missing", "catalog_sha256": catalog_digest}
    if code != 200:
        raise Unverified(f"catalog_http_{code}")
    try:
        metadata = json.loads(text)
    except ValueError:
        raise Unverified("catalog_invalid_json") from None
    if not isinstance(metadata, dict) or metadata.get("@type") != "Dataset":
        raise Unverified("catalog_invalid_dataset")
    identifier = metadata.get("identifier")
    if identifier is None or (isinstance(identifier, str) and not identifier.strip()):
        raise Unverified("catalog_identity_missing")
    if str(identifier) != identity:
        raise Unverified("catalog_identity_conflicting")
    if absence:
        return {"kind": "upstream_present", "catalog_sha256": catalog_digest}
    if kind != "REST":
        raise Unverified("unsupported_detail_kind")
    code, page = budget.get(f"{PORTAL}/data/{identity}/openapi.do", 8 * 1024 * 1024)
    if code != 200:
        raise Unverified(f"detail_http_{code}")
    try:
        service, candidates = reconciler.extract_candidate_operations(page)
    except (TypeError, ValueError, AttributeError, KeyError):
        raise Unverified("malformed_detail_operations") from None
    if not candidates:
        service, candidates = "", displayed_operation(page)
    if not candidates:
        raise Unverified("no_detail_operations")
    if any(not probe_url_allowed(item["url"]) for item in candidates):
        raise Unverified("unsupported_probe_target")

    def probe(url):
        if not probe_url_allowed(url):
            raise Unverified("unsupported_probe_target")
        code, body = budget.get(url, 1024)
        if candidates[0].get("evidence_type") == "portal_request_address" and code == 405:
            return 404, body  # The displayed URL alone does not override a rejected GET.
        return code, body

    verified = reconciler.verify_and_resolve_operations(service, candidates, probe)
    if len(verified) != len(candidates):
        raise Unverified("detail_operations_not_fully_verified")
    return {"kind": "rest", "operations": verified, "catalog_sha256": catalog_digest,
            "page_sha256": hashlib.sha256(page.encode()).hexdigest()}
