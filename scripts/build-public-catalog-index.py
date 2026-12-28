#!/usr/bin/env python3
"""Build a deterministic, multi-provider public catalog index for web/SEO/GEO/CLI.

Joins canonical registry specs (data/data-go-kr.registry.json) with an observed
datapan.source-rights.v1 catalog (and optional extra provider routes such as
portal.koreaconnect.kr for Step 1B) to emit a compact public catalog index JSON.

Key design invariants:
- Fail-closed distribution_policy and explicit Zone A (BYO) vs Zone B (Hosted
  eligible) separation aligned with datapan-data source-rights guardrails.
- Extensible multi-provider routes[] per dataset so additional BYO gateways
  (e.g., portal.koreaconnect.kr) attach without breaking downstream consumers.
- Deterministic (-request_count, id) ordering so top-N slices directly serve
  SEO sitemap/SSG and GEO /llms.txt generation.
- Preserving observed upstream metadata does not relicense upstream datasets
  under Apache-2.0 (see docs/source-rights.md).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from collections import Counter
from datetime import UTC, datetime
from typing import Any

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from source_legal_clearance import (  # noqa: E402
    DEFAULT_CLEARANCE_PATH,
    UNSET as CLEARANCE_UNSET,
    canonicalize_source_id,
    classify_distribution_policy,
)

DEFAULT_CLEARANCE = DEFAULT_CLEARANCE_PATH
PUBLIC_INDEX_SCHEMA_VERSION = "datapan.public-catalog-index.v1"
RIGHTS_BOUNDARY_NOTE = (
    "Observed upstream license metadata only; does not relicense upstream "
    "datasets under Apache-2.0 or grant a sublicense. Zone A (BYO) uses "
    "user-owned upstream credentials; Zone B eligibility indicates observed "
    "commercial/derivative metadata only and requires separate qualification "
    "before hosted publication (see docs/source-rights.md)."
)
PORTAL_DETAIL_URL_TEMPLATE = "https://www.data.go.kr/data/{spec_id}/openapi.do"


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_text(value: Any, *, max_len: int | None = None) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if max_len is not None and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_approval(raw_value: Any) -> str:
    text = str(raw_value or "").strip()
    if "자동" in text:
        return "auto"
    if "심의" in text or "승인" in text:
        return "review"
    return "unknown"


def derive_distribution_policy(
    rights: dict[str, Any] | None,
    *,
    provider: str = "data.go.kr",
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
    dataset: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Fail-closed Zone A (BYO) vs Zone B (Hosted eligible) policy derivation.

    Keep incomplete observations distinct from known BYO-only rights.
    Only canonical clearance can admit a dataset to Zone B.
    """
    if not isinstance(rights, dict):
        return "manual_review", ["zone_a_byo"]
    fetch_status = str(rights.get("fetch_status") or "").strip()
    if fetch_status == "not_found":
        return "upstream_deleted", []
    license_code = str(rights.get("license_code") or "").strip().lower()
    if fetch_status != "ok" or license_code in {"", "missing", "other"} or rights.get("is_free") is not True:
        return "manual_review", ["zone_a_byo"]

    # Explicit restrictions still take precedence over incomplete evidence.
    commercial = rights.get("commercial_ok")
    third_party = rights.get("third_party_rights")
    if commercial is False or third_party is True:
        return "byo_local_only", ["zone_a_byo"]
    if commercial is not True or (third_party is not False and rights.get("derivative_ok") is not False):
        return "manual_review", ["zone_a_byo"]

    policy = classify_distribution_policy(
        provider,
        rights,
        clearance_policy=clearance_policy,
        clearance_path=clearance_path,
        now=now,
        require_fetch_ok=True,
        require_is_free=True,
        dataset=dataset,
    )
    if policy == "hosted_pack_ok":
        # Clearance is necessary, but cannot replace the catalog's observed
        # affirmative derivative permission for admission to Zone B.
        if rights.get("derivative_ok") is not True:
            return "manual_review", ["zone_a_byo"]
        return "hosted_pack_ok", ["zone_a_byo", "zone_b_hosted_eligible"]
    return "byo_local_only", ["zone_a_byo"]


def _build_primary_route(
    spec_id: str,
    api_type: str,
    raw_source: dict[str, Any],
    rights: dict[str, Any] | None,
) -> dict[str, Any]:
    upper_type = api_type.upper()
    if upper_type == "LINK":
        access_mode = "byo_external_link"
        auth_model = "external_portal_registration"
    elif upper_type == "SOAP":
        access_mode = "byo_soap"
        auth_model = "single_portal_key_per_service_approval"
    else:
        access_mode = "byo_rest"
        auth_model = "single_portal_key_per_service_approval"

    route: dict[str, Any] = {
        "provider": "data.go.kr",
        "access_mode": access_mode,
        "auth_model": auth_model,
        "portal_url": PORTAL_DETAIL_URL_TEMPLATE.format(spec_id=spec_id),
        "dev_approval": _normalize_approval(raw_source.get("is_confirmed_for_dev_nm")),
    }
    ext_url = (rights or {}).get("external_link_url")
    if ext_url:
        route["external_link_url"] = str(ext_url)
    return route


def build_public_catalog_index(
    registry_specs: list[dict[str, Any]],
    source_rights_catalog: dict[str, Any],
    *,
    extra_routes_by_spec_id: dict[str, list[dict[str, Any]]] | None = None,
    generated_at: str | None = None,
    description_max_len: int = 280,
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    rights_by_id: dict[str, dict[str, Any]] = {}
    for entry in source_rights_catalog.get("entries", []):
        if isinstance(entry, dict) and entry.get("spec_id"):
            rights_by_id[str(entry["spec_id"])] = entry

    extra_routes = extra_routes_by_spec_id or {}
    datasets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for spec in registry_specs:
        if not isinstance(spec, dict):
            continue
        spec_id = str(spec.get("id") or "").strip()
        if not spec_id or spec_id in seen_ids:
            continue
        seen_ids.add(spec_id)

        source = spec.get("source") if isinstance(spec.get("source"), dict) else {}
        raw_source = source.get("raw") if isinstance(source.get("raw"), dict) else {}
        operations = spec.get("operations") if isinstance(spec.get("operations"), list) else []

        # Fallback to first operation's source.raw when top-level raw is absent
        if not raw_source and operations and isinstance(operations[0], dict):
            op_src = operations[0].get("source")
            if isinstance(op_src, dict) and isinstance(op_src.get("raw"), dict):
                raw_source = op_src["raw"]

        api_type = _clean_text(raw_source.get("api_type") or "REST").upper()
        data_format = _clean_text(raw_source.get("data_format") or "") or None
        request_count = _safe_int(raw_source.get("request_cnt"), default=0)
        updated_at = _clean_text(raw_source.get("updated_at") or "") or None

        raw_keywords = spec.get("source_keywords")
        if isinstance(raw_keywords, list):
            keywords = [_clean_text(k) for k in raw_keywords if _clean_text(k)][:8]
        elif isinstance(raw_keywords, str):
            keywords = [_clean_text(k) for k in raw_keywords.split(",") if _clean_text(k)][:8]
        else:
            keywords = []

        op_names: list[str] = []
        for op in operations:
            if isinstance(op, dict):
                name = _clean_text(op.get("name") or "")
                if name and name not in op_names:
                    op_names.append(name)
            if len(op_names) >= 10:
                break

        rights = rights_by_id.get(spec_id)
        raw_provider = str(spec.get("provider") or "").strip()
        raw_source_id = str(spec.get("source_id") or "").strip()
        if (
            raw_source_id
            and raw_provider
            and canonicalize_source_id(raw_source_id) != canonicalize_source_id(raw_provider)
        ):
            source_ref = ""
        else:
            source_ref = raw_source_id or raw_provider or "data.go.kr"
        policy, zones = derive_distribution_policy(
            rights,
            provider=source_ref,
            clearance_policy=clearance_policy,
            clearance_path=clearance_path,
            now=now,
            dataset=spec,
        )

        rights_summary: dict[str, Any] = {
            "fetch_status": (rights or {}).get("fetch_status", "unobserved"),
            "license_code": (rights or {}).get("license_code", "missing"),
            "license_raw": (rights or {}).get("license_raw") or None,
            "license_url": (rights or {}).get("license_url") or None,
            "commercial_ok": (rights or {}).get("commercial_ok"),
            "derivative_ok": (rights or {}).get("derivative_ok"),
            "third_party_rights": (rights or {}).get("third_party_rights"),
            "is_free": (rights or {}).get("is_free"),
            "update_cycle": (rights or {}).get("update_cycle"),
            "modified_at": (rights or {}).get("modified_at") or updated_at,
            "observed_at": (rights or {}).get("observed_at"),
        }

        routes = [_build_primary_route(spec_id, api_type, raw_source, rights)]
        for extra in extra_routes.get(spec_id, []):
            if isinstance(extra, dict):
                routes.append(extra)

        datasets.append(
            {
                "id": spec_id,
                "provider": str(spec.get("provider") or "data.go.kr"),
                "title": _clean_text(spec.get("title") or raw_source.get("list_title") or spec_id),
                "description": _clean_text(spec.get("description") or raw_source.get("desc") or "", max_len=description_max_len),
                "organization": _clean_text(spec.get("organization") or raw_source.get("org_nm") or "") or None,
                "category": _clean_text(spec.get("source_category") or raw_source.get("new_category_nm") or "") or None,
                "keywords": keywords,
                "api_type": api_type,
                "data_format": data_format,
                "request_count": request_count,
                "operation_count": len(operations),
                "operation_names": op_names,
                "updated_at": updated_at,
                "distribution_policy": policy,
                "available_zones": zones,
                "rights": rights_summary,
                "routes": routes,
            }
        )

    # Highest-demand first for SEO/sitemap/GEO top-N slicing; tie-break by id.
    datasets.sort(key=lambda row: (-row["request_count"], row["id"]))

    policy_counts = Counter(row["distribution_policy"] for row in datasets)
    api_type_counts = Counter(row["api_type"] for row in datasets)
    category_counts = Counter(row["category"] or "uncategorized" for row in datasets)
    live_count = sum(1 for row in datasets if row["distribution_policy"] != "upstream_deleted")
    deleted_count = policy_counts.get("upstream_deleted", 0)
    zone_b_eligible = sum(1 for row in datasets if "zone_b_hosted_eligible" in row["available_zones"])
    byo_only = policy_counts.get("byo_local_only", 0)

    return {
        "schema_version": PUBLIC_INDEX_SCHEMA_VERSION,
        "generated_at": generated_at or _utc_now_iso(),
        "source_rights_generated_at": source_rights_catalog.get("generated_at"),
        "rights_boundary_note": RIGHTS_BOUNDARY_NOTE,
        "summary": {
            "total_datasets": len(datasets),
            "live_datasets": live_count,
            "deleted_404": deleted_count,
            "zone_b_hosted_eligible": zone_b_eligible,
            "byo_local_only": byo_only,
            "by_distribution_policy": dict(sorted(policy_counts.items())),
            "by_api_type": dict(sorted(api_type_counts.items())),
            "by_category": dict(sorted(category_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        },
        "datasets": datasets,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build multi-provider public catalog index JSON for Datapan web/SEO/GEO/CLI."
    )
    parser.add_argument(
        "--registry",
        required=True,
        type=pathlib.Path,
        help="Path to materialized data-go-kr.registry.json",
    )
    parser.add_argument(
        "--source-rights",
        required=True,
        type=pathlib.Path,
        help="Path to datapan.source-rights.v1 catalog JSON",
    )
    parser.add_argument(
        "--clearance",
        type=pathlib.Path,
        default=DEFAULT_CLEARANCE,
        help="Path to canonical policy/source-legal-clearance.v1.json",
    )
    parser.add_argument(
        "--extra-routes",
        type=pathlib.Path,
        default=None,
        help="Optional JSON mapping spec_id -> list[route] for additional providers (e.g., koreaconnect)",
    )
    parser.add_argument("--output", required=True, type=pathlib.Path)
    parser.add_argument(
        "--top-seo-output",
        type=pathlib.Path,
        default=None,
        help="Optional compact top-N live datasets JSON for initial SEO SSG/sitemap",
    )
    parser.add_argument("--top-seo-limit", type=int, default=1000)
    parser.add_argument("--generated-at", default=None)
    parser.add_argument("--compact", action="store_true", help="Write minified JSON for smaller CDN payload")
    args = parser.parse_args(argv)

    registry_raw = json.loads(args.registry.read_text(encoding="utf-8"))
    if isinstance(registry_raw, dict):
        registry_specs = registry_raw.get("specs") or registry_raw.get("services") or []
    elif isinstance(registry_raw, list):
        registry_specs = registry_raw
    else:
        raise ValueError(f"Unsupported registry format in {args.registry}")

    source_rights = json.loads(args.source_rights.read_text(encoding="utf-8"))
    extra_routes = (
        json.loads(args.extra_routes.read_text(encoding="utf-8"))
        if args.extra_routes is not None and args.extra_routes.is_file()
        else None
    )

    index_doc = build_public_catalog_index(
        registry_specs,
        source_rights,
        extra_routes_by_spec_id=extra_routes,
        generated_at=args.generated_at,
        clearance_path=args.clearance,
    )

    dump_kwargs: dict[str, Any] = (
        {"ensure_ascii": False, "separators": (",", ":")}
        if args.compact
        else {"ensure_ascii": False, "indent": 2}
    )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(index_doc, **dump_kwargs) + "\n", encoding="utf-8")

    if args.top_seo_output is not None:
        live_top = [
            row
            for row in index_doc["datasets"]
            if row["distribution_policy"] != "upstream_deleted"
        ][: max(args.top_seo_limit, 0)]
        seo_doc = {
            "schema_version": PUBLIC_INDEX_SCHEMA_VERSION,
            "generated_at": index_doc["generated_at"],
            "source_rights_generated_at": index_doc["source_rights_generated_at"],
            "rights_boundary_note": index_doc["rights_boundary_note"],
            "slice": {"kind": "top_live_by_request_count", "limit": args.top_seo_limit, "count": len(live_top)},
            "datasets": live_top,
        }
        args.top_seo_output.parent.mkdir(parents=True, exist_ok=True)
        args.top_seo_output.write_text(json.dumps(seo_doc, **dump_kwargs) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "output": str(args.output),
                "bytes": args.output.stat().st_size,
                "summary": index_doc["summary"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
