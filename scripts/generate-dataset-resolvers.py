#!/usr/bin/env python3
"""Generate compact (~1KB) per-dataset JSON resolver payloads for SDK/Prefect/BYO consumers."""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
from collections import defaultdict
from typing import Any

import jsonschema


ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "reports/data-go-kr/operation-manifest.json"
DEFAULT_SCHEMA = ROOT / "schemas/datapan.dataset-resolver.v1.schema.json"
DEFAULT_OUTPUT_DIR = ROOT / ".datapan/resolvers/v1"
INDEX_SCHEMA_VERSION = "datapan.dataset-resolver-index.v1"
RESOLVER_SCHEMA_VERSION = "datapan.dataset-resolver.v1"
RESTRICTED_LICENSES = frozenset({"kogl_2", "kogl_4", "cc_by_nc_sa", "non_commercial"})


def _load_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _compact_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False).encode("utf-8")


def _pretty_json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def classify_distribution_policy(provider: str, rights: dict[str, Any] | None) -> str:
    """Fail-closed Zone A vs Zone B classification from observed upstream rights."""
    if provider == "portal.koreaconnect.kr" or not isinstance(rights, dict):
        return "byo_local_only"
    license_code = str(rights.get("license_code") or "").strip().lower()
    if (
        rights.get("commercial_ok") is True
        and rights.get("third_party_rights") is False
        and license_code not in RESTRICTED_LICENSES
    ):
        return "hosted_pack_ok"
    return "byo_local_only"


def _normalize_rights_map(source_rights_path: pathlib.Path | None) -> dict[str, dict[str, Any]]:
    if source_rights_path is None:
        return {}
    payload = _load_json(source_rights_path)
    out: dict[str, dict[str, Any]] = {}
    if isinstance(payload, dict) and isinstance(payload.get("entries"), list):
        for entry in payload["entries"]:
            if not isinstance(entry, dict):
                continue
            ds_id = str(entry.get("spec_id") or entry.get("dataset_id") or "").strip()
            if ds_id:
                out[ds_id] = entry
    elif isinstance(payload, dict) and isinstance(payload.get("datasets"), list):
        for ds in payload["datasets"]:
            if not isinstance(ds, dict):
                continue
            ds_id = str(ds.get("id") or ds.get("dataset_id") or "").strip()
            rights = ds.get("rights")
            if ds_id and isinstance(rights, dict):
                out[ds_id] = {**rights, "provider": ds.get("provider")}
    else:
        raise ValueError(f"unsupported source-rights format: {source_rights_path}")
    return out


def _clean_rights_block(rights: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(rights, dict):
        return {
            "commercial_ok": None,
            "derivative_ok": None,
            "third_party_rights": None,
            "license_code": None,
            "observed_at": None,
        }
    return {
        "commercial_ok": rights["commercial_ok"] if isinstance(rights.get("commercial_ok"), bool) else None,
        "derivative_ok": rights["derivative_ok"] if isinstance(rights.get("derivative_ok"), bool) else None,
        "third_party_rights": (
            rights["third_party_rights"] if isinstance(rights.get("third_party_rights"), bool) else None
        ),
        "license_code": str(rights["license_code"]) if rights.get("license_code") is not None else None,
        "observed_at": str(rights["observed_at"]) if rights.get("observed_at") is not None else None,
    }


def build_resolver_payloads(
    manifest: dict[str, Any],
    *,
    rights_by_dataset: dict[str, dict[str, Any]] | None = None,
    dataset_filter: set[str] | None = None,
    schema: dict[str, Any] | None = None,
) -> tuple[dict[str, bytes], dict[str, Any]]:
    """Build deterministic compact per-dataset JSON payloads and index metadata."""
    source_snapshot = manifest.get("source_snapshot") or {}
    source_sha = str(source_snapshot.get("sha256") or "")
    if len(source_sha) != 64:
        raise ValueError("operation-manifest lacks a 64-hex source_snapshot.sha256")

    rights_map = rights_by_dataset or {}
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for op in manifest.get("operations") or []:
        if not isinstance(op, dict):
            continue
        prov = op.get("provenance") or {}
        ds_id = str(prov.get("dataset_id") or "").strip()
        provider = str(prov.get("provider") or "data.go.kr").strip() or "data.go.kr"
        if not ds_id:
            continue
        if dataset_filter is not None and ds_id not in dataset_filter:
            continue
        transport = op.get("transport") or {}
        endpoint = str(transport.get("endpoint") or "").strip()
        if not endpoint.startswith(("http://", "https://")):
            continue
        protocol = str(op.get("protocol") or "").strip()
        if protocol not in {"REST", "SOAP"}:
            continue
        reqs = op.get("requirements") or {}
        grouped[(ds_id, provider)].append(
            {
                "operation_id": str(op["operation_id"]),
                "operation_name": str(prov.get("operation_name") or ""),
                "protocol": protocol,
                "method": transport.get("method"),
                "endpoint": endpoint,
                "auth_parameter_names": [str(x) for x in (reqs.get("auth_parameter_names") or [])],
                "approval_parameter_names": [str(x) for x in (reqs.get("approval_parameter_names") or [])],
            }
        )

    validator = (
        jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
        if schema is not None
        else None
    )

    dataset_bytes: dict[str, bytes] = {}
    index_entries: dict[str, dict[str, Any]] = {}
    total_ops = 0

    for (ds_id, provider) in sorted(grouped):
        ops = sorted(grouped[(ds_id, provider)], key=lambda item: item["operation_id"])
        raw_rights = rights_map.get(ds_id)
        effective_provider = str((raw_rights or {}).get("provider") or provider)
        payload = {
            "schema_version": RESOLVER_SCHEMA_VERSION,
            "dataset_id": ds_id,
            "provider": effective_provider,
            "source_registry_sha256": source_sha,
            "distribution_policy": classify_distribution_policy(effective_provider, raw_rights),
            "rights": _clean_rights_block(raw_rights),
            "operations": ops,
        }
        if validator is not None:
            validator.validate(payload)

        encoded = _compact_json_bytes(payload)
        rel_path = f"datasets/{ds_id}.json"
        dataset_bytes[rel_path] = encoded
        index_entries[ds_id] = {
            "path": rel_path,
            "bytes": len(encoded),
            "sha256": _sha256_bytes(encoded),
            "operation_count": len(ops),
            "distribution_policy": payload["distribution_policy"],
        }
        total_ops += len(ops)

    index_payload = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "source_registry_sha256": source_sha,
        "dataset_count": len(index_entries),
        "operation_count": total_ops,
        "datasets": index_entries,
    }
    return dataset_bytes, index_payload


def write_or_check(
    output_dir: pathlib.Path,
    dataset_bytes: dict[str, bytes],
    index_payload: dict[str, Any],
    *,
    check_only: bool,
) -> None:
    expected_files: dict[str, bytes] = {**dataset_bytes, "index.json": _pretty_json_bytes(index_payload)}
    if check_only:
        if not output_dir.is_dir():
            raise ValueError(f"resolver output directory does not exist: {output_dir}")
        actual_files = sorted(
            p.relative_to(output_dir).as_posix() for p in output_dir.rglob("*") if p.is_file()
        )
        expected_names = sorted(expected_files)
        if actual_files != expected_names:
            raise ValueError(
                f"resolver file set mismatch (actual={len(actual_files)}, expected={len(expected_names)})"
            )
        for rel_path, expected in expected_files.items():
            actual = (output_dir / rel_path).read_bytes()
            if actual != expected:
                raise ValueError(f"resolver payload drift: {rel_path}")
        return

    datasets_dir = output_dir / "datasets"
    datasets_dir.mkdir(parents=True, exist_ok=True)
    # Remove stale files under datasets/ only when writing a full/unfiltered set or replacing exact targets.
    existing = {p.relative_to(output_dir).as_posix() for p in output_dir.rglob("*") if p.is_file()}
    for stale in sorted(existing - set(expected_files)):
        (output_dir / stale).unlink()
    for rel_path, raw in expected_files.items():
        dest = output_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-manifest", type=pathlib.Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--source-rights", type=pathlib.Path, default=None)
    parser.add_argument("--output-dir", type=pathlib.Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--schema", type=pathlib.Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--dataset-id", action="append", default=[])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--validate", action="store_true")
    args = parser.parse_args(argv)

    manifest = _load_json(args.operation_manifest)
    rights_map = _normalize_rights_map(args.source_rights)
    dataset_filter = {item.strip() for item in args.dataset_id if item.strip()} or None
    schema = _load_json(args.schema) if args.validate else None

    dataset_bytes, index_payload = build_resolver_payloads(
        manifest,
        rights_by_dataset=rights_map,
        dataset_filter=dataset_filter,
        schema=schema,
    )
    write_or_check(args.output_dir, dataset_bytes, index_payload, check_only=args.check)
    verb = "ok" if args.check else "wrote"
    print(
        f"{verb} dataset resolvers (datasets={index_payload['dataset_count']}, "
        f"operations={index_payload['operation_count']}, out={args.output_dir})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
