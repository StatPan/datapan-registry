"""Offline candidate selection only; never used by the runtime batch producer."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from runtime_evidence_projection import (
    canonical_json,
    make_contract_binding,
    operation_contract,
    operation_manifest_index,
    upstream_operation_key,
)


# Pins the offline heuristic to the existing catalog verifier's auth and
# pagination/format vocabulary (d4226321, internal/datago/verification.go).
# Deliberately not copied: heuristic business values such as year=2024.
_AUTH_PARAMS = frozenset({"servicekey", "service_key", "apikey", "api_key", "authapikey", "auth_api_key", "authkey", "auth_key"})
_AUTH_DEFAULT_DENY = _AUTH_PARAMS | {"authorization", "proxy_authorization"}
_TRANSPORT_PARAMS = frozenset({
    "pageno", "page_no", "page", "pageindex", "page_index",
    "numofrows", "num_of_rows", "rows", "perpage", "per_page", "pagesize", "page_size", "limit",
    "type", "_type", "datatype", "data_type", "returntype", "return_type", "resulttype", "result_type",
})


def _source_raw(entry: dict[str, Any]) -> dict[str, Any]:
    source = entry.get("source")
    raw = source.get("raw") if isinstance(source, dict) else None
    return raw if isinstance(raw, dict) else {}


def _parameter_names(params: Any) -> set[str] | None:
    if not isinstance(params, list):
        return None
    names: set[str] = set()
    for param in params:
        name = param.get("name") if isinstance(param, dict) else None
        if not isinstance(name, str) or not name.strip():
            return None
        names.add(name.strip())
    return names


def _normalize_param(name: str) -> str:
    return name.lower().replace("-", "_").replace(" ", "_")


def _manifest_generator() -> Any:
    path = pathlib.Path(__file__).resolve().with_name("generate-data-go-kr-operation-manifest.py")
    spec = importlib.util.spec_from_file_location("data_go_kr_operation_manifest", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("canonical operation manifest generator is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _already_callable(dataset: dict[str, Any], operation: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Conservative predictor of existing CLI preflight, not a call authorization."""
    transport = entry.get("transport")
    endpoint = operation.get("endpoint")
    if (entry.get("protocol") != "REST" or not isinstance(transport, dict)
            or transport.get("method") != "GET" or not isinstance(endpoint, str)
            or transport.get("endpoint") != endpoint):
        return False
    try:
        url = urlsplit(endpoint)
    except ValueError:
        return False
    if re.search(r"[\x00-\x20\x7f]|%(?![0-9a-fA-F]{2})", endpoint):
        return False
    if (url.scheme != "https" or url.netloc.lower() not in {"apis.data.go.kr", "api.odcloud.kr"}
            or not url.path or url.query or url.fragment):
        return False
    dataset_raw, operation_raw = _source_raw(dataset), _source_raw(operation)
    raw = {**dataset_raw, **operation_raw}
    if str(raw.get("api_type", "")).strip().upper() != "REST" or str(raw.get("data_format", "")).strip().upper() == "WMS":
        return False
    for approval in ("is_confirmed_for_dev_nm", "is_confirmed_for_prod_nm"):
        # An operation-level auto value must not override a dataset-level hold.
        declared = [source[approval] for source in (dataset_raw, operation_raw) if approval in source]
        if not declared or any(not isinstance(value, str) or value.strip() != "자동승인" for value in declared):
            return False
    for value in (operation.get("method"), operation.get("http_method"), raw.get("method"), raw.get("http_method")):
        if value is not None and value != "GET":
            return False
    if dataset.get("smoke") is not None:
        # Smoke overrides are not covered by the existing operation binding.
        return False
    names = _parameter_names(operation.get("request_params"))
    requirements = entry.get("requirements")
    if names is None or len(names) != len(operation["request_params"]) or not isinstance(requirements, dict):
        return False
    if any(param.get("location") not in (None, "query") for param in operation["request_params"]):
        return False
    manifest_auth = requirements.get("auth_parameter_names")
    if not isinstance(manifest_auth, list) or not all(isinstance(name, str) for name in manifest_auth):
        return False
    defaults = operation.get("default_params", {})
    if not isinstance(defaults, dict) or not defaults.keys() <= names:
        return False
    canonical_auth = [param["name"] for param in operation["request_params"] if param.get("auth") is True]
    declared_auth = {_normalize_param(name.strip()) for name in canonical_auth + manifest_auth}
    if any(_normalize_param(name) in (declared_auth | _AUTH_DEFAULT_DENY)
           or not isinstance(value, str) or not value.strip() for name, value in defaults.items()):
        return False
    return all(_normalize_param(name) in (_AUTH_PARAMS | _TRANSPORT_PARAMS) or name in defaults for name in names)


@dataclass(frozen=True)
class OfflineSnapshot:
    queue: dict[str, Any]
    registry: list[dict[str, Any]]
    operation_manifest: dict[str, Any]
    registry_path: pathlib.Path
    queue_sha256: str
    registry_sha256: str
    manifest_sha256: str


def _read_snapshot_file(path: pathlib.Path) -> tuple[Any, str]:
    data = path.read_bytes()
    return json.loads(data), hashlib.sha256(data).hexdigest()


def load_offline_snapshot(
    queue_path: pathlib.Path, registry_path: pathlib.Path, operation_manifest_path: pathlib.Path,
) -> OfflineSnapshot:
    queue, queue_sha256 = _read_snapshot_file(queue_path)
    registry, registry_sha256 = _read_snapshot_file(registry_path)
    manifest, manifest_sha256 = _read_snapshot_file(operation_manifest_path)
    if not isinstance(queue, dict) or not isinstance(registry, list) or not isinstance(manifest, dict):
        raise ValueError("queue, registry or operation manifest input has the wrong shape")
    return OfflineSnapshot(queue, registry, manifest, registry_path, queue_sha256, registry_sha256, manifest_sha256)


def dataset_first_ring_offline(
    queue_path: pathlib.Path, registry_path: pathlib.Path, operation_manifest_path: pathlib.Path,
) -> list[dict[str, Any]]:
    return build_dataset_first_ring(load_offline_snapshot(queue_path, registry_path, operation_manifest_path))


def build_dataset_first_ring(inputs: OfflineSnapshot) -> list[dict[str, Any]]:
    """Rank one operation per dataset per depth, retaining callable prior skips.

    Selection does not override manifest eligibility or grant execution permission.
    """
    queue, registry, operation_manifest = inputs.queue, inputs.registry, inputs.operation_manifest
    registry_sha256, operation_manifest_sha256 = inputs.registry_sha256, inputs.manifest_sha256
    snapshot = operation_manifest.get("source_snapshot")
    if not isinstance(snapshot, dict) or snapshot.get("sha256") != registry_sha256:
        raise ValueError("operation manifest is not bound to the exact registry snapshot")
    rows = {}
    for row in queue["queue"]:
        if row["source_id"] != "data_go_kr" or row["classification"] == "unsupported_current_binding":
            continue
        key = row["identity_key"]
        if not key or key in rows:
            raise ValueError("queue identities must be non-empty and unique")
        rows[key] = row

    manifest = operation_manifest_index(operation_manifest)
    candidates = defaultdict(list)
    seen = set()
    for dataset in registry:
        dataset_id = str(dataset["id"])
        for index, operation in enumerate(dataset["operations"]):
            sequence = upstream_operation_key(operation)
            key = f"data_go_kr:{dataset_id}:{sequence or operation.get('name', '')}"
            if key not in rows:
                continue
            if key in seen:
                raise ValueError(f"ambiguous canonical registry identity: {key}")
            seen.add(key)
            row = rows[key]
            if (row["dataset_id"], row["operation"], row["operation_seq"]) != (dataset_id, operation["name"], sequence):
                raise ValueError(f"queue identity does not match canonical registry metadata: {key}")
            source = operation.get("source", {})
            if not isinstance(source, dict) or source.get("system") != "data.go.kr":
                continue
            entries = manifest.get((dataset_id, "data.go.kr", sequence or ""), [])
            if not sequence or len(entries) != 1 or not _already_callable(dataset, operation, entries[0]):
                continue
            candidates[dataset_id].append((dataset, operation, index, row, entries[0]))
    if missing := rows.keys() - seen:
        raise ValueError(f"queued identities missing from canonical registry: {sorted(missing)[:5]}")

    # Re-derive the candidate entries using the canonical producer, then compare
    # complete entries, including method evidence, requirements and derived IDs.
    generator = _manifest_generator()
    generator.REGISTRY = inputs.registry_path
    canonical = generator.build([
        {**group[0][0], "operations": [operation for _, operation, _, _, _ in group]}
        for group in candidates.values()
    ])
    if canonical["source_snapshot"].get("sha256") != registry_sha256:
        raise ValueError("canonical registry snapshot changed during preview")
    canonical_index = operation_manifest_index(canonical)
    datasets = defaultdict(list)
    for dataset_id, group in candidates.items():
        for dataset, operation, index, row, entry in group:
            expected = canonical_index.get((dataset_id, "data.go.kr", row["operation_seq"]), [])
            if len(expected) != 1 or canonical_json(entry) != canonical_json(expected[0]):
                continue
            contract = operation_contract(dataset, operation, index, entry)
            if contract["contract_complete"]:
                datasets[dataset_id].append({
                    **row,
                    "contract_binding": make_contract_binding(
                        contract, source_snapshot_sha256=registry_sha256,
                        operation_manifest_sha256=operation_manifest_sha256, identity_key=row["identity_key"],
                    ),
                })

    def preference(row: dict[str, Any]) -> tuple[bool, int, str]:
        return row.get("last_status") == "skipped", row["priority"], row["identity_key"]

    ranked = [
        (depth, row)
        for group in datasets.values()
        for depth, row in enumerate(sorted(group, key=preference))
    ]
    return [row for _, row in sorted(ranked, key=lambda item: (item[0], *preference(item[1])))]


def select_dataset_first_offline(
    ring: list[dict[str, Any]], *, rotation_seed: int, shard_index: int, shard_count: int, batch_size: int,
) -> list[dict[str, Any]]:
    """Take a disjoint shard of the rotating preview ring for a fixed seed."""
    if rotation_seed < 0 or shard_count < 1 or not 0 <= shard_index < shard_count or batch_size < 1:
        raise ValueError("invalid rotation or shard parameters")
    if shard_count * batch_size > len(ring):
        raise ValueError("all shards do not fit in the offline callable cohort")
    offset = ((rotation_seed * shard_count + shard_index) * batch_size) % len(ring)
    return [ring[(offset + i) % len(ring)] for i in range(batch_size)]
