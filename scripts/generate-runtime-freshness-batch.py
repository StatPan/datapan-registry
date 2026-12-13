#!/usr/bin/env python3
"""Select a deterministic rotating queue slice and materialize a temporary registry."""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import pathlib
import re
import sys
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

import jsonschema

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from runtime_evidence_projection import canonical_json, file_sha256, make_contract_binding, operation_contract, operation_manifest_index, upstream_operation_key


DEFAULT_QUEUE = pathlib.Path("reports/runtime-freshness-queue.json")
DEFAULT_REGISTRY = pathlib.Path("data/data-go-kr.registry.json")
DEFAULT_SCHEMA = pathlib.Path("schemas/datapan.runtime-freshness-batch.v1.schema.json")
DEFAULT_OPERATION_MANIFEST = pathlib.Path("reports/data-go-kr/operation-manifest.json")


def load(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def operation_identity(dataset_id: str, operation: dict[str, Any]) -> str:
    sequence = upstream_operation_key(operation)
    suffix = sequence or str(operation.get("name", ""))
    return f"data_go_kr:{dataset_id}:{suffix}"


def select(queue: dict[str, Any], *, rotation_seed: int, shard_index: int, shard_count: int, batch_size: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if rotation_seed < 0 or shard_index < 0 or shard_count < 1 or shard_index >= shard_count or batch_size < 1:
        raise ValueError("invalid rotation or shard parameters")
    eligible = [
        row for row in queue.get("queue", [])
        if isinstance(row, dict)
        and row.get("source_id") == "data_go_kr"
        and row.get("classification") != "unsupported_current_binding"
    ]
    if not eligible:
        raise ValueError("freshness queue has no data_go_kr operations")
    if batch_size > len(eligible):
        raise ValueError("batch_size exceeds eligible operations")
    offset = ((rotation_seed * shard_count + shard_index) * batch_size) % len(eligible)
    end = offset + batch_size
    selected = eligible[offset:end] if end <= len(eligible) else eligible[offset:] + eligible[: end - len(eligible)]
    identities = [str(row.get("identity_key", "")) for row in selected]
    if not all(identities) or len(identities) != len(set(identities)):
        raise ValueError("selected queue identities must be non-empty and unique")
    selection = {"rotation_seed": rotation_seed, "shard_index": shard_index, "shard_count": shard_count, "batch_size": batch_size, "eligible_operations": len(eligible), "offset": offset, "selected_operations": len(selected), "wrapped": end > len(eligible)}
    return selected, selection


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


def dataset_first_ring_offline(
    queue_path: pathlib.Path, registry_path: pathlib.Path, operation_manifest_path: pathlib.Path,
) -> list[dict[str, Any]]:
    """Preview bound identities only; not wired to the executable batch CLI.

    Walk one candidate per dataset at each depth, preferring non-skips and
    then normal queue priority within the depth. Previously skipped but now
    plausible candidates remain in the ring. This does not override manifest
    eligibility or grant any permission to execute the selected operations.
    """
    queue = load(queue_path)
    registry_bytes = registry_path.read_bytes()
    registry_sha256 = hashlib.sha256(registry_bytes).hexdigest()
    registry = json.loads(registry_bytes)
    del registry_bytes
    manifest_bytes = operation_manifest_path.read_bytes()
    operation_manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    operation_manifest = json.loads(manifest_bytes)
    del manifest_bytes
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
            key = operation_identity(dataset_id, operation)
            if key not in rows:
                continue
            if key in seen:
                raise ValueError(f"ambiguous canonical registry identity: {key}")
            seen.add(key)
            row = rows[key]
            sequence = upstream_operation_key(operation)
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
    generator.REGISTRY = registry_path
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


def materialize(registry: list[Any], selected: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wanted = {str(row["identity_key"]) for row in selected}
    found: set[str] = set()
    output: list[dict[str, Any]] = []
    for raw_spec in registry:
        if not isinstance(raw_spec, dict) or not isinstance(raw_spec.get("operations"), list):
            raise ValueError("invalid canonical registry entry")
        dataset_id = str(raw_spec.get("id", ""))
        operations = []
        for operation in raw_spec["operations"]:
            if not isinstance(operation, dict):
                raise ValueError(f"{dataset_id}: invalid operation")
            identity = operation_identity(dataset_id, operation)
            if identity in wanted:
                found.add(identity)
                operations.append(copy.deepcopy(operation))
        if operations:
            spec = copy.deepcopy(raw_spec)
            spec["operations"] = operations
            output.append(spec)
    missing = sorted(wanted - found)
    if missing:
        raise ValueError(f"selected identities missing from canonical registry: {missing[:5]}")
    if sum(len(spec["operations"]) for spec in output) != len(selected):
        raise ValueError("materialized registry operation count mismatch")
    return output


def build(queue_path: pathlib.Path, registry_path: pathlib.Path, *, rotation_seed: int, shard_index: int, shard_count: int, batch_size: int, operation_manifest_path: pathlib.Path = DEFAULT_OPERATION_MANIFEST) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    queue, registry = load(queue_path), load(registry_path)
    operation_manifest = load(operation_manifest_path)
    if not isinstance(queue, dict) or not isinstance(registry, list):
        raise ValueError("queue or registry input has the wrong shape")
    if not isinstance(operation_manifest, dict):
        raise ValueError("operation manifest input must be an object")
    selected, selection = select(queue, rotation_seed=rotation_seed, shard_index=shard_index, shard_count=shard_count, batch_size=batch_size)
    batch_registry = materialize(registry, selected)
    registry_sha256 = file_sha256(registry_path)
    operation_manifest_sha256 = file_sha256(operation_manifest_path)
    snapshot = operation_manifest.get("source_snapshot")
    if not isinstance(snapshot, dict) or snapshot.get("sha256") != registry_sha256:
        raise ValueError("operation manifest is not bound to the exact registry snapshot")
    manifest_by_key = operation_manifest_index(operation_manifest)
    contract_by_key: dict[str, list[dict[str, Any]]] = {}
    for dataset in registry:
        if not isinstance(dataset, dict) or not isinstance(dataset.get("operations"), list):
            continue
        dataset_id = str(dataset.get("id", ""))
        for op_index, operation in enumerate(dataset["operations"]):
            if not isinstance(operation, dict):
                continue
            source = operation.get("source")
            source_system = str(source.get("system") or "data.go.kr") if isinstance(source, dict) else "data.go.kr"
            operation_key = upstream_operation_key(operation) or ""
            manifest_matches = manifest_by_key.get((dataset_id, source_system, operation_key), [])
            contract = operation_contract(dataset, operation, op_index, manifest_matches[0] if len(manifest_matches) == 1 else None)
            if len(manifest_matches) != 1:
                contract["contract_complete"] = False
                contract["incomplete_reasons"].append("missing_or_ambiguous_operation_manifest_identity")
            contract_by_key.setdefault(contract["identity_key"], []).append(contract)
    plan_operations = []
    for row in selected:
        item = {key: row.get(key) for key in ("identity_key", "dataset_id", "operation", "operation_seq", "classification", "priority")}
        matches = contract_by_key.get(str(row.get("identity_key")), [])
        contract = matches[0] if len(matches) == 1 else None
        binding = None
        if contract is not None and contract["contract_complete"]:
            binding = make_contract_binding(
                contract,
                source_snapshot_sha256=registry_sha256,
                operation_manifest_sha256=operation_manifest_sha256,
                identity_key=str(row["identity_key"]),
            )
        item["contract_binding"] = binding
        plan_operations.append(item)
    plan = {
        "schema_version": "datapan.runtime-freshness-batch.v1",
        "generated_at": queue["generated_at"],
        "queue": queue_path.as_posix(),
        "registry": registry_path.as_posix(),
        "registry_snapshot": {"source_sha256": registry_sha256, "operation_manifest_sha256": operation_manifest_sha256},
        "selection": selection,
        "operations": plan_operations,
    }
    return batch_registry, plan


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--queue", type=pathlib.Path, default=DEFAULT_QUEUE)
    parser.add_argument("--registry", type=pathlib.Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--operation-manifest", "--manifest", dest="operation_manifest", type=pathlib.Path, default=DEFAULT_OPERATION_MANIFEST)
    parser.add_argument("--schema", type=pathlib.Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--rotation-seed", type=int, required=True)
    parser.add_argument("--shard-index", type=int, required=True)
    parser.add_argument("--shard-count", type=int, required=True)
    parser.add_argument("--batch-size", type=int, required=True)
    parser.add_argument("--output-registry", type=pathlib.Path, required=True)
    parser.add_argument("--output-plan", type=pathlib.Path, required=True)
    args = parser.parse_args()
    try:
        registry, plan = build(args.queue, args.registry, rotation_seed=args.rotation_seed, shard_index=args.shard_index, shard_count=args.shard_count, batch_size=args.batch_size, operation_manifest_path=args.operation_manifest)
        errors = list(jsonschema.Draft202012Validator(load(args.schema), format_checker=jsonschema.FormatChecker()).iter_errors(plan))
        if errors:
            raise ValueError("; ".join(error.message for error in errors))
        args.output_registry.parent.mkdir(parents=True, exist_ok=True)
        args.output_plan.parent.mkdir(parents=True, exist_ok=True)
        args.output_registry.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        args.output_plan.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"status": "generated", **plan["selection"]}, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL runtime freshness batch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
