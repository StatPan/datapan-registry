#!/usr/bin/env python3
"""Collect data.go.kr catalog JSON-LD source-rights metadata and compute change diffs.

Uses the official lightweight JSON-LD endpoint
(https://www.data.go.kr/catalog/{spec_id}/openapi.json) for each service listed
in a canonical registry JSON, delegates normalization/classification to
scripts/generate-source-rights-catalog.py, enforces a fail-closed error-rate
guard that preserves any existing last-good catalog on degraded runs, and emits
a structured diff report highlighting 404 removals and commercial-eligibility
regressions.

Per docs/source-rights.md, preserving observed upstream license metadata does
not relicense upstream data as Apache-2.0 or grant a sublicense.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.util
import json
import pathlib
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any, Callable

DIFF_SCHEMA_VERSION = "datapan.source-rights-diff.v1"
DEFAULT_USER_AGENT = "DatapanRegistrySourceRightsObserver/1.0 (+https://github.com/StatPan/datapan-registry)"


def _load_generator_module() -> Any:
    gen_path = pathlib.Path(__file__).resolve().parent / "generate-source-rights-catalog.py"
    spec = importlib.util.spec_from_file_location("generate_source_rights_catalog", gen_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load generator module from {gen_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_registry_targets(
    registry_path: pathlib.Path,
    *,
    spec_ids: set[str] | None = None,
    limit: int | None = None,
    shard_index: int = 0,
    shard_count: int = 1,
) -> list[dict[str, str]]:
    """Extract deduplicated (spec_id, jsonld_url) targets from data-go-kr.registry.json."""
    if shard_count < 1:
        raise ValueError(f"shard_count must be >= 1, got {shard_count}")
    if shard_index < 0 or shard_index >= shard_count:
        raise ValueError(
            f"shard_index must satisfy 0 <= shard_index < shard_count ({shard_count}), got {shard_index}"
        )

    raw = json.loads(registry_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("specs") or raw.get("services") or raw.get("entries") or []
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError(f"Unsupported registry container in {registry_path}")

    seen: set[str] = set()
    targets: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        spec_id = str(item.get("id") or "").strip()
        if not spec_id or spec_id in seen:
            continue
        if spec_ids is not None and spec_id not in spec_ids:
            continue
        seen.add(spec_id)
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        url = str(source.get("url") or "").strip()
        if not url:
            url = f"https://www.data.go.kr/catalog/{spec_id}/openapi.json"
        targets.append({"spec_id": spec_id, "source_url": url})

    targets.sort(key=lambda row: row["spec_id"])
    if shard_count > 1:
        targets = [t for i, t in enumerate(targets) if i % shard_count == shard_index]
    if limit is not None and limit >= 0:
        targets = targets[:limit]
    return targets


def default_http_fetch(url: str, *, timeout: float = 10.0) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json, application/ld+json;q=0.9, */*;q=0.1",
            "Connection": "close",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read().decode("utf-8", errors="replace")
            return status, body
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(exc.code), body


def observe_single_spec(
    target: dict[str, str],
    *,
    observed_at: str,
    provider: str,
    gen: Any,
    fetcher: Callable[[str], tuple[int, str]],
    retries: int = 2,
    retry_delay: float = 0.8,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Observe one data.go.kr JSON-LD endpoint.

    Returns ``(entry, fetch_error)`` where ``fetch_error`` is ``None`` on
    definitive upstream responses (HTTP 200 valid JSON-LD or HTTP 404).
    """
    spec_id = target["spec_id"]
    source_url = target["source_url"]
    last_error: str = "unknown_error"
    last_status: int | None = None

    for attempt in range(retries + 1):
        try:
            status, body = fetcher(source_url)
            last_status = status
            if status == 404:
                return (
                    gen.normalize_observation_record(
                        {
                            "spec_id": spec_id,
                            "provider": provider,
                            "source_url": source_url,
                            "fetch_status": "not_found",
                            "observed_at": observed_at,
                        },
                        default_observed_at=observed_at,
                        provider=provider,
                    ),
                    None,
                )
            if 200 <= status < 300:
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError("JSON-LD response root is not a JSON object")
                entry = gen.parse_catalog_jsonld(
                    spec_id,
                    payload,
                    observed_at=observed_at,
                    provider=provider,
                    source_url=source_url,
                )
                return entry, None
            last_error = f"http_{status}"
            if 400 <= status < 500 and status != 429:
                break
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"

        if attempt < retries and retry_delay > 0:
            time.sleep(min(retry_delay * (2**attempt), 8.0))

    return None, {
        "spec_id": spec_id,
        "source_url": source_url,
        "http_status": last_status,
        "error": last_error,
    }


def collect_observations(
    targets: list[dict[str, str]],
    *,
    observed_at: str,
    provider: str,
    gen: Any,
    fetcher: Callable[[str], tuple[int, str]],
    workers: int = 6,
    retries: int = 2,
    retry_delay: float = 0.8,
    progress_interval: int = 0,
    progress_stream: Any | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    started = time.monotonic()
    stream = progress_stream if progress_stream is not None else sys.stderr

    def emit_progress(completed: int) -> None:
        if progress_interval <= 0 or completed <= 0:
            return
        if completed % progress_interval != 0 and completed != len(targets):
            return
        print(
            json.dumps(
                {
                    "source_rights_progress": {
                        "completed": completed,
                        "total": len(targets),
                        "observed_entries": len(entries),
                        "fetch_errors": len(errors),
                        "elapsed_seconds": round(time.monotonic() - started, 1),
                    }
                },
                ensure_ascii=False,
            ),
            file=stream,
            flush=True,
        )

    if workers <= 1 or len(targets) <= 1:
        for completed, target in enumerate(targets, start=1):
            entry, err = observe_single_spec(
                target,
                observed_at=observed_at,
                provider=provider,
                gen=gen,
                fetcher=fetcher,
                retries=retries,
                retry_delay=retry_delay,
            )
            if entry is not None:
                entries.append(entry)
            if err is not None:
                errors.append(err)
            emit_progress(completed)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    observe_single_spec,
                    target,
                    observed_at=observed_at,
                    provider=provider,
                    gen=gen,
                    fetcher=fetcher,
                    retries=retries,
                    retry_delay=retry_delay,
                )
                for target in targets
            ]
            for completed, fut in enumerate(concurrent.futures.as_completed(futures), start=1):
                entry, err = fut.result()
                if entry is not None:
                    entries.append(entry)
                if err is not None:
                    errors.append(err)
                emit_progress(completed)

    entries.sort(key=lambda row: (row["provider"], row["spec_id"]))
    errors.sort(key=lambda row: row["spec_id"])
    return entries, errors


def _entry_key(entry: dict[str, Any]) -> tuple[str, str]:
    return (str(entry.get("provider") or "data.go.kr"), str(entry.get("spec_id") or ""))


def _is_commercial_regression(prev: dict[str, Any], curr: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    if prev.get("commercial_ok") is True and curr.get("commercial_ok") is not True:
        reasons.append(f"commercial_ok:{prev.get('commercial_ok')}->{curr.get('commercial_ok')}")
    if prev.get("derivative_ok") is True and curr.get("derivative_ok") is not True:
        reasons.append(f"derivative_ok:{prev.get('derivative_ok')}->{curr.get('derivative_ok')}")
    if prev.get("third_party_rights") is False and curr.get("third_party_rights") is True:
        reasons.append("third_party_rights:False->True")
    if prev.get("is_free") is True and curr.get("is_free") is False:
        reasons.append("is_free:True->False")
    return reasons


def compute_source_rights_diff(
    baseline_catalog: dict[str, Any] | None,
    current_catalog: dict[str, Any],
    *,
    generated_at: str,
    fetch_errors: list[dict[str, Any]] | None = None,
    total_targets: int | None = None,
    max_error_rate: float = 0.05,
    last_good_preserved: bool = False,
) -> dict[str, Any]:
    """Compare baseline vs current datapan.source-rights.v1 catalogs."""
    errors = list(fetch_errors or [])
    curr_entries = {_entry_key(e): e for e in current_catalog.get("entries", [])}
    prev_entries = (
        {_entry_key(e): e for e in baseline_catalog.get("entries", [])}
        if baseline_catalog is not None
        else {}
    )

    added: list[dict[str, Any]] = []
    removed_404: list[dict[str, Any]] = []
    restored_from_404: list[dict[str, Any]] = []
    license_changed: list[dict[str, Any]] = []
    commercial_regressions: list[dict[str, Any]] = []
    third_party_changed: list[dict[str, Any]] = []
    update_cycle_changed: list[dict[str, Any]] = []

    if baseline_catalog is not None:
        for key in sorted(set(prev_entries) | set(curr_entries)):
            prev = prev_entries.get(key)
            curr = curr_entries.get(key)
            provider, spec_id = key

            if prev is None and curr is not None:
                added.append(
                    {
                        "provider": provider,
                        "spec_id": spec_id,
                        "fetch_status": curr.get("fetch_status"),
                        "license_code": curr.get("license_code"),
                    }
                )
                continue

            if prev is not None and curr is None:
                removed_404.append(
                    {
                        "provider": provider,
                        "spec_id": spec_id,
                        "reason": "missing_from_current_snapshot",
                        "previous_fetch_status": prev.get("fetch_status"),
                        "previous_license_code": prev.get("license_code"),
                    }
                )
                continue

            assert prev is not None and curr is not None
            prev_status = prev.get("fetch_status")
            curr_status = curr.get("fetch_status")

            if prev_status != "not_found" and curr_status == "not_found":
                removed_404.append(
                    {
                        "provider": provider,
                        "spec_id": spec_id,
                        "reason": "upstream_http_404",
                        "previous_fetch_status": prev_status,
                        "previous_license_code": prev.get("license_code"),
                    }
                )
            elif prev_status == "not_found" and curr_status == "ok":
                restored_from_404.append(
                    {
                        "provider": provider,
                        "spec_id": spec_id,
                        "license_code": curr.get("license_code"),
                    }
                )

            if curr_status == "ok" and prev_status == "ok":
                if prev.get("license_code") != curr.get("license_code"):
                    license_changed.append(
                        {
                            "provider": provider,
                            "spec_id": spec_id,
                            "from_license_code": prev.get("license_code"),
                            "to_license_code": curr.get("license_code"),
                            "from_license_raw": prev.get("license_raw"),
                            "to_license_raw": curr.get("license_raw"),
                        }
                    )
                reg_reasons = _is_commercial_regression(prev, curr)
                if reg_reasons:
                    commercial_regressions.append(
                        {
                            "provider": provider,
                            "spec_id": spec_id,
                            "reasons": reg_reasons,
                            "from_license_code": prev.get("license_code"),
                            "to_license_code": curr.get("license_code"),
                        }
                    )
                if prev.get("third_party_rights") != curr.get("third_party_rights"):
                    third_party_changed.append(
                        {
                            "provider": provider,
                            "spec_id": spec_id,
                            "from": prev.get("third_party_rights"),
                            "to": curr.get("third_party_rights"),
                        }
                    )
                if prev.get("update_cycle") != curr.get("update_cycle"):
                    update_cycle_changed.append(
                        {
                            "provider": provider,
                            "spec_id": spec_id,
                            "from": prev.get("update_cycle"),
                            "to": curr.get("update_cycle"),
                        }
                    )

    denom = total_targets if total_targets is not None else max(len(curr_entries) + len(errors), 1)
    error_rate = round(len(errors) / max(denom, 1), 6)
    threshold_exceeded = error_rate > max_error_rate
    status = "failed_error_threshold" if threshold_exceeded else "ok"

    requires_review = bool(
        threshold_exceeded
        or commercial_regressions
        or removed_404
        or license_changed
        or errors
    )

    return {
        "schema_version": DIFF_SCHEMA_VERSION,
        "generated_at": generated_at,
        "status": status,
        "baseline_present": baseline_catalog is not None,
        "last_good_preserved": last_good_preserved,
        "requires_review": requires_review,
        "automatic_publication": False,
        "observation_stats": {
            "total_targets": denom,
            "observed_entries": len(curr_entries),
            "fetch_error_count": len(errors),
            "error_rate": error_rate,
            "max_error_rate": max_error_rate,
        },
        "change_counts": {
            "added": len(added),
            "removed_404": len(removed_404),
            "restored_from_404": len(restored_from_404),
            "license_changed": len(license_changed),
            "commercial_eligibility_regressed": len(commercial_regressions),
            "third_party_rights_changed": len(third_party_changed),
            "update_cycle_changed": len(update_cycle_changed),
        },
        "changes": {
            "added": added,
            "removed_404": removed_404,
            "restored_from_404": restored_from_404,
            "license_changed": license_changed,
            "commercial_eligibility_regressed": commercial_regressions,
            "third_party_rights_changed": third_party_changed,
            "update_cycle_changed": update_cycle_changed,
        },
        "fetch_errors": errors[:200],
    }


def merge_shard_outputs(
    shard_root: pathlib.Path,
    *,
    baseline_path: pathlib.Path | None,
    output_catalog: pathlib.Path,
    output_diff: pathlib.Path,
    provider: str = "data.go.kr",
    schema_path: pathlib.Path | None = None,
    validate: bool = False,
    max_error_rate: float = 0.05,
    generated_at: str | None = None,
    expected_shards: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Merge partial shard catalogs/diffs and enforce the global fail-closed error guard."""
    gen = _load_generator_module()
    now = generated_at or _utc_now_iso()
    if expected_shards is not None and expected_shards < 1:
        raise ValueError(f"expected_shards must be >= 1, got {expected_shards}")

    baseline_catalog: dict[str, Any] | None = None
    if baseline_path is not None and baseline_path.is_file():
        baseline_catalog = json.loads(baseline_path.read_text(encoding="utf-8"))

    catalog_files = sorted(shard_root.rglob("data-go-kr.source-rights.v1.json"))
    diff_files = sorted(shard_root.rglob("source-rights-diff.v1.json"))
    if not catalog_files and not diff_files:
        raise ValueError(f"No shard catalog or diff files found under {shard_root}")

    diff_payloads: list[dict[str, Any]] = []
    for diff_file in diff_files:
        diff_payload = json.loads(diff_file.read_text(encoding="utf-8"))
        if expected_shards is not None:
            shard = diff_payload.get("shard")
            if not isinstance(shard, dict):
                raise ValueError(f"Shard metadata missing in diff: {diff_file}")
            index = shard.get("index")
            count = shard.get("count")
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or isinstance(count, bool)
                or not isinstance(count, int)
            ):
                raise ValueError(f"Invalid shard metadata in diff: {diff_file}")
            if count != expected_shards:
                raise ValueError(
                    f"Shard count mismatch in {diff_file}: expected {expected_shards}, got {count}"
                )
            if index < 0 or index >= expected_shards:
                raise ValueError(
                    f"Shard index out of range in {diff_file}: expected 0..{expected_shards - 1}, got {index}"
                )
        diff_payloads.append(diff_payload)

    if expected_shards is not None:
        if len(catalog_files) != expected_shards:
            raise ValueError(
                f"Expected {expected_shards} shard catalogs, found {len(catalog_files)}"
            )
        if len(diff_files) != expected_shards:
            raise ValueError(
                f"Expected {expected_shards} shard diffs, found {len(diff_files)}"
            )
        if {path.parent for path in catalog_files} != {path.parent for path in diff_files}:
            raise ValueError("Shard catalog and diff directories do not match")
        seen_indices: dict[int, pathlib.Path] = {}
        for diff_file, diff_payload in zip(diff_files, diff_payloads, strict=True):
            index = diff_payload["shard"]["index"]
            if index in seen_indices:
                raise ValueError(
                    f"Duplicate shard index {index}: {seen_indices[index]} and {diff_file}"
                )
            seen_indices[index] = diff_file
        missing_indices = sorted(set(range(expected_shards)) - set(seen_indices))
        if missing_indices:
            raise ValueError(f"Missing shard indices: {missing_indices}")

    merged_entries_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for catalog_file in catalog_files:
        payload = json.loads(catalog_file.read_text(encoding="utf-8"))
        for entry in payload.get("entries", []):
            merged_entries_by_key[_entry_key(entry)] = entry

    entries = [merged_entries_by_key[k] for k in sorted(merged_entries_by_key)]

    total_targets = 0
    total_fetch_errors = 0
    collected_errors: list[dict[str, Any]] = []
    for diff_payload in diff_payloads:
        stats = diff_payload.get("observation_stats") or {}
        total_targets += int(stats.get("total_targets") or 0)
        total_fetch_errors += int(stats.get("fetch_error_count") or 0)
        collected_errors.extend(diff_payload.get("fetch_errors") or [])

    if total_targets == 0:
        total_targets = max(len(entries) + total_fetch_errors, 1)

    catalog = gen.build_source_rights_catalog(
        entries,
        provider=provider,
        generated_at=now,
        observation_source=f"data.go.kr catalog json-ld sharded observation (shards={len(diff_payloads) or len(catalog_files)})",
    )

    error_rate = round(total_fetch_errors / max(total_targets, 1), 6)
    threshold_exceeded = error_rate > max_error_rate
    last_good_preserved = False

    if threshold_exceeded:
        if output_catalog.is_file() or baseline_catalog is not None:
            last_good_preserved = True
    else:
        if validate:
            resolved_schema = schema_path or (
                pathlib.Path(__file__).resolve().parent.parent
                / "schemas"
                / "datapan.source-rights.v1.schema.json"
            )
            gen.validate_against_schema(catalog, resolved_schema)
        output_catalog.parent.mkdir(parents=True, exist_ok=True)
        output_catalog.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    diff = compute_source_rights_diff(
        baseline_catalog,
        catalog,
        generated_at=now,
        fetch_errors=collected_errors,
        total_targets=total_targets,
        max_error_rate=max_error_rate,
        last_good_preserved=last_good_preserved,
    )
    if total_fetch_errors != len(collected_errors):
        diff["observation_stats"]["fetch_error_count"] = total_fetch_errors
        diff["observation_stats"]["error_rate"] = error_rate
        diff["status"] = "failed_error_threshold" if threshold_exceeded else "ok"
        diff["requires_review"] = bool(diff["requires_review"] or total_fetch_errors)

    output_diff.parent.mkdir(parents=True, exist_ok=True)
    output_diff.write_text(
        json.dumps(diff, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return (2 if threshold_exceeded else 0), diff


def run_collection_pipeline(
    *,
    registry_path: pathlib.Path | None,
    observations_input: pathlib.Path | None,
    baseline_path: pathlib.Path | None,
    output_catalog: pathlib.Path,
    output_diff: pathlib.Path,
    provider: str = "data.go.kr",
    schema_path: pathlib.Path | None = None,
    validate: bool = False,
    workers: int = 6,
    retries: int = 2,
    retry_delay: float = 0.8,
    timeout: float = 10.0,
    max_error_rate: float = 0.05,
    limit: int | None = None,
    spec_ids: set[str] | None = None,
    shard_index: int = 0,
    shard_count: int = 1,
    write_partial_catalog: bool = False,
    progress_interval: int = 0,
    generated_at: str | None = None,
    fetcher: Callable[[str], tuple[int, str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    gen = _load_generator_module()
    now = generated_at or _utc_now_iso()

    baseline_catalog: dict[str, Any] | None = None
    if baseline_path is not None and baseline_path.is_file():
        baseline_catalog = json.loads(baseline_path.read_text(encoding="utf-8"))

    fetch_errors: list[dict[str, Any]] = []
    if observations_input is not None:
        entries = gen.load_observations(
            observations_input, default_observed_at=now, provider=provider
        )
        total_targets = len(entries)
        observation_source = f"offline observations ({observations_input.name})"
    else:
        if registry_path is None:
            raise ValueError("Either --registry or --observations must be provided")
        targets = load_registry_targets(
            registry_path,
            spec_ids=spec_ids,
            limit=limit,
            shard_index=shard_index,
            shard_count=shard_count,
        )
        total_targets = len(targets)
        http_fn = fetcher or (lambda url: default_http_fetch(url, timeout=timeout))
        entries, fetch_errors = collect_observations(
            targets,
            observed_at=now,
            provider=provider,
            gen=gen,
            fetcher=http_fn,
            workers=workers,
            retries=retries,
            retry_delay=retry_delay,
            progress_interval=progress_interval,
        )
        observation_source = "data.go.kr catalog json-ld live observation"

    catalog = gen.build_source_rights_catalog(
        entries,
        provider=provider,
        generated_at=now,
        observation_source=observation_source,
    )

    error_rate = len(fetch_errors) / max(total_targets, 1)
    threshold_exceeded = error_rate > max_error_rate
    last_good_preserved = False

    if threshold_exceeded and not write_partial_catalog:
        # Fail closed: preserve existing last-good catalog if present.
        if output_catalog.is_file() or baseline_catalog is not None:
            last_good_preserved = True
    else:
        if validate:
            resolved_schema = schema_path or (
                pathlib.Path(__file__).resolve().parent.parent
                / "schemas"
                / "datapan.source-rights.v1.schema.json"
            )
            gen.validate_against_schema(catalog, resolved_schema)
        output_catalog.parent.mkdir(parents=True, exist_ok=True)
        output_catalog.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if threshold_exceeded and baseline_catalog is not None:
            last_good_preserved = True

    diff = compute_source_rights_diff(
        baseline_catalog,
        catalog,
        generated_at=now,
        fetch_errors=fetch_errors,
        total_targets=total_targets,
        max_error_rate=max_error_rate,
        last_good_preserved=last_good_preserved,
    )
    diff["shard"] = {
        "index": shard_index,
        "count": shard_count,
        "target_count": total_targets,
    }
    output_diff.parent.mkdir(parents=True, exist_ok=True)
    output_diff.write_text(
        json.dumps(diff, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return (2 if threshold_exceeded else 0), diff


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect data.go.kr JSON-LD source-rights metadata and emit change-detection diff."
    )
    parser.add_argument(
        "--registry",
        type=pathlib.Path,
        default=pathlib.Path("data/data-go-kr.registry.json"),
        help="Path to materialized data-go-kr.registry.json",
    )
    parser.add_argument(
        "--observations",
        type=pathlib.Path,
        default=None,
        help="Optional pre-collected JSON/JSONL observations file (offline replay mode)",
    )
    parser.add_argument(
        "--baseline",
        type=pathlib.Path,
        default=None,
        help="Optional previous datapan.source-rights.v1 catalog JSON for diffing",
    )
    parser.add_argument("--output-catalog", required=True, type=pathlib.Path)
    parser.add_argument("--output-diff", required=True, type=pathlib.Path)
    parser.add_argument("--provider", default="data.go.kr")
    parser.add_argument(
        "--schema",
        type=pathlib.Path,
        default=pathlib.Path("schemas/datapan.source-rights.v1.schema.json"),
    )
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--retry-delay", type=float, default=0.8)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--max-error-rate", type=float, default=0.05)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--write-partial-catalog", action="store_true")
    parser.add_argument("--progress-interval", type=int, default=0)
    parser.add_argument("--expected-shards", type=int, default=None)
    parser.add_argument(
        "--merge-shards",
        type=pathlib.Path,
        default=None,
        help="Merge partial shard outputs from this directory instead of collecting live",
    )
    parser.add_argument(
        "--spec-id",
        action="append",
        dest="spec_ids",
        default=None,
        help="Optional spec_id filter (repeatable)",
    )
    parser.add_argument("--generated-at", default=None)
    args = parser.parse_args(argv)

    if args.merge_shards is not None:
        exit_code, diff = merge_shard_outputs(
            args.merge_shards,
            baseline_path=args.baseline,
            output_catalog=args.output_catalog,
            output_diff=args.output_diff,
            provider=args.provider,
            schema_path=args.schema,
            validate=args.validate,
            max_error_rate=args.max_error_rate,
            generated_at=args.generated_at,
            expected_shards=args.expected_shards,
        )
    else:
        exit_code, diff = run_collection_pipeline(
            registry_path=args.registry if args.observations is None else None,
            observations_input=args.observations,
            baseline_path=args.baseline,
            output_catalog=args.output_catalog,
            output_diff=args.output_diff,
            provider=args.provider,
            schema_path=args.schema,
            validate=args.validate,
            workers=args.workers,
            retries=args.retries,
            retry_delay=args.retry_delay,
            timeout=args.timeout,
            max_error_rate=args.max_error_rate,
            limit=args.limit,
            spec_ids=set(args.spec_ids) if args.spec_ids else None,
            shard_index=args.shard_index,
            shard_count=args.shard_count,
            write_partial_catalog=args.write_partial_catalog,
            progress_interval=args.progress_interval,
            generated_at=args.generated_at,
        )
    print(
        json.dumps(
            {
                "status": diff["status"],
                "last_good_preserved": diff["last_good_preserved"],
                "requires_review": diff["requires_review"],
                "observation_stats": diff["observation_stats"],
                "change_counts": diff["change_counts"],
            },
            ensure_ascii=False,
        )
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
