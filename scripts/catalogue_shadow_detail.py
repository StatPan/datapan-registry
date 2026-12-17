"""Bounded, credential-free live detail reads for the catalogue shadow."""

import importlib
import hashlib
import http.client
import json
import math
import socket
import ssl
import time
from collections import Counter, deque
import datetime as dt
import re
import signal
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


LINK_INVALID = "link_identity_or_url_invalid"
LINK_UNKNOWN_HOST = "link_host_not_registered"
LINK_HOLD_SUBREASONS = {
    LINK_INVALID: {"invalid_template", "invalid_resolver", "invalid_url", "invalid_echo", "other_invalid"},
    LINK_UNKNOWN_HOST: {"unregistered_host"},
}
_RESOLVER_SUBREASONS = {
    "link_resolver_response_size_invalid": "invalid_resolver",
    "link_resolver_json_duplicate_key": "invalid_resolver",
    "link_resolver_json_invalid": "invalid_resolver",
    "link_resolver_shape_invalid": "invalid_resolver",
    "link_resolver_status_or_shape_invalid": "invalid_resolver",
    "link_resolver_dataset_echo_mismatch": "invalid_echo",
    "link_resolver_detail_echo_mismatch": "invalid_echo",
    "link_resolver_url_invalid": "invalid_url",
    "link_resolver_url_unsafe": "invalid_url",
}
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def link_hold_diagnostic(reason, value):
    """Copy only the fixed vocabulary and digests, including on checkpoint replay."""
    if not isinstance(value, dict):
        return None
    subreason = value.get("subreason")
    if not isinstance(subreason, str) or subreason not in LINK_HOLD_SUBREASONS.get(reason, ()):
        return None
    diagnostic = {"subreason": subreason}
    if reason == LINK_UNKNOWN_HOST:
        for key in ("hostname_sha256", "resolver_sha256"):
            digest = value.get(key)
            if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
                diagnostic[key] = digest
    return diagnostic


class LinkHold(Unverified):
    """An existing LINK hold reason with optional diagnostic-only evidence."""

    def __init__(self, reason, subreason, **digests):
        super().__init__(reason)
        self.diagnostic = link_hold_diagnostic(reason, {"subreason": subreason, **digests})


def hostname_fingerprint(hostname):
    """Hash only a normalized ASCII DNS-style host, not arbitrary authority text."""
    if not hostname or not hostname.isascii():
        return None
    host = hostname.lower().removesuffix(".")
    if len(host) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in host.split(".")):
        return hashlib.sha256(host.encode("ascii")).hexdigest()
    return None


class Transient(Unverified):
    """A retryable transport or upstream availability failure."""


def classify_transport_error(exc):
    """Map socket/HTTP transport exceptions into a closed observability vocabulary."""
    current = exc
    while isinstance(current, urllib.error.URLError) and current.reason is not None:
        current = current.reason
    if isinstance(current, (TimeoutError, socket.timeout)):
        return "detail_transport_timeout"
    if isinstance(current, http.client.RemoteDisconnected):
        return "detail_transport_remote_disconnected"
    if isinstance(current, ssl.SSLError):
        return "detail_transport_tls_error"
    if isinstance(current, socket.gaierror):
        return "detail_transport_dns_error"
    if isinstance(current, (ConnectionResetError, ConnectionRefusedError, BrokenPipeError, ConnectionAbortedError)):
        return "detail_transport_connection_error"
    if isinstance(current, http.client.HTTPException):
        return "detail_transport_http_protocol_error"
    return "detail_transport_failed"


class Throttled(OutOfBudget):
    """Stop this invocation without spending the remaining request budget."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Redirects would issue another, unaccounted physical request.
        return None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def read_once(url, limit):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "CatalogueReconcile/1.0",
            "Accept-Encoding": "identity",
            "Connection": "close",
        },
    )
    try:
        response = OPENER.open(request, timeout=12)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        resolver_response = response.code == 200 and "/tcs/dss/selectApiLinkUrl.do?" in url
        if resolver_response:
            # The fixed portal route serves its JSON object as text/html.
            # The caller still requires bounded, strict JSON and matching IDs.
            if (response.headers.get_content_type() not in {"application/json", "text/html"}
                    or response.headers.get("Content-Encoding", "identity").lower() not in {"", "identity"}):
                raise Unverified("link_invalid_response_headers")
        body = response.read(limit + 1)
        if len(body) > limit and limit != 1024:
            raise Unverified("detail_response_too_large")
        # The resolver validates strict UTF-8 and hashes the exact response bytes.
        body = body[:limit] if resolver_response else body[:limit].decode("utf-8", errors="replace")
        return response.code, body, response.headers.get("Retry-After")


def retry_after_seconds(value):
    if value:
        try:
            return max(0, int(value)) if value.isascii() and value.isdecimal() else max(
                0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            pass
    return 0


class Budget:
    def __init__(self, maximum, debit, read=read_once, *, clock=time.monotonic, sleep=time.sleep, deadline=None):
        self.maximum, self.debit, self.read = maximum, debit, read
        self.clock, self.sleep = clock, sleep
        self.next_request = {}
        self.throttled = False
        self.used = 0
        self.deadline = deadline
        self.throttles = 0
        self.stop_reason = None
        self.failures = deque(maxlen=20)
        self.transport_error_counts = Counter()
        self.last_transport_error = None

    def remaining_portal_slots(self):
        """Optimistic paced request starts, not a request-count limiter."""
        if self.throttled:
            return 0
        if self.deadline is None:
            return None
        earliest = max(self.clock(), self.next_request.get(urllib.parse.urlsplit(PORTAL).hostname, 0))
        return max(0, math.ceil(self.deadline - earliest))

    def check_time(self, delay=0):
        if self.deadline is not None and self.clock() + delay >= self.deadline:
            self.stop_reason = "wall_time"
            raise OutOfBudget

    def send(self, url, limit):
        if self.deadline is None or self.read is not read_once:
            return self.read(url, limit)

        def expire(_signum, _frame):
            self.stop_reason = "wall_time"
            raise OutOfBudget

        handler = signal.signal(signal.SIGALRM, expire)
        try:
            signal.setitimer(signal.ITIMER_REAL, max(0.001, min(20, self.deadline - self.clock())))
            return self.read(url, limit)
        except OutOfBudget:
            if self.clock() < self.deadline - 0.01:
                self.stop_reason = None
                raise TimeoutError from None
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, handler)

    def get(self, url, limit):
        host = urllib.parse.urlsplit(url).hostname
        for attempt in range(2):
            if self.throttled:
                raise Throttled
            if self.maximum is not None and self.used >= self.maximum:
                raise OutOfBudget
            delay = self.next_request.get(host, 0) - self.clock()
            self.check_time(max(delay, 0))
            if delay > 0:
                self.sleep(delay)
            self.debit()  # Persist the accounting before the transport can send.
            self.check_time()
            self.used += 1
            self.next_request[host] = self.clock() + 1
            try:
                code, body, retry_after = self.send(url, limit)
            except (OSError, http.client.HTTPException) as exc:
                err_class = classify_transport_error(exc)
                self.last_transport_error = err_class
                self.transport_error_counts[err_class] += 1
                code, retry_after = 0, None
            failed = not code or code in {408, 425, 429} or code >= 500
            self.failures.append(failed)
            self.throttles += code == 429
            wait = max(2, retry_after_seconds(retry_after))
            if code == 429 or (retry_after and wait > 15):
                self.stop_reason = "upstream_throttled"
            elif len(self.failures) == 20 and sum(self.failures) >= 15:
                self.stop_reason = "high_failure_rate"
            if self.stop_reason:
                self.throttled = True
                raise Throttled
            if not failed:
                return code, body
            if attempt:
                raise Transient(
                    f"detail_http_{code}"
                    if code
                    else (self.last_transport_error or "detail_transport_failed")
                )
            self.next_request[host] = max(self.next_request[host], self.clock() + wait)
        raise AssertionError("unreachable")


def probe_url_allowed(url):
    if not isinstance(url, str) or not url.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        return (parts.scheme in {"https", "http"} and parts.hostname in PROBE_HOSTS
                and parts.port in {None, 80, 443} and parts.username is None
                and not parts.query and not parts.fragment)
    except ValueError:
        return False


def gateway_https(url):
    """Use HTTPS for default-port routes on the public data.go.kr gateway."""
    if probe_url_allowed(url):
        parts = urllib.parse.urlsplit(url)
        default_port = 80 if parts.scheme == "http" else 443
        if parts.hostname == "apis.data.go.kr" and parts.port in {None, default_port}:
            return parts._replace(scheme="https", netloc=parts.hostname).geturl()
    return url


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


def validate_link_url(url):
    helper = importlib.import_module("generate-batch-link-detail-registry-patches")
    try:
        return helper._validated_resolved_url(url)
    except helper.LinkDetailContractError:
        raise Unverified("link_identity_or_url_invalid") from None


def fetch_link(identity, page, budget, hosts):
    helper = importlib.import_module("generate-batch-link-detail-registry-patches")
    try:
        template = helper.extract_current_template_dataset_id(page, identity)
    except (helper.LinkDetailContractError, ValueError):
        raise LinkHold(LINK_INVALID, "invalid_template") from None

    evidence = {}
    if template is None:
        # Legacy controls are extracted only from this exact dataset page, after
        # the independent catalogue response has confirmed the requested ID.
        try:
            urls = [helper._validated_resolved_url(url) for url in helper.extract_link_detail_operation_urls(page)]
        except (helper.LinkDetailContractError, ValueError):
            raise LinkHold(LINK_INVALID, "invalid_url") from None
    else:
        try:
            status, body = budget.get(helper.CURRENT_LINK_RESOLVER_URL.format(dataset_id=identity),
                                      helper.MAX_LINK_RESOLVER_RESPONSE_BYTES)
            if status != 200:
                raise Unverified(f"link_resolver_http_{status}")
            evidence = helper.validate_link_resolver_response(
                body, identity, dt.datetime.now(dt.timezone.utc).isoformat(),
                expected_public_data_detail_pk=template.get("public_data_detail_pk"),
            )
        except helper.LinkDetailContractError as exc:
            raise LinkHold(LINK_INVALID, _RESOLVER_SUBREASONS.get(str(exc), "other_invalid")) from None
        except ValueError:
            raise LinkHold(LINK_INVALID, "other_invalid") from None
        urls = [evidence["link_url"]]
    if not urls:
        raise Unverified("link_operation_missing")
    for url in urls:
        try:
            hostname = urllib.parse.urlsplit(url).hostname
        except ValueError:
            raise LinkHold(LINK_INVALID, "invalid_url") from None
        if hostname not in hosts:
            # The digest exists only after validating the response from the bound
            # dataset route; legacy page links have no resolver evidence.
            raise LinkHold(LINK_UNKNOWN_HOST, "unregistered_host", hostname_sha256=hostname_fingerprint(hostname),
                           resolver_sha256=evidence.get("response_sha256"))
    return {"kind": "link", "urls": urls, "resolver_sha256": evidence.get("response_sha256")}


def fetch_detail(identity, kind, absence, budget, *, link_hosts=frozenset(), list_operations=()):
    if not re.fullmatch(r"[0-9]+", identity):
        raise Unverified("catalog_identity_invalid")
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
    except (ValueError, RecursionError):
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
    if kind not in {"REST", "LINK"}:
        raise Unverified("unsupported_detail_kind")
    code, page = budget.get(f"{PORTAL}/data/{identity}/openapi.do", 8 * 1024 * 1024)
    if code != 200:
        raise Unverified(f"detail_http_{code}")
    if kind == "LINK":
        return {**fetch_link(identity, page, budget, link_hosts), "catalog_sha256": catalog_digest,
                "page_sha256": hashlib.sha256(page.encode()).hexdigest()}
    try:
        service, candidates = reconciler.extract_candidate_operations(page)
    except (TypeError, ValueError, AttributeError, KeyError):
        raise Unverified("malformed_detail_operations") from None
    displayed_only = not candidates
    if displayed_only:
        service, candidates = "", displayed_operation(page)
        if candidates and len(list_operations) > 1:
            anchor = candidates[0]
            displayed = gateway_https(anchor["url"])
            base, _, _ = displayed.rpartition("/")
            urls = [gateway_https(url) for _, url in list_operations]
            if (urllib.parse.urlsplit(displayed).netloc == "apis.data.go.kr"
                    and displayed in urls and len(set(urls)) == len(urls)
                    and all(method == "GET" and probe_url_allowed(url)
                            and url.rpartition("/")[0] == base and url.rpartition("/")[2]
                            for (method, _), url in zip(list_operations, urls))):
                candidates = [anchor if url == displayed else
                              {"method": "GET", "url": url, "evidence_type": "list_same_service"} for url in urls]
    if not candidates:
        raise Unverified("no_detail_operations")
    if any(not probe_url_allowed(item["url"]) for item in candidates):
        raise Unverified("unsupported_probe_target")

    def probe(url):
        if not probe_url_allowed(url):
            raise Unverified("unsupported_probe_target")
        code, body = budget.get(url, 1024)
        if displayed_only and code == 405:
            return 404, body  # No Swagger declaration overrides a rejected GET.
        return code, body

    candidates = [{**item, "url": gateway_https(item["url"])} for item in candidates]
    verified = reconciler.verify_and_resolve_operations(service, candidates, probe)
    if len(verified) != len(candidates):
        raise Unverified("detail_operations_not_fully_verified")
    return {"kind": "rest", "operations": verified, "catalog_sha256": catalog_digest,
            "page_sha256": hashlib.sha256(page.encode()).hexdigest()}
