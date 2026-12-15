#!/usr/bin/env python3
"""Fail-closed pre-release verifier for Health canary specs against data.go.kr catalog JSON-LD.

Detects upstream dataset deletion (HTTP 404 or "해당 데이터는 존재하지 않습니다.") and
service-root/host endpoint drift (e.g. v1 -> v2 base URL changes in distribution.contentUrl)
using only public, unauthenticated catalog metadata (zero API keys, zero provider calls).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import time
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_CATALOG = pathlib.Path("reports/health-probe-catalog.json")
CATALOG_URL_TEMPLATE = "https://www.data.go.kr/catalog/{dataset_id}/openapi.json"
DELETED_MARKERS = (
    "해당 데이터는 존재하지 않습니다",
    "존재하지 않는 데이터",
)
MAX_TIMEOUT = 30.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
THROTTLE_STATUSES = {429, 503}
# Bounded re-verification of transient (inconclusive) fetch failures. A single
# upstream slowdown must not be reported as a spec failure, but a persistent one
# still fails closed.
MAX_RETRY_PASSES = 2
RETRY_COOLDOWN_SECONDS = 30.0


def is_transient_failure(result: dict[str, Any]) -> bool:
    """Return True only for inconclusive fetch errors that are safe to re-verify.

    Deletion (404 / missing marker) and endpoint drift are conclusive and never
    retried. 429 and Retry-After throttles are never retried, to respect
    upstream rate limits.
    """
    if result.get("status") != "fetch_error":
        return False
    reason = str(result.get("reason") or "")
    if reason.endswith(":retry_after") or reason == "not_attempted_throttling":
        return False
    if reason.startswith("network_error:") or reason == "invalid_json_response":
        return True
    if reason.startswith("http_error_5") or reason.startswith("unexpected_http_status_"):
        return result.get("http_status") != 429
    return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


USER_AGENT = "datapan-registry-canary-spec-gate/1.0 (+https://github.com/StatPan/datapan-registry)"


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_url_base(raw_url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlsplit(raw_url.strip())
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    while "//" in path:
        path = path.replace("//", "/")
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return host, path


def path_matches_base(pinned_path: str, live_base_path: str) -> bool:
    p = pinned_path.strip()
    if len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    b = live_base_path.strip()
    if len(b) > 1 and b.endswith("/"):
        b = b[:-1]
    if not b or b == "/":
        return True
    return p == b or p.startswith(b + "/")


def extract_distribution_urls(metadata: dict[str, Any]) -> list[str]:
    dist = metadata.get("distribution")
    if isinstance(dist, dict):
        dist = [dist]
    if not isinstance(dist, list):
        return []
    urls: list[str] = []
    for item in dist:
        if not isinstance(item, dict):
            continue
        raw = item.get("contentUrl") or item.get("url")
        if isinstance(raw, str) and raw.strip():
            urls.append(raw.strip())
    return urls


def evaluate_canary(
    entry: dict[str, Any],
    http_status: int | None,
    metadata: dict[str, Any] | None,
    fetch_error: str | None = None,
) -> dict[str, Any]:
    op_id = str(entry["operation_id"])
    aliases = entry.get("aliases") or {}
    dataset_id = str(aliases.get("dataset_id") or "")
    operation_name = str(aliases.get("operation_name") or "")
    endpoint = entry.get("endpoint") or {}
    pinned_host = str(endpoint.get("host") or "").lower()
    pinned_path = str(endpoint.get("path") or "")
    catalog_url = CATALOG_URL_TEMPLATE.format(dataset_id=dataset_id)

    base_result: dict[str, Any] = {
        "operation_id": op_id,
        "dataset_id": dataset_id,
        "operation_name": operation_name,
        "catalog_url": catalog_url,
        "pinned_host": pinned_host,
        "pinned_path": pinned_path,
        "http_status": http_status,
        "live_name": None,
        "live_date_modified": None,
        "live_distribution_urls": [],
        "status": "ok",
        "reason": "matches_live_catalog",
    }

    if fetch_error:
        base_result["status"] = "fetch_error"
        base_result["reason"] = fetch_error
        return base_result

    if http_status == 404:
        base_result["status"] = "deleted_upstream"
        base_result["reason"] = "catalog_http_404"
        return base_result

    if http_status is None or http_status < 200 or http_status >= 300 or not isinstance(metadata, dict):
        base_result["status"] = "fetch_error"
        base_result["reason"] = f"unexpected_http_status_{http_status}"
        return base_result

    name = metadata.get("name")
    description = str(metadata.get("description") or "")
    date_modified = metadata.get("dateModified")
    dist_urls = extract_distribution_urls(metadata)

    base_result["live_name"] = name if isinstance(name, str) else None
    base_result["live_date_modified"] = date_modified if isinstance(date_modified, str) else None
    base_result["live_distribution_urls"] = dist_urls

    if any(marker in description for marker in DELETED_MARKERS) or not (isinstance(name, str) and name.strip()):
        base_result["status"] = "deleted_upstream"
        base_result["reason"] = "catalog_reports_dataset_missing"
        return base_result

    # Compare pinned host/path against live distribution contentUrls when present.
    parsed_bases = [normalize_url_base(u) for u in dist_urls if u.startswith(("http://", "https://"))]
    if parsed_bases:
        matched = any(
            live_host == pinned_host and path_matches_base(pinned_path, live_path)
            for live_host, live_path in parsed_bases
        )
        if not matched:
            base_result["status"] = "endpoint_drifted"
            base_result["reason"] = "pinned_endpoint_outside_live_distribution_base"
            return base_result

    return base_result


def fetch_catalog_json(
    dataset_id: str,
    timeout: float,
    fixture_dir: pathlib.Path | None = None,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    if fixture_dir is not None:
        fixture_path = fixture_dir / f"{dataset_id}.json"
        if not fixture_path.is_file():
            return 404, None, None
        try:
            payload = json.loads(fixture_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return None, None, f"fixture_parse_error:{type(exc).__name__}"
        if isinstance(payload, dict) and "_http_status" in payload:
            code = int(payload["_http_status"])
            body = payload.get("_body")
            return code, body if isinstance(body, dict) else None, payload.get("_error")
        return 200, payload if isinstance(payload, dict) else None, None

    url = CATALOG_URL_TEMPLATE.format(dataset_id=dataset_id)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                return status, None, "response_too_large"
            raw = body.decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                return status, None, "invalid_json_response"
            return status, data if isinstance(data, dict) else None, None
    except urllib.error.HTTPError as err:
        if err.code in THROTTLE_STATUSES and err.headers and err.headers.get("Retry-After") is not None:
            return int(err.code), None, f"http_error_{err.code}:retry_after"
        return int(err.code), None, None if err.code == 404 else f"http_error_{err.code}"
    except Exception as exc:  # noqa: BLE001
        return None, None, f"network_error:{type(exc).__name__}"


def verify_catalog(
    catalog_path: pathlib.Path,
    timeout: float = 8.0,
    workers: int = 4,
    fixture_dir: pathlib.Path | None = None,
    observed_at: str | None = None,
) -> dict[str, Any]:
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    entries = catalog.get("entries") or []
    if not isinstance(entries, list) or not entries:
        raise ValueError("health-probe-catalog.json contains no entries")

    def _check(entry: dict[str, Any]) -> dict[str, Any]:
        dataset_id = str((entry.get("aliases") or {}).get("dataset_id") or "")
        status, metadata, err = fetch_catalog_json(dataset_id, timeout=timeout, fixture_dir=fixture_dir)
        return evaluate_canary(entry, status, metadata, err)

    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")
    timeout = min(timeout, MAX_TIMEOUT)
    if fixture_dir is not None:
        max_workers = max(1, min(workers, len(entries)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(_check, entries))
    else:
        results = []
        last_completion = None
        stopped = False
        throttles = 0
        for entry in entries:
            if stopped:
                results.append(evaluate_canary(entry, None, None, "not_attempted_throttling"))
                continue
            if last_completion is not None:
                delay = 1.0 - (time.monotonic() - last_completion)
                if delay > 0:
                    time.sleep(delay)
            result = _check(entry)
            last_completion = time.monotonic()
            results.append(result)
            throttles = throttles + 1 if result["http_status"] in THROTTLE_STATUSES else 0
            stopped = throttles >= 2 or (
                result["http_status"] in THROTTLE_STATUSES
                and result["reason"].endswith(":retry_after")
            )

    for result in results:
        result["attempts"] = 0 if result["reason"] == "not_attempted_throttling" else 1
    passes_run = 0
    recovered = 0
    if fixture_dir is None and not stopped:
        for _ in range(MAX_RETRY_PASSES):
            pending = [i for i, r in enumerate(results) if is_transient_failure(r)]
            if not pending:
                break
            passes_run += 1
            time.sleep(RETRY_COOLDOWN_SECONDS)
            last_completion = None
            for index in pending:
                if last_completion is not None:
                    delay = 1.0 - (time.monotonic() - last_completion)
                    if delay > 0:
                        time.sleep(delay)
                attempts = results[index]["attempts"] + 1
                retried = _check(entries[index])
                last_completion = time.monotonic()
                retried["attempts"] = attempts
                if retried["status"] != "fetch_error":
                    recovered += 1
                results[index] = retried
                if retried["http_status"] in THROTTLE_STATUSES and str(retried["reason"]).endswith(":retry_after"):
                    stopped = True
                    break
            if stopped:
                break

    counts = {
        "total": len(results),
        "ok": sum(1 for r in results if r["status"] == "ok"),
        "deleted_upstream": sum(1 for r in results if r["status"] == "deleted_upstream"),
        "endpoint_drifted": sum(1 for r in results if r["status"] == "endpoint_drifted"),
        "fetch_error": sum(1 for r in results if r["status"] == "fetch_error"),
    }
    passed = counts["deleted_upstream"] == 0 and counts["endpoint_drifted"] == 0 and counts["fetch_error"] == 0
    return {
        "schema_version": "datapan.health-canary-drift.v1",
        "observed_at": observed_at or utc_now_iso(),
        "catalog_path": catalog_path.as_posix(),
        "status": "pass" if passed else "fail",
        "counts": counts,
        "retry": {
            "max_passes": MAX_RETRY_PASSES if fixture_dir is None else 0,
            "cooldown_seconds": RETRY_COOLDOWN_SECONDS,
            "passes_run": passes_run,
            "recovered": recovered,
        },
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Health canary specs against data.go.kr catalog JSON-LD.")
    parser.add_argument("--catalog", type=pathlib.Path, default=DEFAULT_CATALOG)
    parser.add_argument("--output", type=pathlib.Path, default=None)
    parser.add_argument("--catalog-fixture-dir", type=pathlib.Path, default=None)
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--report-only", action="store_true", help="Exit 0 even when drift/deletions are detected.")
    args = parser.parse_args(argv)

    report = verify_catalog(
        catalog_path=args.catalog,
        timeout=args.timeout,
        workers=args.workers,
        fixture_dir=args.catalog_fixture_dir,
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)

    if report["status"] != "pass" and not args.report_only:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
