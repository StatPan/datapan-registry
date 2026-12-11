"""Bounded, credential-free live detail reads for the catalogue shadow."""

import importlib
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request

reconciler = importlib.import_module("reconcile-drifted-specs")
PORTAL = "https://www.data.go.kr"
PROBE_HOSTS = {"apis.data.go.kr", "openapi.epost.go.kr"}


class OutOfBudget(Exception):
    pass


class Unverified(Exception):
    pass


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
        return response.code, body[:limit].decode("utf-8", errors="replace")


class Budget:
    def __init__(self, maximum, debit, read=read_once):
        self.maximum, self.debit, self.read = maximum, debit, read
        self.used = 0

    def get(self, url, limit):
        for attempt in range(2):
            if self.used >= self.maximum:
                raise OutOfBudget
            self.debit()  # Persist the accounting before the transport can send.
            self.used += 1
            try:
                code, body = self.read(url, limit)
                if attempt or (code != 429 and code < 500):
                    return code, body
            except OSError:
                if attempt:
                    raise Unverified("detail_transport_failed") from None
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


def fetch_detail(identity, kind, absence, budget):
    code, text = budget.get(f"{PORTAL}/catalog/{identity}/openapi.json", 1024 * 1024)
    catalog_digest = hashlib.sha256(text.encode()).hexdigest()
    if code == 200 and not text.lstrip().startswith("{") and reconciler.DELETED_MARKER in text:
        return {"kind": "upstream_missing", "catalog_sha256": catalog_digest}
    if code != 200:
        raise Unverified(f"catalog_http_{code}")
    try:
        metadata = json.loads(text)
    except ValueError:
        raise Unverified("catalog_invalid_json") from None
    if not isinstance(metadata, dict) or metadata.get("@type") != "Dataset" or str(metadata.get("identifier")) != identity:
        raise Unverified("catalog_identity_mismatch")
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
        raise Unverified("no_detail_operations")
    if any(not probe_url_allowed(item["url"]) for item in candidates):
        raise Unverified("unsupported_probe_target")

    def probe(url):
        if not probe_url_allowed(url):
            raise Unverified("unsupported_probe_target")
        code, body = budget.get(url, 1024)
        # A throttle response is not route evidence for this shadow.
        return (503 if code == 429 else code), body

    verified = reconciler.verify_and_resolve_operations(service, candidates, probe)
    if len(verified) != len(candidates):
        raise Unverified("detail_operations_not_fully_verified")
    return {"kind": "rest", "operations": verified, "catalog_sha256": catalog_digest}
