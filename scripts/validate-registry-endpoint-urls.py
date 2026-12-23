#!/usr/bin/env python3
"""Static URL defect validator and ratchet gate for registry operation endpoints.

Catches registration-time URL defects before they enter `data/data-go-kr.registry.json`:
- `whitespace_in_url`: raw whitespace anywhere in the URL or `%20` in the path segment
- `missing_scheme`: non-empty endpoint missing `http://`/`https://` and not starting with `/`
- `relative_path_only`: endpoint starting with `/` without scheme/host
- `empty_host`: scheme present but netloc is empty
- `portal_html_url_in_rest`: REST endpoint pointing at a portal/HTML/JSP page
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections import defaultdict
from typing import Any
from urllib.parse import urlparse, urlunparse

REST_HTML_MARKERS = ("www.data.go.kr", ".html", ".htm", ".jsp")
DEFECT_TYPES = (
    "empty_host",
    "missing_scheme",
    "portal_html_url_in_rest",
    "relative_path_only",
    "whitespace_in_url",
)


def extract_operation_endpoint(op: dict[str, Any]) -> str:
    """Extract the first non-empty operation URL across canonical and fallback fields."""
    return str(op.get("endpoint") or op.get("url") or op.get("full_url") or "")


def audit_endpoint_url(api_type: str, endpoint: str) -> list[str]:
    """Return sorted static defect codes for one operation endpoint URL."""
    ep = str(endpoint or "")
    if not ep:
        return []
    defects: list[str] = []
    parsed = urlparse(ep)
    low = ep.lower()
    if any(ch.isspace() for ch in ep) or "%20" in parsed.path:
        defects.append("whitespace_in_url")
    if ep.startswith("/"):
        defects.append("relative_path_only")
    elif not parsed.scheme:
        defects.append("missing_scheme")
    elif not parsed.netloc:
        defects.append("empty_host")
    if str(api_type or "").strip().upper() == "REST" and any(marker in low for marker in REST_HTML_MARKERS):
        defects.append("portal_html_url_in_rest")
    return sorted(defects)


def suggest_normalized_url(endpoint: str) -> str | None:
    """Suggest a normalized URL for whitespace or missing-scheme defects."""
    ep = str(endpoint or "")
    if not ep or ep.startswith("/"):
        return None
    parsed = urlparse(ep)
    if any(ch.isspace() for ch in ep) or "%20" in parsed.path:
        cleaned_path = "".join(ch for ch in parsed.path.replace("%20", "") if not ch.isspace())
        cleaned_netloc = "".join(ch for ch in parsed.netloc if not ch.isspace())
        cleaned = urlunparse((parsed.scheme, cleaned_netloc, cleaned_path, parsed.params, parsed.query, parsed.fragment))
        if cleaned != ep:
            return cleaned
    if not parsed.scheme:
        return f"https://{ep.lstrip()}"
    return None


def audit_registry_urls(registry_entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Audit every operation endpoint across a registry list."""
    by_type_ds: dict[str, set[str]] = {code: set() for code in DEFECT_TYPES}
    by_type_ops: dict[str, int] = {code: 0 for code in DEFECT_TYPES}
    samples: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for item in registry_entries:
        if not isinstance(item, dict):
            continue
        spec_id = str(item.get("id") or "").strip()
        if not spec_id:
            continue
        raw = ((item.get("source") or {}).get("raw") or {}) if isinstance(item.get("source"), dict) else {}
        api_type = str(raw.get("api_type") or "UNKNOWN").strip().upper()
        for op in item.get("operations") or []:
            if not isinstance(op, dict):
                continue
            ep = extract_operation_endpoint(op)
            for code in audit_endpoint_url(api_type, ep):
                by_type_ds[code].add(spec_id)
                by_type_ops[code] += 1
                if len(samples[code]) < 5:
                    samples[code].append(
                        {
                            "spec_id": spec_id,
                            "api_type": api_type,
                            "operation": str(op.get("name") or ""),
                            "endpoint": ep,
                            "suggested": suggest_normalized_url(ep),
                        }
                    )

    return {
        "defect_types": {
            code: {
                "dataset_count": len(by_type_ds[code]),
                "operation_count": by_type_ops[code],
                "dataset_ids": sorted(by_type_ds[code]),
                "samples": samples[code],
            }
            for code in DEFECT_TYPES
        }
    }


def evaluate_ratchet(
    audit: dict[str, Any],
    baseline: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Fail if any defect type increases in count or introduces a new offending dataset ID."""
    failures: list[str] = []
    actual_types = audit.get("defect_types") or {}
    base_types = baseline.get("defect_types") or {}
    for code in DEFECT_TYPES:
        actual = actual_types.get(code) or {}
        base = base_types.get(code) or {}
        max_ds = int(base.get("max_dataset_count", 0))
        max_ops = int(base.get("max_operation_count", 0))
        allowed_ids = set(str(x) for x in (base.get("allowed_dataset_ids") or []))
        actual_ids = set(str(x) for x in (actual.get("dataset_ids") or []))
        new_ids = sorted(actual_ids - allowed_ids)
        if new_ids:
            failures.append(f"{code}: new offending dataset IDs {new_ids}")
        if int(actual.get("dataset_count", 0)) > max_ds:
            failures.append(f"{code}: dataset_count {actual.get('dataset_count', 0)} > baseline {max_ds}")
        if int(actual.get("operation_count", 0)) > max_ops:
            failures.append(f"{code}: operation_count {actual.get('operation_count', 0)} > baseline {max_ops}")
    return len(failures) == 0, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=pathlib.Path, default=pathlib.Path("data/data-go-kr.registry.json"))
    parser.add_argument(
        "--baseline",
        type=pathlib.Path,
        default=pathlib.Path("policy/registry-url-defect-baseline.v1.json"),
    )
    parser.add_argument("--check-ratchet", action="store_true")
    args = parser.parse_args(argv)

    registry_entries = json.loads(args.registry.read_text(encoding="utf-8"))
    if not isinstance(registry_entries, list):
        print(f"FAIL expected list in {args.registry}", file=sys.stderr)
        return 1
    audit = audit_registry_urls(registry_entries)

    if not args.check_ratchet:
        print(json.dumps(audit, ensure_ascii=False, indent=2))
        return 0

    baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
    ok, failures = evaluate_ratchet(audit, baseline)
    summary = {
        "status": "ok" if ok else "fail",
        "baseline_version": baseline.get("baseline_version"),
        "counts": {
            code: {
                "datasets": audit["defect_types"][code]["dataset_count"],
                "operations": audit["defect_types"][code]["operation_count"],
            }
            for code in DEFECT_TYPES
        },
        "failures": failures,
    }
    print(json.dumps(summary, ensure_ascii=False))
    if not ok:
        for failure in failures:
            print(f"FAIL url-ratchet: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
