#!/usr/bin/env python3
"""Collect portal.koreaconnect.kr (디지털융합플랫폼) catalog metadata and build
deterministic Zone A BYO cross-mappings to data.go.kr plus an external API index.

Design & policy invariants:
- Deterministic identity matching ONLY:
  1. Primary rule (`data_go_kr_url`): explicit `data.go.kr/data/{spec_id}/openapi.do`
     or `fileData.do` URL present in observed item metadata.
  2. Secondary rule (`unique_registry_operation_path`, optional `--registry`):
     exact normalized operation path matching ONE and ONLY ONE canonical spec_id
     in `data-go-kr.registry.json`. Ambiguous paths stay unmapped.
  - NEVER infers equivalence from title, organization, or description similarity.
- Strict ToS & Zone A/B separation:
  - `portal.koreaconnect.kr` 2026-06-18 ToS Art. 15(1)-(2), Art. 16(2), Art. 17
    prohibit third-party ID/key sharing and unapproved commercial redistribution
    or proxying of platform services. Every koreaconnect gateway route is
    therefore strictly tagged `zone_policy: "zone_a_byo_only"` and
    `gateway_distribution_policy: "byo_local_only"`.
  - Underlying source license (`upstream_license_policy`) is classified
    separately (e.g. BC Card `lic="05"` -> `byo_local_only`, KOGL 2/4 ->
    `byo_local_only`, unknown -> `manual_review`).
- Fail-closed refresh: a list gap, deadline, or detail fetch failure rate above
  20% aborts live publication; missing license terms alone are not fetch failures.
  Offline replay retains the `--max-error-rate` guard.
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from typing import Any, Iterator

EXTERNAL_CATALOG_SCHEMA_VERSION = "datapan.koreaconnect-external-catalog.v1"
PROVIDER_ID = "portal.koreaconnect.kr"
PORTAL_LIST_ENDPOINT = "https://portal.koreaconnect.kr/market/mk/getDigitalList"
PORTAL_DETAIL_BASE = "https://portal.koreaconnect.kr/market/mk/getMkApiDetail"
PORTAL_DETAIL_METADATA_ENDPOINT = "https://portal.koreaconnect.kr/market/cm/getApiCall"
FALLBACK_ID_KEYS = ("id", "drsId", "apiId", "mktId", "opId", "seq", "sn")
PORTAL_USER_AGENT = "PublicCatalogCollector/1.0"
DETAIL_FAILURE_LIMIT = 0.20
DEFAULT_RUN_DEADLINE_SEC = 7200.0
MIN_REQUEST_INTERVAL_SEC = 0.25
MAX_REQUEST_ATTEMPTS = 3
MAX_LIVE_ROWS = 10000
TOS_BOUNDARY_CODE = "koreaconnect_tos_2026_06_18_art_15_16_17_byo_only"
TOS_BOUNDARY_NOTE = (
    "portal.koreaconnect.kr 2026-06-18 ToS Art. 15(1)-(2), Art. 16(2), and Art. 17 "
    "prohibit sharing user credentials/keys and commercially proxying or redistributing "
    "platform services. All koreaconnect gateway routes are strictly Zone A (BYO) only."
)

DATA_GO_KR_SPEC_URL_RE = re.compile(
    r"https?://(?:www\.)?data\.go\.kr/data/([0-9]{4,12})/(?:openapi|fileData)\.do",
    re.IGNORECASE,
)
KOREACONNECT_GATEWAY_PREFIX_RE = re.compile(r"^/01/1/[^/]+(?P<tail>/.*)$")

URL_CANDIDATE_KEYS: tuple[str, ...] = (
    "portal_url",
    "portalUrl",
    "srcUrl",
    "sourceUrl",
    "drsUrl",
    "openapiUrl",
    "apiUrl",
    "detailUrl",
    "link",
    "url",
    "extUrl",
    "origUrl",
)

ENDPOINT_CANDIDATE_KEYS: tuple[str, ...] = (
    "endpoint_url",
    "endpointUrl",
    "gwUrl",
    "gatewayUrl",
    "apiEndpoint",
    "callUrl",
    "reqUrl",
    "endpoint_path",
    "apiPath",
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_text(value: Any, *, max_len: int | None = None) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if max_len is not None and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _pick_first(item: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = item.get(key)
        if val is not None and str(val).strip():
            return _clean_text(val)
    return ""


def normalize_operation_path(raw_url_or_path: str) -> str | None:
    """Extract a canonical lowercase path (stripping koreaconnect /01/1/<id> prefix)."""
    raw = raw_url_or_path.strip()
    if not raw:
        return None
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urllib.parse.urlparse(raw)
        path = parsed.path or ""
    else:
        path = raw.split("?", 1)[0]
    path = re.sub(r"/+", "/", path).strip()
    if not path.startswith("/"):
        path = "/" + path
    gw_match = KOREACONNECT_GATEWAY_PREFIX_RE.match(path)
    if gw_match:
        path = gw_match.group("tail")
    path = path.rstrip("/").lower()
    if not path or path == "/":
        return None
    return path


def build_registry_operation_path_index(registry_specs: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Map normalized operation path -> set of data.go.kr spec_ids (for unambiguous matching)."""
    index: dict[str, set[str]] = defaultdict(set)
    for spec in registry_specs:
        if not isinstance(spec, dict):
            continue
        spec_id = str(spec.get("id") or "").strip()
        if not spec_id:
            continue
        base_url = str(spec.get("base_url") or "").strip()
        for op in spec.get("operations") or []:
            if not isinstance(op, dict):
                continue
            candidates = [
                str(op.get("url") or "").strip(),
                str(op.get("endpoint") or "").strip(),
                str(op.get("path") or "").strip(),
            ]
            if base_url and op.get("path"):
                candidates.append(base_url.rstrip("/") + "/" + str(op.get("path")).lstrip("/"))
            for cand in candidates:
                norm = normalize_operation_path(cand)
                if norm:
                    index[norm].add(spec_id)
    return index


def extract_data_go_kr_spec_id(item: dict[str, Any]) -> str | None:
    """Return data.go.kr spec_id ONLY if an explicit data.go.kr/data/{id} URL is observed."""
    for key in URL_CANDIDATE_KEYS:
        val = item.get(key)
        if not isinstance(val, str):
            continue
        match = DATA_GO_KR_SPEC_URL_RE.search(val)
        if match:
            return match.group(1)
    # Also scan nested `links` or `urls` lists if present
    for list_key in ("links", "urls"):
        vals = item.get(list_key)
        if isinstance(vals, list):
            for entry in vals:
                if isinstance(entry, str):
                    match = DATA_GO_KR_SPEC_URL_RE.search(entry)
                    if match:
                        return match.group(1)
    return None


# Numeric code and displayed terms are independent observations from the detail page.
LICENSE_TERMS = {
    "01": ("제한없음", "unrestricted", True, True, "direct_upstream_review_eligible"),
    "02": ("출처표시", "kogl_1", True, True, "direct_upstream_review_eligible"),
    "03": ("출처표시+상업적이용금지", "kogl_2", False, True, "byo_local_only"),
    "04": ("출처표시+변경금지", "kogl_3", True, False, "hosted_verbatim_only"),
    "05": ("출처표시+상업적이용금지+변경금지", "kogl_4", False, False, "byo_local_only"),
}


def classify_koreaconnect_license(raw_lic_code: Any, raw_lic_text: Any = None) -> dict[str, Any]:
    """Require both observations to agree; never infer permissions from one alone."""
    code = _clean_text(raw_lic_code)
    terms = re.sub(r"\s+", "", _clean_text(raw_lic_text))
    expected = LICENSE_TERMS.get(code)
    if expected is None or terms != expected[0]:
        return {
            "license_code": "manual_review",
            "commercial_ok": None,
            "derivative_ok": None,
            "upstream_license_policy": "manual_review",
        }
    _, license_code, commercial_ok, derivative_ok, policy = expected
    return {
        "license_code": license_code,
        "commercial_ok": commercial_ok,
        "derivative_ok": derivative_ok,
        "upstream_license_policy": policy,
    }


def _detail_url(resource_id: str) -> str:
    query = urllib.parse.urlencode({"drsTcd": "02", "drsno": resource_id})
    return f"{PORTAL_DETAIL_BASE}?{query}"


class _DetailLicenseBadge(HTMLParser):
    """Read the current resource's badge, not the page's commented license legend."""

    def __init__(self) -> None:
        super().__init__()
        self._badges: list[str] = []
        self._depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "div":
            return
        if self._depth:
            self._depth += 1
        else:
            attributes = dict(attrs)
            if attributes.get("title") == "라이선스" and attributes.get("data-tmpl") == "p-sp":
                self._depth = 1

    def handle_data(self, data: str) -> None:
        if self._depth:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._depth:
            self._depth -= 1
            if not self._depth:
                self._badges.append(_clean_text("".join(self._parts)))
                self._parts.clear()

    def displayed_text(self) -> str | None:
        if len(self._badges) == 1 and not self._depth:
            return self._badges[0] or None
        return None


class _NoPortalRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@contextmanager
def _wall_clock_timeout(seconds: float) -> Iterator[None]:
    # The CLI runs on the main thread. On POSIX, cap the entire HTTP attempt,
    # including slow-drip responses; a socket timeout alone only caps inactivity.
    if (not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread()
            or signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0)):
        yield
        return

    def expire(_signum, _frame):
        raise TimeoutError("KoreaConnect HTTP attempt exceeded its wall-clock budget")

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _read_public_response(request: urllib.request.Request, timeout_sec: float) -> str:
    try:
        with _wall_clock_timeout(timeout_sec):
            opener = urllib.request.build_opener(_NoPortalRedirects())
            with opener.open(request, timeout=timeout_sec) as response:
                return response.read().decode("utf-8")
    except HTTPException as exc:
        raise OSError("Incomplete KoreaConnect HTTP response") from exc


class _RunDeadlineExceeded(Exception):
    pass


def _retry_after_seconds(value: str | None) -> float:
    if not value:
        return 0.0
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            return 0.0
        return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0.0


class _PortalTransport:
    """Share a request budget and pacing across list, detail and retry traffic."""

    def __init__(self, timeout_sec: float, run_deadline_sec: float) -> None:
        self._timeout = timeout_sec
        self._next_request = time.monotonic()
        self._deadline = self._next_request + run_deadline_sec

    def check_deadline(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise _RunDeadlineExceeded
        return remaining

    def read(self, request: urllib.request.Request) -> str:
        for attempt in range(MAX_REQUEST_ATTEMPTS):
            remaining = self.check_deadline()
            wait = self._next_request - time.monotonic()
            if wait >= remaining:
                raise _RunDeadlineExceeded
            if wait > 0:
                time.sleep(wait)
            timeout = min(self._timeout, self.check_deadline())
            self._next_request = time.monotonic() + MIN_REQUEST_INTERVAL_SEC
            retry_after = 0.0
            try:
                text = _read_public_response(request, timeout)
            except OSError as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    status = exc.code
                    retry_after = _retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
                    exc.close()
                    if status not in {408, 429} and not 500 <= status <= 599:
                        raise
                self._next_request = max(self._next_request, time.monotonic() + max(2**attempt, retry_after))
                if attempt + 1 == MAX_REQUEST_ATTEMPTS:
                    self.check_deadline()
                    raise
            else:
                self.check_deadline()
                return text
        raise AssertionError("request attempt limit must be positive")


def _portal_drsno(row: dict[str, Any]) -> str:
    value = row.get("drsno")
    return value.strip() if isinstance(value, str) else ""


def fetch_detail_license(resource_id: str, transport: _PortalTransport) -> tuple[dict[str, Any], bool]:
    """Read the badge and the code from the same public detail view's metadata call."""
    url = _detail_url(resource_id)
    code = text = None
    fetch_failed = False
    try:
        request = urllib.request.Request(url, headers={"User-Agent": PORTAL_USER_AGENT})
        html = transport.read(request)
        # The server embeds the current resource ID for its detail metadata call.
        page_ids = set(re.findall(r'^\s*DATA\.drsno\s*=\s*"([^"\r\n]+)"\s*;', html, re.MULTILINE))
        if page_ids != {resource_id}:
            raise ValueError("Unexpected KoreaConnect detail page")
        page = _DetailLicenseBadge()
        page.feed(html)
        page.close()
        text = page.displayed_text()
    except (OSError, ValueError):
        fetch_failed = True

    request = urllib.request.Request(
        PORTAL_DETAIL_METADATA_ENDPOINT,
        data=json.dumps({"id": "030", "data": {"drsTcd": "02", "drsno": resource_id}}).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": url,
            "User-Agent": PORTAL_USER_AGENT,
        },
    )
    try:
        payload = json.loads(transport.read(request))
        resource = payload["data"]["drsBas"]
        if payload.get("rslt") != "SUCCESS" or resource["drsno"] != resource_id:
            raise ValueError("Unexpected KoreaConnect detail metadata response")
        code = _clean_text(resource.get("drsLicnTcd")) or None
    except (OSError, ValueError, KeyError, TypeError):
        fetch_failed = True

    return {
        "raw_code": code,
        "raw_text": text,
        "detail_url": url,
        "observed_at": _utc_now_iso() if code is not None or text is not None else None,
    }, fetch_failed


def _normalize_dev_approval(item: dict[str, Any]) -> str:
    auto_yn = _clean_text(item.get("useAplyAutoAprvYn") or item.get("autoAprvYn") or "").upper()
    if auto_yn == "Y":
        return "auto"
    if auto_yn == "N":
        return "review"
    aprv_nm = _clean_text(item.get("aprvNm") or item.get("dev_approval") or "")
    if "자동" in aprv_nm:
        return "auto"
    if "심의" in aprv_nm or "승인" in aprv_nm:
        return "review"
    return "unknown"


def _extract_item_list(payload: Any) -> tuple[list[dict[str, Any]], int | None]:
    if isinstance(payload, list):
        items = [x for x in payload if isinstance(x, dict)]
        return items, len(items)
    if not isinstance(payload, dict):
        raise ValueError("Unsupported koreaconnect input JSON structure")

    total: int | None = None
    for total_key in ("totalCount", "totCnt", "total", "total_count"):
        val = payload.get(total_key)
        if isinstance(val, int):
            total = val
            break

    for key in ("apiLst", "items", "list", "rows", "data", "result"):
        cand = payload.get(key)
        if isinstance(cand, list):
            items = [x for x in cand if isinstance(x, dict)]
            return items, total if total is not None else len(items)
        if isinstance(cand, dict):
            for nested_total in ("totalCount", "totCnt", "total"):
                if isinstance(cand.get(nested_total), int):
                    total = int(cand[nested_total])
            for nested_list in ("apiLst", "list", "items", "rows", "content"):
                if isinstance(cand.get(nested_list), list):
                    items = [x for x in cand[nested_list] if isinstance(x, dict)]
                    return items, total if total is not None else len(items)
    return [], total


def _parse_live_list_page(payload: Any, page: int, page_size: int) -> tuple[list[dict[str, Any]], int]:
    # The portal reports a global total and, separately, the count for API resources.
    rows = payload.get("apiLst") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Missing or malformed apiLst")
    counts = payload.get("rsltNocs")
    total = counts.get("02") if isinstance(counts, dict) else payload.get("total")
    if type(total) is not int or total < 0:
        raise ValueError("Missing or invalid API resource count")
    limit = payload.get("max", MAX_LIVE_ROWS)
    if type(limit) is not int or limit <= 0:
        raise ValueError("Invalid API resource window limit")
    paging = payload.get("paging")
    if paging is not None and (not isinstance(paging, dict) or str(paging.get("pageNo")) != str(page)):
        raise ValueError("Unexpected API list page")
    expected_size = min(page_size, max(0, min(total, limit, MAX_LIVE_ROWS) - (page - 1) * page_size))
    if len(rows) != expected_size:
        raise ValueError("Incomplete API list page")
    return rows, total


def fetch_live_koreaconnect_catalog(
    *,
    page_size: int = 100,
    max_pages: int = 100,
    timeout_sec: float = 20.0,
    run_deadline_sec: float = DEFAULT_RUN_DEADLINE_SEC,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch a bounded window of public API resources and their license evidence."""
    transport = _PortalTransport(timeout_sec, run_deadline_sec)
    all_items: list[dict[str, Any]] = []
    seen_drsnos: set[str] = set()
    total_reported: int | None = None
    pages_attempted = pages_failed = 0
    detail_attempted = detail_failed = 0
    abort_reason = None

    for page_idx in range(1, max_pages + 1):
        pages_attempted += 1
        boundary = "----DatapanKoreaconnectBoundary7MA4YWxkTrZu0gW"
        query_obj = {
            "pageNo": page_idx,
            "pageSz": page_size,
            "drsTcd": "02",
            "srchKywd": "",
            "srchOprtr": "AND",
            "popScd": [],
            "siteScd": "U",
        }
        body_bytes = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="data"\r\n'
            "\r\n"
            f"{json.dumps(query_obj, ensure_ascii=False)}\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")

        req = urllib.request.Request(
            PORTAL_LIST_ENDPOINT,
            data=body_bytes,
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://portal.koreaconnect.kr/market/mk/getMkDigitStore",
                "User-Agent": PORTAL_USER_AGENT,
            },
        )
        try:
            payload = json.loads(transport.read(req))
            page_items, page_total = _parse_live_list_page(payload, page_idx, page_size)
            page_ids = [resource_id for row in page_items if (resource_id := _portal_drsno(row))]
            if len(page_ids) != len(set(page_ids)) or seen_drsnos.intersection(page_ids):
                raise ValueError("Overlapping API list pages")
        except _RunDeadlineExceeded:
            abort_reason = "run_deadline"
            break
        except (OSError, ValueError):
            pages_failed += 1
            abort_reason = "list_page_gap"
            break

        seen_drsnos.update(page_ids)
        for row in page_items:
            # Never trust a list license field, even if a future response includes one.
            row.pop("detail_license", None)
        all_items.extend(page_items)
        total_reported = page_total
        if len(page_items) < page_size or len(all_items) >= min(page_total, payload.get("max", MAX_LIVE_ROWS), MAX_LIVE_ROWS):
            break

    if abort_reason is None:
        try:
            for row in all_items:
                if resource_id := _portal_drsno(row):
                    detail_attempted += 1
                    evidence, failed = fetch_detail_license(resource_id, transport)
                    row["detail_license"] = evidence
                    detail_failed += failed
                    # Stop as soon as the final failure rate cannot recover below the limit.
                    if detail_failed / len(seen_drsnos) > DETAIL_FAILURE_LIMIT:
                        abort_reason = "detail_outage"
                        break
            transport.check_deadline()
        except _RunDeadlineExceeded:
            abort_reason = "run_deadline"

    fetch_meta = {
        "mode": "live_public_getDigitalList",
        "pages_attempted": pages_attempted,
        "pages_failed": pages_failed,
        "error_rate": pages_failed / pages_attempted if pages_attempted else 0.0,
        "detail_attempted": detail_attempted,
        "detail_failed": detail_failed,
        "detail_eligible": len(seen_drsnos),
        "detail_failure_limit": DETAIL_FAILURE_LIMIT,
        "abort_reason": abort_reason,
        "total_reported": total_reported,
        "fetched_count": len(all_items),
        "window_truncated": bool(total_reported is not None and total_reported > len(all_items)),
    }
    return all_items, fetch_meta


def build_koreaconnect_outputs(
    items: list[dict[str, Any]],
    *,
    registry_path_index: dict[str, set[str]] | None = None,
    generated_at: str | None = None,
    fetch_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Split observed koreaconnect OpenAPI items into deterministic data.go.kr extra_routes
    and a source-qualified external/non-data.go.kr catalog.

    Offline replay may carry detail_license (raw_code, raw_text, detail_url,
    observed_at) collected from the detail view. List-level terms are ignored.
    """
    ts = generated_at or _utc_now_iso()
    path_index = registry_path_index or {}

    extra_routes_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_route_keys: set[tuple[str, str]] = set()
    external_datasets: list[dict[str, Any]] = []
    seen_external_ids: set[str] = set()

    stats = Counter()
    provider_counts = Counter()
    portal_ids = {_portal_drsno(row) for row in items if isinstance(row, dict)}

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        stats["total_items_processed"] += 1

        resource_id = _portal_drsno(item)
        kc_id = resource_id or _pick_first(item, FALLBACK_ID_KEYS) or f"row-{idx + 1}"
        if not resource_id and kc_id in portal_ids:
            kc_id = f"fallback:{idx + 1}:{kc_id}"
        title = _pick_first(item, ("title", "drsNm", "apiNm", "svcNm", "name")) or kc_id
        description = _clean_text(
            _pick_first(item, ("description", "drsExpln", "drsDc", "apiDc", "desc", "summary")),
            max_len=280,
        )
        source_channel = _pick_first(item, ("drsPvsnInstNm", "provdInsttNm", "source_channel", "providerNm", "pltfomNm", "orgNm")) or "미표기"
        organization = _pick_first(item, ("organization", "drsPvsnInstNm", "insttNm", "orgNm", "provdInsttNm")) or None
        category = _pick_first(item, ("category", "drcsNm", "ctgryNm", "clNm", "realmNm")) or None
        endpoint_raw = _pick_first(item, ENDPOINT_CANDIDATE_KEYS)
        portal_detail_url = _detail_url(resource_id) if resource_id else None
        dev_approval = _normalize_dev_approval(item)
        detail = item.get("detail_license")
        if not resource_id or not isinstance(detail, dict) or detail.get("detail_url") != portal_detail_url:
            detail = {}
        raw_code = _clean_text(detail.get("raw_code")) or None
        raw_text = _clean_text(detail.get("raw_text")) or None
        observed_license = {
            "raw_code": raw_code,
            "raw_text": raw_text,
            "detail_url": portal_detail_url,
            "observed_at": _clean_text(detail.get("observed_at")) or None,
            **classify_koreaconnect_license(raw_code, raw_text),
        }
        gateway_policy = {
            "zone_policy": "zone_a_byo_only",
            "gateway_distribution_policy": "byo_local_only",
            "available_zones": ["zone_a_byo"],
        }

        # Deterministic Rule 1: explicit data.go.kr/data/{spec_id}/openapi.do URL
        matched_spec_id = extract_data_go_kr_spec_id(item)
        match_rule: str | None = None
        if matched_spec_id:
            match_rule = "data_go_kr_url"
            stats["matched_by_data_go_kr_url"] += 1
        elif endpoint_raw and path_index:
            # Deterministic Rule 2: unique normalized operation path in canonical registry
            norm_path = normalize_operation_path(endpoint_raw)
            if norm_path and norm_path in path_index:
                candidates = path_index[norm_path]
                if len(candidates) == 1:
                    matched_spec_id = next(iter(candidates))
                    match_rule = "unique_registry_operation_path"
                    stats["matched_by_unique_operation_path"] += 1
                else:
                    stats["ambiguous_path_unmapped"] += 1

        if matched_spec_id and match_rule:
            dedupe_key = (matched_spec_id, kc_id)
            if dedupe_key not in seen_route_keys:
                seen_route_keys.add(dedupe_key)
                route_entry: dict[str, Any] = {
                    "provider": PROVIDER_ID,
                    "access_mode": "byo_gateway",
                    "auth_model": "single_header_key_per_operation_approval",
                    "header_name": "api_user_key_id",
                    "portal_url": portal_detail_url,
                    "dev_approval": dev_approval,
                    **gateway_policy,
                    "observed_license": observed_license,
                    "match_rule": match_rule,
                    "koreaconnect_id": kc_id,
                    "tos_boundary": TOS_BOUNDARY_CODE,
                }
                if endpoint_raw:
                    route_entry["gateway_endpoint"] = endpoint_raw
                extra_routes_map[matched_spec_id].append(route_entry)
                stats["extra_routes_emitted"] += 1
            continue

        # Otherwise keep strictly source-qualified as a koreaconnect external/unmapped entry.
        # Do NOT guess a data.go.kr spec_id from title or organization similarity.
        is_data_go_kr_channel = "공공데이터포털" in source_channel
        if is_data_go_kr_channel:
            stats["data_go_kr_channel_unmapped"] += 1

        qualified_id = f"koreaconnect:{kc_id}"
        if qualified_id in seen_external_ids:
            continue
        seen_external_ids.add(qualified_id)
        provider_counts[source_channel] += 1

        external_datasets.append(
            {
                "id": qualified_id,
                "koreaconnect_id": kc_id,
                "provider": PROVIDER_ID,
                "source_channel": source_channel,
                "is_data_go_kr_channel_unmapped": is_data_go_kr_channel,
                "title": title,
                "description": description,
                "organization": organization,
                "category": category,
                "gateway_endpoint": endpoint_raw or None,
                "portal_url": portal_detail_url,
                "dev_approval": dev_approval,
                **gateway_policy,
                "tos_boundary": TOS_BOUNDARY_CODE,
                "observed_license": observed_license,
                "routes": [
                    {
                        "provider": PROVIDER_ID,
                        "access_mode": "byo_gateway",
                        "auth_model": "single_header_key_per_operation_approval",
                        "header_name": "api_user_key_id",
                        "portal_url": portal_detail_url,
                        "dev_approval": dev_approval,
                        **gateway_policy,
                        "tos_boundary": TOS_BOUNDARY_CODE,
                    }
                ],
            }
        )

    # Deterministic sorting for reproducible diffs and CI
    sorted_extra_routes: dict[str, list[dict[str, Any]]] = {}
    for spec_id in sorted(extra_routes_map.keys()):
        sorted_extra_routes[spec_id] = sorted(
            extra_routes_map[spec_id],
            key=lambda r: (r["provider"], r["koreaconnect_id"]),
        )

    external_datasets.sort(key=lambda row: (row["source_channel"], row["id"]))

    external_catalog: dict[str, Any] = {
        "schema_version": EXTERNAL_CATALOG_SCHEMA_VERSION,
        "generated_at": ts,
        "provider": PROVIDER_ID,
        "tos_boundary_code": TOS_BOUNDARY_CODE,
        "tos_boundary_note": TOS_BOUNDARY_NOTE,
        "fetch_metadata": fetch_meta or {"mode": "offline_input", "error_rate": 0.0, "window_truncated": False},
        "summary": {
            "total_items_processed": stats["total_items_processed"],
            "matched_data_go_kr_specs": len(sorted_extra_routes),
            "extra_routes_emitted": stats["extra_routes_emitted"],
            "matched_by_data_go_kr_url": stats["matched_by_data_go_kr_url"],
            "matched_by_unique_operation_path": stats["matched_by_unique_operation_path"],
            "ambiguous_path_unmapped": stats["ambiguous_path_unmapped"],
            "data_go_kr_channel_unmapped": stats["data_go_kr_channel_unmapped"],
            "external_catalog_count": len(external_datasets),
            "by_source_channel": dict(sorted(provider_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        },
        "datasets": external_datasets,
    }
    return sorted_extra_routes, external_catalog


def _write_json(path: pathlib.Path, data: Any, *, compact: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if compact:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    else:
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    path.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect koreaconnect catalog & build deterministic data.go.kr extra_routes + external catalog."
    )
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument(
        "--input",
        type=pathlib.Path,
        help="Offline JSON list dump; optional per-item detail_license for deterministic replay.",
    )
    source_group.add_argument(
        "--live",
        action="store_true",
        help="Fetch public OpenAPI catalog pages from portal.koreaconnect.kr/market/mk/getDigitalList.",
    )
    parser.add_argument(
        "--registry",
        type=pathlib.Path,
        default=None,
        help="Optional materialized data-go-kr.registry.json for unique operation-path matching.",
    )
    parser.add_argument(
        "--output-extra-routes",
        required=True,
        type=pathlib.Path,
        help="Output path for spec_id -> [koreaconnect route] JSON (consumable by build-public-catalog-index.py).",
    )
    parser.add_argument(
        "--output-external-catalog",
        required=True,
        type=pathlib.Path,
        help="Output path for datapan.koreaconnect-external-catalog.v1 JSON.",
    )
    parser.add_argument("--previous-extra-routes", type=pathlib.Path, default=None)
    parser.add_argument("--previous-external-catalog", type=pathlib.Path, default=None)
    parser.add_argument("--max-error-rate", type=float, default=0.05,
                        help="Offline replay error threshold; live list gaps always abort.")
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--max-pages", type=int, default=100)
    parser.add_argument("--run-deadline-sec", type=float, default=DEFAULT_RUN_DEADLINE_SEC,
                        help="Overall network collection budget in seconds (default: 7200).")
    parser.add_argument("--generated-at", default=None)
    parser.add_argument("--compact", action="store_true")
    args = parser.parse_args(argv)
    if args.live and (args.page_size <= 0 or args.max_pages <= 0 or not (
        math.isfinite(args.run_deadline_sec) and args.run_deadline_sec > 0
    )):
        parser.error("live page size, max pages and run deadline must be positive and finite")

    if args.input is not None:
        raw_payload = json.loads(args.input.read_text(encoding="utf-8"))
        items, total_reported = _extract_item_list(raw_payload)
        error_rate = float(raw_payload.get("error_rate", 0.0)) if isinstance(raw_payload, dict) else 0.0
        fetch_meta = {
            "mode": "offline_input",
            "input_path": str(args.input),
            "error_rate": error_rate,
            "total_reported": total_reported,
            "fetched_count": len(items),
            "window_truncated": bool(total_reported is not None and total_reported > len(items)),
        }
    else:
        items, fetch_meta = fetch_live_koreaconnect_catalog(
            page_size=args.page_size,
            max_pages=args.max_pages,
            run_deadline_sec=args.run_deadline_sec,
        )
        error_rate = float(fetch_meta.get("error_rate", 0.0))

    abort_reason = fetch_meta.get("abort_reason")
    if not abort_reason and args.live and not items:
        abort_reason = "empty_live_fetch"
    if not abort_reason and error_rate > args.max_error_rate:
        abort_reason = "error_rate_threshold"
    if abort_reason:
        preserved = args.output_extra_routes.is_file() and args.output_external_catalog.is_file()
        if (
            args.previous_extra_routes
            and args.previous_extra_routes.is_file()
            and args.previous_external_catalog
            and args.previous_external_catalog.is_file()
        ):
            args.output_extra_routes.parent.mkdir(parents=True, exist_ok=True)
            args.output_external_catalog.parent.mkdir(parents=True, exist_ok=True)
            previous_routes = args.previous_extra_routes.read_bytes()
            previous_catalog = args.previous_external_catalog.read_bytes()
            args.output_extra_routes.write_bytes(previous_routes)
            args.output_external_catalog.write_bytes(previous_catalog)
            preserved = True
        print(
            json.dumps(
                {
                    "status": f"aborted_{abort_reason}",
                    "fetch_metadata": fetch_meta,
                    "error_rate": error_rate,
                    "max_error_rate": args.max_error_rate,
                    "fetched_count": len(items),
                    "last_good_preserved": preserved,
                },
                ensure_ascii=False,
            )
        )
        return 2

    registry_path_index: dict[str, set[str]] | None = None
    if args.registry is not None and args.registry.is_file():
        reg_raw = json.loads(args.registry.read_text(encoding="utf-8"))
        specs = reg_raw if isinstance(reg_raw, list) else (reg_raw.get("specs") or reg_raw.get("services") or [])
        registry_path_index = build_registry_operation_path_index(specs)

    extra_routes, external_catalog = build_koreaconnect_outputs(
        items,
        registry_path_index=registry_path_index,
        generated_at=args.generated_at,
        fetch_meta=fetch_meta,
    )

    _write_json(args.output_extra_routes, extra_routes, compact=args.compact)
    _write_json(args.output_external_catalog, external_catalog, compact=args.compact)

    print(
        json.dumps(
            {
                "status": "ok",
                "output_extra_routes": str(args.output_extra_routes),
                "output_external_catalog": str(args.output_external_catalog),
                **external_catalog["summary"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
