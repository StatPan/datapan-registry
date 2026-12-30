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
import hashlib
import http.client
import importlib.util
import json
import pathlib
import queue
import sys
import threading
import time
import urllib.parse
from datetime import UTC, datetime
from typing import Any, Callable

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import atomic_output
from rights_inputs import AmbiguousEvidence, parse_unique_json, unique_index

DIFF_SCHEMA_VERSION = "datapan.source-rights-diff.v1"
DEFAULT_USER_AGENT = "DatapanRegistrySourceRightsObserver/1.0 (+https://github.com/StatPan/datapan-registry)"
DEFAULT_REQUEST_TIMEOUT = 20.0
DEFAULT_CONNECT_TIMEOUT = 4.0
DEFAULT_READ_TIMEOUT = 10.0
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
DEFAULT_MAX_REDIRECTS = 3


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
    """Extract unique (spec_id, jsonld_url) targets from data-go-kr.registry.json."""
    if shard_count < 1:
        raise ValueError(f"shard_count must be >= 1, got {shard_count}")
    if shard_index < 0 or shard_index >= shard_count:
        raise ValueError(
            f"shard_index must satisfy 0 <= shard_index < shard_count ({shard_count}), got {shard_index}"
        )

    raw = parse_unique_json(registry_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        if raw.keys() not in ({"specs"}, {"services"}, {"entries"}):
            raise ValueError("expected exactly one registry section")
        raw = next(iter(raw.values()))
    if not isinstance(raw, list):
        raise ValueError(f"Unsupported registry container in {registry_path}")

    targets: list[dict[str, str]] = []
    for spec_id, item in unique_index(raw, "id").items():
        if spec_ids is not None and spec_id not in spec_ids:
            continue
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


def _remaining_seconds(deadline: float, phase: str) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"total wall-clock deadline exceeded during {phase}")
    return remaining


def default_http_fetch(
    url: str,
    *,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
) -> tuple[int, str]:
    """Fetch one HTTP(S) URL with bounded connect, read, total deadline, and body size."""
    if timeout <= 0:
        raise ValueError(f"timeout must be > 0, got {timeout}")
    if connect_timeout <= 0:
        raise ValueError(f"connect_timeout must be > 0, got {connect_timeout}")
    if read_timeout <= 0:
        raise ValueError(f"read_timeout must be > 0, got {read_timeout}")
    if max_response_bytes <= 0:
        raise ValueError(f"max_response_bytes must be > 0, got {max_response_bytes}")

    deadline = time.monotonic() + timeout
    current_url = url
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/json, application/ld+json;q=0.9, */*;q=0.1",
        "Connection": "close",
    }

    for redirect_count in range(DEFAULT_MAX_REDIRECTS + 1):
        parsed = urllib.parse.urlsplit(current_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Unsupported URL: {current_url}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        remaining = _remaining_seconds(deadline, "connect")
        connection_timeout = max(0.001, min(connect_timeout, remaining))
        connection_cls = (
            http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        )
        conn = connection_cls(parsed.hostname, port, timeout=connection_timeout)
        try:
            try:
                conn.connect()
            except TimeoutError as exc:
                raise TimeoutError(
                    f"connect_timeout exceeded after {connection_timeout:.3f}s"
                ) from exc

            remaining = _remaining_seconds(deadline, "request")
            if conn.sock is not None:
                conn.sock.settimeout(max(0.001, min(read_timeout, remaining)))
            conn.request("GET", path, headers=headers)

            remaining = _remaining_seconds(deadline, "response headers")
            if conn.sock is not None:
                conn.sock.settimeout(max(0.001, min(read_timeout, remaining)))
            try:
                response = conn.getresponse()
            except TimeoutError as exc:
                raise TimeoutError(
                    f"read_timeout exceeded waiting for response headers ({read_timeout:.3f}s)"
                ) from exc

            status = int(response.status)
            if status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if location and redirect_count < DEFAULT_MAX_REDIRECTS:
                    current_url = urllib.parse.urljoin(current_url, location)
                    continue
                raise ValueError(
                    f"redirect limit exceeded ({DEFAULT_MAX_REDIRECTS}) for {url}"
                )

            content_length_header = response.getheader("Content-Length")
            if content_length_header:
                try:
                    content_length = int(content_length_header)
                except ValueError:
                    content_length = None
                if content_length is not None and content_length > max_response_bytes:
                    raise ValueError(
                        f"response exceeds max_response_bytes: "
                        f"{content_length} > {max_response_bytes}"
                    )

            chunks: list[bytes] = []
            total = 0
            while True:
                remaining = _remaining_seconds(deadline, "response body")
                if conn.sock is not None:
                    conn.sock.settimeout(max(0.001, min(read_timeout, remaining)))
                try:
                    chunk = response.read1(min(65536, max_response_bytes + 1 - total))
                except TimeoutError as exc:
                    raise TimeoutError(
                        f"read_timeout exceeded reading response body ({read_timeout:.3f}s)"
                    ) from exc
                if not chunk:
                    break
                total += len(chunk)
                if total > max_response_bytes:
                    raise ValueError(
                        f"response exceeds max_response_bytes: {total} > {max_response_bytes}"
                    )
                chunks.append(chunk)

            return status, b"".join(chunks).decode("utf-8", errors="replace")
        finally:
            conn.close()
    raise ValueError(f"redirect limit exceeded ({DEFAULT_MAX_REDIRECTS}) for {url}")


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
                payload = parse_unique_json(body)
                if not isinstance(payload, dict):
                    raise AmbiguousEvidence("JSON-LD response root is not a JSON object")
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
        except AmbiguousEvidence:
            # Deterministic evidence failure: never retry for a more favorable response.
            raise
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


def _observe_target_with_hard_timeout(
    target: dict[str, str],
    *,
    observed_at: str,
    provider: str,
    gen: Any,
    fetcher: Callable[[str], tuple[int, str]],
    retries: int,
    retry_delay: float,
    target_hard_timeout: float | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if target_hard_timeout is None or target_hard_timeout <= 0:
        return observe_single_spec(
            target,
            observed_at=observed_at,
            provider=provider,
            gen=gen,
            fetcher=fetcher,
            retries=retries,
            retry_delay=retry_delay,
        )

    result_queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=2)

    def runner() -> None:
        try:
            result_queue.put(
                (
                    "result",
                    observe_single_spec(
                        target,
                        observed_at=observed_at,
                        provider=provider,
                        gen=gen,
                        fetcher=fetcher,
                        retries=retries,
                        retry_delay=retry_delay,
                    ),
                )
            )
        except BaseException as exc:  # pragma: no cover - defensive boundary
            result_queue.put(("exception", exc))

    thread = threading.Thread(
        target=runner,
        name=f"source-rights-{target['spec_id']}",
        daemon=True,
    )
    thread.start()
    try:
        kind, payload = result_queue.get(timeout=target_hard_timeout)
    except queue.Empty:
        return None, {
            "spec_id": target["spec_id"],
            "source_url": target["source_url"],
            "http_status": None,
            "error": f"target_hard_timeout: exceeded {target_hard_timeout}s",
        }
    if kind == "exception":
        if isinstance(payload, AmbiguousEvidence):
            raise payload
        return None, {
            "spec_id": target["spec_id"],
            "source_url": target["source_url"],
            "http_status": None,
            "error": f"{type(payload).__name__}: {payload}",
        }
    return payload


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
    progress_interval_seconds: float = 0.0,
    progress_stream: Any | None = None,
    target_hard_timeout: float | None = None,
    connectivity_failure_min_samples: int = 0,
    quarantine_ambiguous: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    targets = list(unique_index(targets, "spec_id").values())
    entries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    started = time.monotonic()
    stream = progress_stream if progress_stream is not None else sys.stderr
    state_lock = threading.Lock()
    print_lock = threading.Lock()
    state: dict[str, Any] = {
        "completed": 0,
        "observed_entries": 0,
        "fetch_errors": 0,
        "active": {},
        "last_error": None,
        "aborted": False,
    }

    def emit_progress(force: bool = False) -> None:
        with state_lock:
            completed = int(state["completed"])
            observed = int(state["observed_entries"])
            fetch_error_count = int(state["fetch_errors"])
            active_snapshot = {
                spec_id: dict(info) for spec_id, info in state["active"].items()
            }
            last_error = state["last_error"]
            aborted = bool(state["aborted"])
        if not force:
            if progress_interval <= 0 or completed <= 0:
                return
            if completed % progress_interval != 0 and completed != len(targets):
                return
        now = time.monotonic()
        active_rows = [
            {
                "spec_id": spec_id,
                "source_url": info["source_url"],
                "elapsed_seconds": round(now - info["started"], 1),
            }
            for spec_id, info in active_snapshot.items()
        ]
        active_rows.sort(key=lambda row: row["elapsed_seconds"], reverse=True)
        payload: dict[str, Any] = {
            "completed": completed,
            "total": len(targets),
            "observed_entries": observed,
            "fetch_errors": fetch_error_count,
            "elapsed_seconds": round(now - started, 1),
            "active_targets": active_rows[:5],
            "last_error": last_error,
        }
        if aborted:
            payload["aborted"] = "connectivity_failure"
        with print_lock:
            print(
                json.dumps({"source_rights_progress": payload}, ensure_ascii=False),
                file=stream,
                flush=True,
            )

    heartbeat_stop = threading.Event()
    heartbeat_thread: threading.Thread | None = None
    if progress_interval_seconds > 0:

        def heartbeat_loop() -> None:
            while not heartbeat_stop.wait(progress_interval_seconds):
                emit_progress(force=True)

        heartbeat_thread = threading.Thread(
            target=heartbeat_loop,
            name="source-rights-progress",
            daemon=True,
        )
        heartbeat_thread.start()

    def execute_target(
        target: dict[str, str],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        spec_id = target["spec_id"]
        with state_lock:
            state["active"][spec_id] = {
                "started": time.monotonic(),
                "source_url": target["source_url"],
            }
        try:
            return _observe_target_with_hard_timeout(
                target,
                observed_at=observed_at,
                provider=provider,
                gen=gen,
                fetcher=fetcher,
                retries=retries,
                retry_delay=retry_delay,
                target_hard_timeout=target_hard_timeout,
            )
        except AmbiguousEvidence:
            if not quarantine_ambiguous:
                raise
            # Only the requested identity is trusted. A rejected response is not
            # a connectivity failure and must never supply any rights fields.
            return gen.normalize_observation_record(
                {"spec_id": spec_id, "source_url": target["source_url"], "fetch_status": "error"},
                default_observed_at=observed_at,
                provider=provider,
            ), None
        finally:
            with state_lock:
                state["active"].pop(spec_id, None)

    def record_result(
        entry: dict[str, Any] | None,
        err: dict[str, Any] | None,
    ) -> int:
        with state_lock:
            if entry is not None:
                entries.append(entry)
                state["observed_entries"] = len(entries)
            if err is not None:
                errors.append(err)
                state["fetch_errors"] = len(errors)
                state["last_error"] = dict(err)
            state["completed"] = int(state["completed"]) + 1
            completed = int(state["completed"])
        emit_progress()
        return completed

    def should_abort(completed: int) -> bool:
        return (
            connectivity_failure_min_samples > 0
            and completed >= connectivity_failure_min_samples
            and len(entries) == 0
            and len(errors) == completed
        )

    aborted = False
    try:
        if workers <= 1 or len(targets) <= 1:
            for target in targets:
                entry, err = execute_target(target)
                completed = record_result(entry, err)
                if should_abort(completed):
                    aborted = True
                    with state_lock:
                        state["aborted"] = True
                    break
        else:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
            futures = [pool.submit(execute_target, target) for target in targets]
            try:
                for future in concurrent.futures.as_completed(futures):
                    entry, err = future.result()
                    completed = record_result(entry, err)
                    if should_abort(completed):
                        aborted = True
                        with state_lock:
                            state["aborted"] = True
                        for pending in futures:
                            pending.cancel()
                        break
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
    finally:
        heartbeat_stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=5)
    if aborted or progress_interval_seconds > 0:
        emit_progress(force=True)

    unique_index(entries, "spec_id")
    entries.sort(key=lambda row: (row["provider"], row["spec_id"]))
    errors.sort(key=lambda row: row["spec_id"])
    return entries, errors


def _catalog_entries(catalog):
    entries = catalog.get("entries") if isinstance(catalog, dict) else None
    if not isinstance(entries, list):
        raise ValueError("expected source-rights entries")
    unique_index(entries, "spec_id")
    if catalog.get("entry_count", len(entries)) != len(entries):
        raise ValueError("inconsistent source-rights entry count")
    return entries


def _read_catalog(path):
    catalog = parse_unique_json(path.read_bytes())
    _catalog_entries(catalog)
    return catalog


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
    fetch_error_count: int | None = None,
) -> dict[str, Any]:
    """Compare baseline vs current datapan.source-rights.v1 catalogs."""
    errors = list(fetch_errors or [])
    curr_entries = {_entry_key(e): e for e in _catalog_entries(current_catalog)}
    prev_entries = (
        {_entry_key(e): e for e in _catalog_entries(baseline_catalog)}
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

    # Error entries are already observed, unlike transport failures. Count them
    # once in the guard, never in the missing-target or retry accounting.
    failures = len(errors) if fetch_error_count is None else fetch_error_count
    denom = total_targets if total_targets is not None else len(curr_entries) + failures
    if failures < len(errors) or len(curr_entries) + failures != denom:
        raise ValueError("inconsistent source-rights error counts")
    rejected = [row for row in curr_entries.values() if row.get("fetch_status") == "error"]
    regressions = sum(prev_entries.get(_entry_key(row), {}).get("fetch_status") == "ok"
                      for row in rejected)
    error_rate = (failures + len(rejected)) / max(denom, 1)
    threshold_exceeded = error_rate > max_error_rate
    status = "failed_error_threshold" if threshold_exceeded else "ok"

    requires_review = bool(
        threshold_exceeded
        or commercial_regressions
        or removed_404
        or license_changed
        or failures
        or rejected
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
            "fetch_error_count": failures,
            "quarantined_ambiguous_count": len(rejected),
            "error_rate": error_rate,
            "max_error_rate": max_error_rate,
        },
        "change_counts": {
            "added": len(added),
            "ok_to_error": regressions,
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
        "quarantined_ambiguous": [
            {"spec_id": row["spec_id"], "source_url": row.get("source_url"),
             "reason": "ambiguous_evidence"}
            for row in rejected[:200]
        ],
        "fetch_errors": errors[:200],
    }


def _write_catalog(path: pathlib.Path, catalog: dict, *, complete: bool) -> None:
    raw = (json.dumps(catalog, ensure_ascii=False, indent=2) + "\n").encode()
    pin = path.with_name(path.name + ".sha256")
    digest = (hashlib.sha256(raw).hexdigest() + "\n").encode("ascii")
    # A pinned path names one immutable generation. Reserve its digest first:
    # interruption leaves either no catalog or the exact producer bytes. A
    # different refresh needs a fresh directory, as in the scheduled workflow.
    with atomic_output.locked_directory(path.parent) as directory:
        if pin.is_symlink() or path.is_symlink():
            raise ValueError("expected regular source-rights files")
        if pin.exists():
            if not complete or pin.read_bytes() != digest:
                raise ValueError("cannot replace pinned source rights")
        elif complete:
            if path.exists():
                raise ValueError("expected a fresh source-rights output")
            atomic_output.write_locked(pin, digest, directory)
        atomic_output.write_locked(path, raw, directory)


def list_incomplete_shards(shard_root: pathlib.Path, expected_shards: int) -> list[int]:
    """Return shard indices whose downloaded artifact is missing, malformed, or aborted."""
    if expected_shards < 1:
        raise ValueError(f"expected_shards must be >= 1, got {expected_shards}")
    valid_by_index: dict[int, list[pathlib.Path]] = {
        index: [] for index in range(expected_shards)
    }
    owners: dict[str, int] = {}
    overlaps: set[int] = set()
    if shard_root.is_dir():
        for diff_file in sorted(shard_root.rglob("source-rights-diff.v1.json")):
            try:
                payload = parse_unique_json(diff_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            shard = payload.get("shard")
            if not isinstance(shard, dict):
                continue
            index = shard.get("index")
            count = shard.get("count")
            target_count = shard.get("target_count")
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or index < 0
                or index >= expected_shards
                or count != expected_shards
                or shard.get("status") != "complete"
                or isinstance(target_count, bool)
                or not isinstance(target_count, int)
                or target_count < 0
            ):
                continue
            stats = payload.get("observation_stats") or {}
            try:
                total_targets = int(stats.get("total_targets") or 0)
                observed = int(stats.get("observed_entries") or 0)
                fetch_errors = int(stats.get("fetch_error_count") or 0)
            except (TypeError, ValueError):
                continue
            if total_targets != target_count or observed + fetch_errors != total_targets:
                continue
            catalog_file = diff_file.parent / "data-go-kr.source-rights.v1.json"
            if not catalog_file.is_file():
                continue
            try:
                catalog = _read_catalog(catalog_file)
            except (OSError, ValueError):
                continue
            entries = catalog["entries"]
            if catalog.get("entry_count") != observed:
                continue
            # Retrying a complete shard with only deterministic rejections
            # cannot repair it. Merge still enforces the global error budget.
            if payload.get("status") != "ok" and not (
                payload.get("status") == "failed_error_threshold"
                and fetch_errors == 0
                and any(row.get("fetch_status") == "error" for row in entries)
            ):
                continue
            for entry in entries:
                owner = owners.setdefault(entry["spec_id"], index)
                if owner != index:
                    overlaps.update((owner, index))
            valid_by_index[index].append(diff_file)
    return [index for index in range(expected_shards) if index in overlaps or len(valid_by_index[index]) != 1]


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
        baseline_catalog = _read_catalog(baseline_path)

    catalog_files = sorted(shard_root.rglob("data-go-kr.source-rights.v1.json"))
    diff_files = sorted(shard_root.rglob("source-rights-diff.v1.json"))
    if not catalog_files and not diff_files:
        raise ValueError(f"No shard catalog or diff files found under {shard_root}")

    diff_payloads: list[dict[str, Any]] = []
    for diff_file in diff_files:
        diff_payload = parse_unique_json(diff_file.read_text(encoding="utf-8"))
        if expected_shards is not None:
            shard = diff_payload.get("shard")
            if not isinstance(shard, dict):
                raise ValueError(f"Shard metadata missing in diff: {diff_file}")
            index = shard.get("index")
            count = shard.get("count")
            target_count = shard.get("target_count")
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or isinstance(count, bool)
                or not isinstance(count, int)
                or isinstance(target_count, bool)
                or not isinstance(target_count, int)
                or target_count < 0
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
            if shard.get("status") != "complete":
                raise ValueError(
                    f"Shard status is not complete in {diff_file}: {shard.get('status')!r}"
                )
            stats = diff_payload.get("observation_stats") or {}
            stats_total = int(stats.get("total_targets") or 0)
            observed = int(stats.get("observed_entries") or 0)
            fetch_errors = int(stats.get("fetch_error_count") or 0)
            if stats_total != target_count:
                raise ValueError(
                    f"Shard target count mismatch in {diff_file}: "
                    f"metadata {target_count}, stats {stats_total}"
                )
            if observed + fetch_errors != stats_total:
                raise ValueError(
                    f"Incomplete shard counts in {diff_file}: "
                    f"observed {observed} + errors {fetch_errors} != {stats_total}"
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

    entries = []
    stats_by_dir = {path.parent: doc.get("observation_stats", {})
                    for path, doc in zip(diff_files, diff_payloads, strict=True)}
    for catalog_file in catalog_files:
        payload = _read_catalog(catalog_file)
        if expected_shards is not None:
            observed = stats_by_dir[catalog_file.parent].get("observed_entries")
            if observed is None or payload.get("entry_count") != observed:
                raise ValueError("inconsistent shard observation count")
        entries.extend(payload["entries"])

    total_targets = 0
    total_fetch_errors = 0
    collected_errors: list[dict[str, Any]] = []
    for diff_payload in diff_payloads:
        stats = diff_payload.get("observation_stats") or {}
        total_targets += int(stats.get("total_targets") or 0)
        total_fetch_errors += int(stats.get("fetch_error_count") or 0)
        collected_errors.extend(diff_payload.get("fetch_errors") or [])

    if total_targets == 0:
        total_targets = len(entries) + total_fetch_errors

    catalog = gen.build_source_rights_catalog(
        entries,
        provider=provider,
        generated_at=now,
        observation_source=f"data.go.kr catalog json-ld sharded observation (shards={len(diff_payloads) or len(catalog_files)})",
    )

    diff = compute_source_rights_diff(
        baseline_catalog, catalog, generated_at=now, fetch_errors=collected_errors,
        fetch_error_count=total_fetch_errors, total_targets=total_targets, max_error_rate=max_error_rate,
    )
    threshold_exceeded = diff["status"] == "failed_error_threshold"
    if threshold_exceeded:
        diff["last_good_preserved"] = output_catalog.is_file() or baseline_catalog is not None
    else:
        if validate:
            resolved_schema = schema_path or (
                pathlib.Path(__file__).resolve().parent.parent
                / "schemas"
                / "datapan.source-rights.v1.schema.json"
            )
            gen.validate_against_schema(catalog, resolved_schema)
        output_catalog.parent.mkdir(parents=True, exist_ok=True)
        _write_catalog(output_catalog, catalog, complete=expected_shards is not None)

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
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    target_hard_timeout: float | None = None,
    connectivity_failure_min_samples: int = 20,
    max_error_rate: float = 0.05,
    limit: int | None = None,
    spec_ids: set[str] | None = None,
    shard_index: int = 0,
    shard_count: int = 1,
    write_partial_catalog: bool = False,
    quarantine_ambiguous: bool = False,
    progress_interval: int = 0,
    progress_interval_seconds: float = 0.0,
    progress_stream: Any | None = None,
    generated_at: str | None = None,
    fetcher: Callable[[str], tuple[int, str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    gen = _load_generator_module()
    now = generated_at or _utc_now_iso()
    if target_hard_timeout is not None and target_hard_timeout <= 0:
        raise ValueError(f"target_hard_timeout must be > 0, got {target_hard_timeout}")
    if target_hard_timeout is None:
        backoff = sum(
            min(retry_delay * (2**attempt), 8.0) for attempt in range(max(retries, 0))
        )
        target_hard_timeout = round((retries + 1) * timeout + backoff + 5.0, 3)

    baseline_catalog: dict[str, Any] | None = None
    if baseline_path is not None and baseline_path.is_file():
        baseline_catalog = _read_catalog(baseline_path)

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
        http_fn = fetcher or (
            lambda url: default_http_fetch(
                url,
                timeout=timeout,
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
                max_response_bytes=max_response_bytes,
            )
        )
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
            progress_interval_seconds=progress_interval_seconds,
            progress_stream=progress_stream,
            target_hard_timeout=target_hard_timeout,
            connectivity_failure_min_samples=connectivity_failure_min_samples,
            quarantine_ambiguous=quarantine_ambiguous,
        )
        observation_source = "data.go.kr catalog json-ld live observation"

    catalog = gen.build_source_rights_catalog(
        entries,
        provider=provider,
        generated_at=now,
        observation_source=observation_source,
    )

    unprocessed_targets = max(total_targets - (len(entries) + len(fetch_errors)), 0)
    diff = compute_source_rights_diff(
        baseline_catalog, catalog, generated_at=now, fetch_errors=fetch_errors,
        fetch_error_count=len(fetch_errors) + unprocessed_targets,
        total_targets=total_targets, max_error_rate=max_error_rate,
    )
    threshold_exceeded = diff["status"] == "failed_error_threshold"
    if threshold_exceeded:
        diff["last_good_preserved"] = baseline_catalog is not None or output_catalog.is_file()
    if not threshold_exceeded or (write_partial_catalog and not output_catalog.exists()):
        if validate:
            resolved_schema = schema_path or (
                pathlib.Path(__file__).resolve().parent.parent
                / "schemas"
                / "datapan.source-rights.v1.schema.json"
            )
            gen.validate_against_schema(catalog, resolved_schema)
        output_catalog.parent.mkdir(parents=True, exist_ok=True)
        complete = (not threshold_exceeded and not unprocessed_targets and shard_count == 1
                    and not write_partial_catalog and limit is None and spec_ids is None
                    and observations_input is None)
        _write_catalog(output_catalog, catalog, complete=complete)
    diff["shard"] = {
        "index": shard_index,
        "count": shard_count,
        "target_count": total_targets,
        "status": "aborted_connectivity" if unprocessed_targets > 0 else "complete",
        "unprocessed_targets": unprocessed_targets,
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
    parser.add_argument("--output-catalog", type=pathlib.Path)
    parser.add_argument("--output-diff", type=pathlib.Path)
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
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_REQUEST_TIMEOUT,
        help="Total wall-clock deadline per HTTP request in seconds",
    )
    parser.add_argument("--connect-timeout", type=float, default=DEFAULT_CONNECT_TIMEOUT)
    parser.add_argument("--read-timeout", type=float, default=DEFAULT_READ_TIMEOUT)
    parser.add_argument("--max-response-bytes", type=int, default=DEFAULT_MAX_RESPONSE_BYTES)
    parser.add_argument("--target-hard-timeout", type=float, default=None)
    parser.add_argument("--connectivity-failure-min-samples", type=int, default=20)
    parser.add_argument("--max-error-rate", type=float, default=0.05)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--write-partial-catalog", action="store_true")
    parser.add_argument("--quarantine-ambiguous", action="store_true",
                        help="Record ambiguous live responses as ineligible errors without retrying.")
    parser.add_argument("--progress-interval", type=int, default=0)
    parser.add_argument("--progress-interval-seconds", type=float, default=0.0)
    parser.add_argument("--expected-shards", type=int, default=None)
    parser.add_argument(
        "--list-incomplete-shards",
        type=pathlib.Path,
        default=None,
        help="List shard indices whose downloaded artifact is missing, malformed, or aborted",
    )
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

    if args.list_incomplete_shards is not None:
        if args.expected_shards is None:
            parser.error("--expected-shards is required with --list-incomplete-shards")
        incomplete = list_incomplete_shards(
            args.list_incomplete_shards, args.expected_shards
        )
        print(json.dumps({"incomplete_shards": incomplete}, ensure_ascii=False))
        return 0

    if args.output_catalog is None or args.output_diff is None:
        parser.error("--output-catalog and --output-diff are required")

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
            connect_timeout=args.connect_timeout,
            read_timeout=args.read_timeout,
            max_response_bytes=args.max_response_bytes,
            target_hard_timeout=args.target_hard_timeout,
            connectivity_failure_min_samples=args.connectivity_failure_min_samples,
            max_error_rate=args.max_error_rate,
            limit=args.limit,
            spec_ids=set(args.spec_ids) if args.spec_ids else None,
            shard_index=args.shard_index,
            shard_count=args.shard_count,
            write_partial_catalog=args.write_partial_catalog,
            quarantine_ambiguous=args.quarantine_ambiguous,
            progress_interval=args.progress_interval,
            progress_interval_seconds=args.progress_interval_seconds,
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
