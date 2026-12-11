#!/usr/bin/env python3
"""Reconcile drifted data.go.kr API specs in data/data-go-kr.registry.json.

Fetches official data.go.kr JSON-LD (/catalog/{id}/openapi.json) and detail pages
(/data/{id}/openapi.do), extracts live Swagger 2.0 or non-WADL REST operation URLs,
live-probes every candidate endpoint before admission, and updates matching
operations in data/data-go-kr.registry.json (or marks confirmed upstream deletions
with is_deleted="Y" / is_list_deleted="Y").
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable

DELETED_MARKER = "해당 데이터는 존재하지 않습니다"
USER_AGENT = "Mozilla/5.0 DatapanRegistryReconciler/1.0"
VERSION_SUFFIX_RE = re.compile(r"(_?[Vv]\d+|0?\d+)$")
SERVICE_VERSION_RE = re.compile(r"([Vv])(\d+)$")
EPOST_URL_RE = re.compile(r"https?://openapi\.epost\.go\.kr/[A-Za-z0-9_./-]+")


def normalize_operation_leaf(url: str) -> str:
    """Normalize an operation leaf name by stripping trailing version suffixes."""
    cleaned = url.split("?", 1)[0].rstrip("/")
    leaf = cleaned.rsplit("/", 1)[-1] if "/" in cleaned else cleaned
    return VERSION_SUFFIX_RE.sub("", leaf).lower()


def extract_embedded_swagger(page_html: str) -> dict[str, Any] | None:
    """Extract the first embedded Swagger 2.0 / OpenAPI JSON object from HTML."""
    for needle in ('{"swagger"', '{"openapi"'):
        idx = page_html.find(needle)
        if idx >= 0:
            decoder = json.JSONDecoder()
            try:
                obj, _ = decoder.raw_decode(page_html, idx)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


def extract_candidate_operations(page_html: str) -> tuple[str, list[dict[str, str]]]:
    """Return (service_base_url, candidate_operations) extracted from openapi.do HTML."""
    swagger = extract_embedded_swagger(page_html)
    ops: list[dict[str, str]] = []
    if swagger is not None:
        schemes = swagger.get("schemes") or ["https"]
        scheme = "https" if "https" in schemes else str(schemes[0])
        host = str(swagger.get("host") or "").strip("/")
        base_path = str(swagger.get("basePath") or "").strip("/")
        prefix = f"{scheme}://{host}" + (f"/{base_path}" if base_path else "")
        paths = swagger.get("paths") or {}
        if isinstance(paths, dict):
            for path, methods in paths.items():
                if not isinstance(methods, dict):
                    continue
                for method, detail in methods.items():
                    if str(method).lower() not in ("get", "post"):
                        continue
                    full_url = f"{prefix.rstrip('/')}/{str(path).lstrip('/')}"
                    summary = ""
                    if isinstance(detail, dict):
                        summary = str(detail.get("summary") or detail.get("operationId") or "").strip()
                    ops.append({
                        "method": str(method).upper(),
                        "path": str(path),
                        "url": full_url,
                        "summary": summary or str(path).lstrip("/"),
                    })
        return prefix.rstrip("/"), ops

    # Fallback for non-Swagger pages (e.g. epost.go.kr REST APIs whose old registry row stored ?_wadl)
    epost_urls = sorted(
        {
            u.rstrip("/")
            for u in EPOST_URL_RE.findall(page_html)
            if "_wadl" not in u.lower() and len(u.rstrip("/").split("/")) >= 6
        }
    )
    base_url = ""
    for url in epost_urls:
        if not base_url:
            base_url = url.rsplit("/", 1)[0]
        leaf = url.rsplit("/", 1)[-1]
        ops.append({
            "method": "GET",
            "path": f"/{leaf}",
            "url": url,
            "summary": leaf,
        })
    return base_url, ops


def is_live_endpoint_ok(status_code: int, body_snippet: str) -> bool:
    """Return True if an unauthenticated probe proves the endpoint exists on the live gateway."""
    upper = body_snippet.upper()
    if status_code == 404:
        return False
    if "NO_OPENAPI_SERVICE_ERROR" in upper or "REASONCODE>12<" in upper or "RETURNCODE>12<" in upper:
        return False
    return status_code in (200, 400, 401, 403, 405, 429)


def default_fetch_text(url: str, timeout: float = 12.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="ignore")


def default_probe_url(url: str, timeout: float = 8.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(1024).decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(1024).decode("utf-8", errors="ignore")
    except Exception as exc:  # noqa: BLE001
        return -1, str(exc)[:200]


def candidate_version_fallback_url(base_url: str, op_url: str) -> str | None:
    """When a service base moved to e.g. ...V3 but Swagger still lists ...V2, derive the V3 op URL."""
    base_match = SERVICE_VERSION_RE.search(base_url.rstrip("/"))
    if not base_match:
        return None
    target_suffix = f"{base_match.group(1)}{base_match.group(2)}"
    leaf_match = SERVICE_VERSION_RE.search(op_url.rstrip("/"))
    if not leaf_match:
        return None
    current_suffix = f"{leaf_match.group(1)}{leaf_match.group(2)}"
    if current_suffix == target_suffix:
        return None
    return op_url[: leaf_match.start()] + target_suffix


def verify_and_resolve_operations(
    base_url: str,
    candidates: list[dict[str, str]],
    probe_fn: Callable[[str], tuple[int, str]],
) -> list[dict[str, Any]]:
    """Live-probe every candidate URL, applying gateway version fallback when Swagger lags."""
    resolved: list[dict[str, Any]] = []
    for cand in candidates:
        url = cand["url"]
        code, snippet = probe_fn(url)
        if is_live_endpoint_ok(code, snippet):
            resolved.append({**cand, "verified_url": url, "probe_http": code, "fallback_used": False})
            continue
        fallback = candidate_version_fallback_url(base_url, url)
        if fallback:
            fb_code, fb_snippet = probe_fn(fallback)
            if is_live_endpoint_ok(fb_code, fb_snippet):
                resolved.append({
                    **cand,
                    "verified_url": fallback,
                    "probe_http": fb_code,
                    "fallback_used": True,
                })
    return resolved


def reconcile_dataset_row(
    row: dict[str, Any],
    *,
    fetch_fn: Callable[[str], tuple[int, str]] = default_fetch_text,
    probe_fn: Callable[[str], tuple[int, str]] = default_probe_url,
    verify_live: bool = True,
) -> dict[str, Any]:
    """Reconcile one dataset row in place and return an audit record."""
    dataset_id = str(row.get("id") or "")
    jsonld_url = f"https://www.data.go.kr/catalog/{dataset_id}/openapi.json"
    j_code, j_body = fetch_fn(jsonld_url)
    if j_code == 200 and DELETED_MARKER in j_body:
        src = row.setdefault("source", {})
        raw = src.setdefault("raw", {})
        raw["is_deleted"] = "Y"
        raw["is_list_deleted"] = "Y"
        for op in row.get("operations") or []:
            if isinstance(op, dict):
                op_raw = op.setdefault("source", {}).setdefault("raw", {})
                op_raw["is_deleted"] = "Y"
                op_raw["is_list_deleted"] = "Y"
        return {
            "dataset_id": dataset_id,
            "title": row.get("title"),
            "action": "marked_deleted_upstream",
            "jsonld_http": j_code,
            "operations_updated": 0,
        }

    detail_url = f"https://www.data.go.kr/data/{dataset_id}/openapi.do"
    p_code, p_body = fetch_fn(detail_url)
    if p_code != 200:
        raise RuntimeError(f"dataset {dataset_id} detail page returned HTTP {p_code} without JSON-LD deletion marker")

    base_url, candidates = extract_candidate_operations(p_body)
    if not candidates:
        raise RuntimeError(f"dataset {dataset_id} yielded 0 candidate operations from {detail_url}")

    if verify_live:
        verified = verify_and_resolve_operations(base_url, candidates, probe_fn)
    else:
        verified = [{**c, "verified_url": c["url"], "probe_http": 0, "fallback_used": False} for c in candidates]

    if not verified:
        raise RuntimeError(f"dataset {dataset_id} yielded 0 live-verified operations out of {len(candidates)} candidates")

    verified_by_norm = {normalize_operation_leaf(item["verified_url"]): item for item in verified}
    updated = 0
    fallback_count = 0
    old_ops = row.get("operations") or []
    for op in old_ops:
        if not isinstance(op, dict):
            continue
        raw = op.setdefault("source", {}).setdefault("raw", {})
        old_url = str(op.get("endpoint") or raw.get("operation_url") or raw.get("end_point_url") or "")
        norm = normalize_operation_leaf(old_url)
        match = verified_by_norm.get(norm)
        if match is None and len(verified) == 1 and ("_wadl" in old_url.lower() or not raw.get("operation_url")):
            match = verified[0]
        if match is None:
            raise RuntimeError(f"dataset {dataset_id} operation {old_url!r} (norm={norm!r}) unmatched in live Swagger")
        new_url = str(match["verified_url"])
        op["endpoint"] = new_url
        raw["operation_url"] = new_url
        if base_url:
            raw["end_point_url"] = base_url
        updated += 1
        if match.get("fallback_used"):
            fallback_count += 1

    if base_url:
        row_raw = row.setdefault("source", {}).setdefault("raw", {})
        row_raw["end_point_url"] = base_url

    return {
        "dataset_id": dataset_id,
        "title": row.get("title"),
        "action": "updated_endpoints",
        "service_base_url": base_url,
        "operations_updated": updated,
        "live_candidates": len(verified),
        "fallback_v_adjustments": fallback_count,
        "sample_verified_url": verified[0]["verified_url"],
    }


def load_target_ids(dataset_ids_arg: list[str], drift_file: pathlib.Path | None) -> list[str]:
    targets: list[str] = []
    for token in dataset_ids_arg:
        for part in token.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in targets:
                targets.append(cleaned)
    if drift_file is not None:
        payload = json.loads(drift_file.read_text(encoding="utf-8"))
        for item in payload.get("items") or []:
            did = str(item.get("dataset_id") or "").strip()
            if did and did not in targets:
                targets.append(did)
    return targets


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=pathlib.Path, default=pathlib.Path("data/data-go-kr.registry.json"))
    parser.add_argument("--dataset-id", action="append", default=[], help="Target dataset ID (repeatable or comma-separated)")
    parser.add_argument("--drift-file", type=pathlib.Path, help="Optional drift JSON produced by generate-liveness-targets.py --drift-out")
    parser.add_argument("--report-out", type=pathlib.Path, help="Optional path to write reconciliation audit JSON")
    parser.add_argument("--apply", action="store_true", help="Write reconciled registry back to --registry")
    parser.add_argument("--no-probe", action="store_true", help="Skip live HTTP probes (for offline dry tests only)")
    parser.add_argument("--delay-ms", type=int, default=100, help="Polite delay between datasets in milliseconds")
    args = parser.parse_args()

    target_ids = load_target_ids(args.dataset_id, args.drift_file)
    if not target_ids:
        print("FAIL: specify at least one --dataset-id or --drift-file", file=sys.stderr)
        return 2

    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    by_id = {str(row.get("id") or ""): row for row in registry if isinstance(row, dict)}

    records: list[dict[str, Any]] = []
    for idx, did in enumerate(target_ids):
        row = by_id.get(did)
        if row is None:
            print(f"FAIL: dataset {did} not found in {args.registry}", file=sys.stderr)
            return 1
        rec = reconcile_dataset_row(row, verify_live=not args.no_probe)
        records.append(rec)
        print(
            f"[{idx + 1:2d}/{len(target_ids)}] {did:10s} {rec['action']:24s} "
            f"ops={rec['operations_updated']} sample={rec.get('sample_verified_url', '-')}",
            flush=True,
        )
        if args.delay_ms > 0 and idx + 1 < len(target_ids):
            time.sleep(args.delay_ms / 1000.0)

    summary = {
        "schema_version": "datapan.drifted-spec-reconciliation.v1",
        "target_count": len(target_ids),
        "updated_datasets": sum(1 for r in records if r["action"] == "updated_endpoints"),
        "deleted_datasets": sum(1 for r in records if r["action"] == "marked_deleted_upstream"),
        "operations_updated": sum(int(r.get("operations_updated", 0)) for r in records),
        "records": records,
    }
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.apply:
        with args.registry.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(registry, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    print(json.dumps({k: v for k, v in summary.items() if k != "records"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
