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
- Fail-closed refresh: if fetch error rate exceeds `--max-error-rate`, existing
  `--previous-extra-routes` / `--previous-external-catalog` outputs are preserved
  verbatim (`last_good_preserved=True`).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

EXTERNAL_CATALOG_SCHEMA_VERSION = "datapan.koreaconnect-external-catalog.v1"
PROVIDER_ID = "portal.koreaconnect.kr"
PORTAL_LIST_ENDPOINT = "https://portal.koreaconnect.kr/market/mk/getDigitalList"
PORTAL_DETAIL_BASE = "https://portal.koreaconnect.kr/market/mk/getMkApiDetail"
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


def classify_koreaconnect_license(raw_lic_code: Any, raw_lic_text: Any = None) -> dict[str, Any]:
    """Fail-closed classification of observed koreaconnect `lic` code / text."""
    code = _clean_text(raw_lic_code).lower()
    text = _clean_text(raw_lic_text)
    combined = f"{code} {text}".lower()

    if code in {"05"} or "상업적이용금지" in text or "영리목적 이용금지" in text:
        return {
            "license_code": "byo_noncommercial_no_deriv" if ("변경금지" in text or code == "05") else "byo_noncommercial",
            "commercial_ok": False,
            "derivative_ok": False if ("변경금지" in text or code == "05") else None,
            "upstream_license_policy": "byo_local_only",
        }
    if code in {"02", "kogl_2"} or "제2유형" in text:
        return {
            "license_code": "kogl_2",
            "commercial_ok": False,
            "derivative_ok": True,
            "upstream_license_policy": "byo_local_only",
        }
    if code in {"04", "kogl_4"} or "제4유형" in text:
        return {
            "license_code": "kogl_4",
            "commercial_ok": False,
            "derivative_ok": False,
            "upstream_license_policy": "byo_local_only",
        }
    if code in {"03", "kogl_3"} or "제3유형" in text:
        return {
            "license_code": "kogl_3",
            "commercial_ok": True,
            "derivative_ok": False,
            "upstream_license_policy": "hosted_verbatim_only",
        }
    if code in {"01", "kogl_1"} or "제1유형" in text:
        return {
            "license_code": "kogl_1",
            "commercial_ok": True,
            "derivative_ok": True,
            "upstream_license_policy": "direct_upstream_review_eligible",
        }
    if code in {"00", "free", "unrestricted"} or "제한없음" in text or "제한 없음" in text:
        return {
            "license_code": "unrestricted",
            "commercial_ok": True,
            "derivative_ok": True,
            "upstream_license_policy": "direct_upstream_review_eligible",
        }
    if "유료" in combined or "paid" in combined:
        return {
            "license_code": "paid_or_restricted",
            "commercial_ok": None,
            "derivative_ok": None,
            "upstream_license_policy": "manual_review",
        }
    return {
        "license_code": f"unclassified:{code}" if code else "missing",
        "commercial_ok": None,
        "derivative_ok": None,
        "upstream_license_policy": "manual_review",
    }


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

    for key in ("items", "list", "rows", "data", "result"):
        cand = payload.get(key)
        if isinstance(cand, list):
            items = [x for x in cand if isinstance(x, dict)]
            return items, total if total is not None else len(items)
        if isinstance(cand, dict):
            for nested_total in ("totalCount", "totCnt", "total"):
                if isinstance(cand.get(nested_total), int):
                    total = int(cand[nested_total])
            for nested_list in ("list", "items", "rows", "content"):
                if isinstance(cand.get(nested_list), list):
                    items = [x for x in cand[nested_list] if isinstance(x, dict)]
                    return items, total if total is not None else len(items)
    return [], total


def fetch_live_koreaconnect_catalog(
    *,
    page_size: int = 100,
    max_pages: int = 100,
    timeout_sec: float = 20.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch public OpenAPI catalog pages from portal.koreaconnect.kr/market/mk/getDigitalList."""
    all_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    total_reported: int | None = None
    pages_attempted = 0
    pages_failed = 0

    for page_idx in range(1, max_pages + 1):
        pages_attempted += 1
        boundary = "----DatapanKoreaconnectBoundary7MA4YWxkTrZu0gW"
        query_obj = {
            "pageIndex": page_idx,
            "pageUnit": page_size,
            "drsSeCd": "API",
            "searchKeyword": "",
        }
        body_bytes = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="data"\r\n'
            f"Content-Type: application/json\r\n\r\n"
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
                "User-Agent": "DatapanRegistryCatalogBot/1.0 (+https://github.com/StatPan/datapan-registry)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(raw_text)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            pages_failed += 1
            continue

        page_items, page_total = _extract_item_list(payload)
        if page_total is not None and total_reported is None:
            total_reported = page_total
        if not page_items:
            break

        added = 0
        for row in page_items:
            row_id = _pick_first(row, ("id", "drsId", "apiId", "mktId", "seq", "sn")) or json.dumps(
                row, sort_keys=True, ensure_ascii=False
            )
            if row_id not in seen_keys:
                seen_keys.add(row_id)
                all_items.append(row)
                added += 1
        if added == 0 or len(page_items) < page_size:
            break
        if len(all_items) >= 10000:
            break

    fetch_meta = {
        "mode": "live_public_getDigitalList",
        "pages_attempted": pages_attempted,
        "pages_failed": pages_failed,
        "error_rate": round(pages_failed / pages_attempted, 4) if pages_attempted else 0.0,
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
    and a source-qualified external/non-data.go.kr catalog."""
    ts = generated_at or _utc_now_iso()
    path_index = registry_path_index or {}

    extra_routes_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_route_keys: set[tuple[str, str]] = set()
    external_datasets: list[dict[str, Any]] = []
    seen_external_ids: set[str] = set()

    stats = Counter()
    provider_counts = Counter()

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        stats["total_items_processed"] += 1

        kc_id = _pick_first(item, ("id", "drsId", "apiId", "mktId", "opId", "seq")) or f"row-{idx + 1}"
        title = _pick_first(item, ("title", "drsNm", "apiNm", "svcNm", "name")) or kc_id
        description = _clean_text(
            _pick_first(item, ("description", "drsDc", "apiDc", "desc", "summary")),
            max_len=280,
        )
        source_channel = _pick_first(item, ("provdInsttNm", "source_channel", "providerNm", "pltfomNm", "orgNm")) or "미표기"
        organization = _pick_first(item, ("organization", "insttNm", "orgNm", "provdInsttNm")) or None
        category = _pick_first(item, ("category", "ctgryNm", "clNm", "realmNm")) or None
        endpoint_raw = _pick_first(item, ENDPOINT_CANDIDATE_KEYS)
        portal_detail_url = (
            _pick_first(item, ("koreaconnect_detail_url", "kcDetailUrl"))
            or f"{PORTAL_DETAIL_BASE}?drsId={urllib.parse.quote(kc_id, safe='')}"
        )
        dev_approval = _normalize_dev_approval(item)
        lic_info = classify_koreaconnect_license(
            item.get("lic") or item.get("licCd") or item.get("license_code"),
            item.get("licNm") or item.get("license_raw") or item.get("useScope"),
        )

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
                    "zone_policy": "zone_a_byo_only",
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
                "gateway_distribution_policy": "byo_local_only",
                "available_zones": ["zone_a_byo"],
                "tos_boundary": TOS_BOUNDARY_CODE,
                "observed_license": {
                    "raw_code": _clean_text(item.get("lic") or item.get("licCd") or "") or None,
                    "raw_text": _clean_text(item.get("licNm") or item.get("license_raw") or "") or None,
                    **lic_info,
                },
                "routes": [
                    {
                        "provider": PROVIDER_ID,
                        "access_mode": "byo_gateway",
                        "auth_model": "single_header_key_per_operation_approval",
                        "header_name": "api_user_key_id",
                        "portal_url": portal_detail_url,
                        "dev_approval": dev_approval,
                        "zone_policy": "zone_a_byo_only",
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
        help="Offline JSON dump of koreaconnect catalog items for deterministic replay/CI.",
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
    parser.add_argument("--max-error-rate", type=float, default=0.05)
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--max-pages", type=int, default=100)
    parser.add_argument("--generated-at", default=None)
    parser.add_argument("--compact", action="store_true")
    args = parser.parse_args(argv)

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
        )
        error_rate = float(fetch_meta.get("error_rate", 0.0))

    # Fail-closed guard: preserve last-good outputs when error_rate breaches threshold or empty live fetch
    if error_rate > args.max_error_rate or (args.live and len(items) == 0):
        preserved = False
        if (
            args.previous_extra_routes
            and args.previous_extra_routes.is_file()
            and args.previous_external_catalog
            and args.previous_external_catalog.is_file()
        ):
            args.output_extra_routes.parent.mkdir(parents=True, exist_ok=True)
            args.output_external_catalog.parent.mkdir(parents=True, exist_ok=True)
            args.output_extra_routes.write_text(
                args.previous_extra_routes.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            args.output_external_catalog.write_text(
                args.previous_external_catalog.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            preserved = True
        print(
            json.dumps(
                {
                    "status": "aborted_error_rate_threshold",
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
