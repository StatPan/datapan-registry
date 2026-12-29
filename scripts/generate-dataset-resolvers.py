#!/usr/bin/env python3
"""Generate compact (~1KB) per-dataset JSON resolver payloads for SDK/Prefect/BYO consumers."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import pathlib
import sys
import tarfile
from collections import defaultdict
from datetime import datetime
from typing import Any

import jsonschema

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from rights_inputs import parse_unique_json
from rights_snapshot import (
    check_time, load_join, load_unique_json, manifest_only_operations, restrict_expiry,
)
from source_legal_clearance import (  # noqa: E402
    DEFAULT_CLEARANCE_PATH,
    UNSET as CLEARANCE_UNSET,
    classify_distribution_policy as evaluate_distribution_policy,
)


ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "reports/data-go-kr/operation-manifest.json"
DEFAULT_SCHEMA = ROOT / "schemas/datapan.dataset-resolver.v1.schema.json"
DEFAULT_OUTPUT_DIR = ROOT / ".datapan/resolvers/v1"
DEFAULT_CLEARANCE = DEFAULT_CLEARANCE_PATH
INDEX_SCHEMA_VERSION = "datapan.dataset-resolver-index.v1"
RESOLVER_SCHEMA_VERSION = "datapan.dataset-resolver.v1"


def _load_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _compact_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False).encode("utf-8")


def _pretty_json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def classify_distribution_policy(
    provider: str,
    rights: dict[str, Any] | None,
    *,
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
    dataset: dict[str, Any] | None = None,
) -> str:
    """Fail-closed Zone A vs Zone B classification via policy/source-legal-clearance.v1.json."""
    return evaluate_distribution_policy(
        provider,
        rights,
        clearance_policy=clearance_policy,
        clearance_path=clearance_path,
        now=now,
        dataset=dataset,
    )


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
        **({"expires_at": rights["expires_at"]} if "expires_at" in rights else {}),
        "commercial_ok": rights["commercial_ok"] if isinstance(rights.get("commercial_ok"), bool) else None,
        "derivative_ok": rights["derivative_ok"] if isinstance(rights.get("derivative_ok"), bool) else None,
        "third_party_rights": (
            rights["third_party_rights"] if isinstance(rights.get("third_party_rights"), bool) else None
        ),
        "license_code": str(rights["license_code"]) if rights.get("license_code") is not None else None,
        "observed_at": str(rights["observed_at"]) if rights.get("observed_at") is not None else None,
    }


def build_resolver_payloads(
    manifest: dict[str, Any] | pathlib.Path,
    *,
    registry: pathlib.Path | bytes | None = None,
    rights_snapshot: pathlib.Path | None = None,
    rights_by_dataset: dict[str, dict[str, Any]] | None = None,
    dataset_filter: set[str] | None = None,
    schema: dict[str, Any] | None = None,
    clearance_policy: dict[str, Any] | None | object = CLEARANCE_UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
) -> tuple[dict[str, bytes], dict[str, Any]]:
    """Build deterministic compact per-dataset JSON payloads and index metadata."""
    if rights_by_dataset is not None:
        raise ValueError("detached rights map: original source-rights path and digest required")
    if registry is None:
        if rights_snapshot is not None:
            raise ValueError("rights require a registry")
        if isinstance(manifest, pathlib.Path):
            manifest = load_unique_json(manifest)
        rows, rights_map = None, {}
        admitted = manifest_only_operations(manifest)
    else:
        manifest, rows, admitted, _, rights_map = load_join(manifest, registry, rights_snapshot, now)
    source_sha = manifest["source_snapshot"]["sha256"]

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for op, ds_id, provider, _ in admitted:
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
                "operation_name": op["provenance"]["operation_name"],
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
        if ds_id in index_entries:
            raise ValueError("conflicting dataset providers")
        raw_rights = rights_map.get(ds_id)
        effective_provider = str((raw_rights or {}).get("provider") or provider)
        policy = classify_distribution_policy(
            provider,
            raw_rights,
            clearance_policy=clearance_policy,
            clearance_path=clearance_path,
            dataset=rows[ds_id] if rows is not None else None,
            now=now,
        )
        if policy == "hosted_pack_ok":
            # Preserve the earliest dataset, snapshot or observation deadline for archive checks.
            raw_rights = restrict_expiry(raw_rights, rows[ds_id])
        payload = {
            "schema_version": RESOLVER_SCHEMA_VERSION,
            "dataset_id": ds_id,
            "provider": effective_provider,
            "source_registry_sha256": source_sha,
            "distribution_policy": policy,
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


def _safe_archive_relpath(rel_path: str) -> str:
    if not rel_path or "\\" in rel_path:
        raise ValueError(f"unsafe resolver archive path: {rel_path!r}")
    posix = pathlib.PurePosixPath(rel_path)
    if posix.is_absolute() or ".." in posix.parts or "." in posix.parts:
        raise ValueError(f"unsafe resolver archive path: {rel_path!r}")
    return posix.as_posix()


def _validate_archive_dataset(validator, ds_id: str, entry: dict[str, Any], data: bytes) -> None:
    payload = parse_unique_json(data)
    try:
        validator.validate(payload)
    except jsonschema.ValidationError as exc:
        raise ValueError(f"invalid resolver schema for {ds_id}: {exc.message}") from exc
    if payload["dataset_id"] != ds_id or payload["distribution_policy"] != entry.get("distribution_policy"):
        raise ValueError(f"resolver archive index mismatch: {ds_id}")
    if payload["distribution_policy"] == "hosted_pack_ok":
        check_time(payload["rights"], "observed_at", None)
        if classify_distribution_policy(payload["provider"], payload["rights"]) != "hosted_pack_ok":
            raise ValueError(f"resolver archive lacks hosted clearance: {ds_id}")


def _archive_validator():
    return jsonschema.Draft202012Validator(_load_json(DEFAULT_SCHEMA), format_checker=jsonschema.FormatChecker())


def package_resolver_archive(output_dir: pathlib.Path, archive_path: pathlib.Path) -> dict[str, Any]:
    """Package generated per-dataset resolver files into a byte-deterministic .tar.gz."""
    index_file = output_dir / "index.json"
    if not index_file.is_file():
        raise ValueError(f"resolver index.json is missing in {output_dir}")
    index_bytes = index_file.read_bytes()
    index_payload = parse_unique_json(index_bytes)
    if not isinstance(index_payload, dict) or index_payload.get("schema_version") != INDEX_SCHEMA_VERSION:
        raise ValueError("unsupported dataset resolver index schema_version")
    datasets = index_payload.get("datasets")
    if not isinstance(datasets, dict):
        raise ValueError("resolver index.json is missing datasets map")

    validator = _archive_validator()
    member_names = ["index.json"]
    expected_sha_by_member: dict[str, str] = {}
    for ds_id, entry in sorted(datasets.items()):
        safe_id = _safe_archive_relpath(str(ds_id))
        if "/" in safe_id:
            raise ValueError(f"unsafe dataset_id in resolver index: {ds_id!r}")
        rel_path = f"datasets/{safe_id}.json"
        member_names.append(rel_path)
        if not isinstance(entry, dict) or not entry.get("sha256"):
            raise ValueError(f"resolver archive index entry missing sha256: {ds_id}")
        expected_sha_by_member[rel_path] = str(entry["sha256"])

    members: list[tuple[str, bytes]] = []
    for rel_path in sorted(set(member_names)):
        src = output_dir / rel_path
        if not src.is_file():
            raise ValueError(f"resolver member missing before archiving: {rel_path}")
        payload = src.read_bytes()
        expected_sha = expected_sha_by_member.get(rel_path)
        if expected_sha and _sha256_bytes(payload) != expected_sha:
            raise ValueError(f"resolver member SHA-256 mismatch before archiving: {rel_path}")
        if rel_path != "index.json":
            ds_id = pathlib.PurePosixPath(rel_path).stem
            _validate_archive_dataset(validator, ds_id, datasets[ds_id], payload)
        members.append((rel_path, payload))

    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with (
        archive_path.open("wb") as raw_out,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz_out,
        tarfile.open(fileobj=gz_out, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        for rel_path, payload in members:
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(payload)
            info.mtime = 0
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.type = tarfile.REGTYPE
            tf.addfile(info, io.BytesIO(payload))

    archive_bytes = archive_path.read_bytes()
    return {
        "archive_sha256": _sha256_bytes(archive_bytes),
        "archive_bytes": len(archive_bytes),
        "member_count": len(members),
    }


def check_resolver_archive(archive_path: pathlib.Path) -> dict[str, Any]:
    """Verify safety, completeness, and SHA-256 integrity of a packaged resolver archive."""
    if not archive_path.is_file():
        raise ValueError(f"resolver archive does not exist: {archive_path}")

    contents: dict[str, bytes] = {}
    with tarfile.open(archive_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                raise ValueError(f"resolver archive contains non-regular member: {member.name!r}")
            rel_path = _safe_archive_relpath(member.name)
            if rel_path in contents:
                raise ValueError(f"resolver archive contains duplicate member: {rel_path}")
            extracted = tf.extractfile(member)
            if extracted is None:
                raise ValueError(f"cannot read resolver archive member: {rel_path}")
            contents[rel_path] = extracted.read()

    if "index.json" not in contents:
        raise ValueError("resolver archive is missing index.json")
    index_payload = parse_unique_json(contents["index.json"])
    if not isinstance(index_payload, dict) or index_payload.get("schema_version") != INDEX_SCHEMA_VERSION:
        raise ValueError("unsupported dataset resolver index schema_version in archive")
    datasets = index_payload.get("datasets")
    if not isinstance(datasets, dict):
        raise ValueError("resolver archive index.json is missing datasets map")

    validator = _archive_validator()
    expected_paths = {"index.json"}
    for ds_id, entry in datasets.items():
        safe_id = _safe_archive_relpath(str(ds_id))
        if "/" in safe_id:
            raise ValueError(f"unsafe dataset_id in archive index: {ds_id!r}")
        rel_path = f"datasets/{safe_id}.json"
        expected_paths.add(rel_path)
        if rel_path not in contents:
            raise ValueError(f"resolver archive is missing member: {rel_path}")
        if not isinstance(entry, dict) or not entry.get("sha256"):
            raise ValueError(f"resolver archive index entry missing sha256: {ds_id}")
        if _sha256_bytes(contents[rel_path]) != entry["sha256"]:
            raise ValueError(f"resolver archive member SHA-256 mismatch: {rel_path}")

        _validate_archive_dataset(validator, ds_id, entry, contents[rel_path])

    extra_paths = sorted(set(contents) - expected_paths)
    if extra_paths:
        raise ValueError(f"resolver archive contains unexpected member: {extra_paths[0]}")

    return {
        "dataset_count": len(datasets),
        "operation_count": int(index_payload.get("operation_count") or 0),
        "member_count": len(contents),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-manifest", type=pathlib.Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--registry", type=pathlib.Path, help="Materialized registry for rights joins")
    parser.add_argument("--source-rights", type=pathlib.Path, default=None,
                        help="Source-rights JSON with trusted adjacent .sha256 digest")
    parser.add_argument("--clearance", type=pathlib.Path, default=DEFAULT_CLEARANCE)
    parser.add_argument("--output-dir", type=pathlib.Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--schema", type=pathlib.Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--dataset-id", action="append", default=[])
    parser.add_argument("--archive", type=pathlib.Path, default=None)
    parser.add_argument("--check-archive", type=pathlib.Path, default=None)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--validate", action="store_true")
    args = parser.parse_args(argv)

    if args.check_archive is not None:
        summary = check_resolver_archive(args.check_archive)
        print(
            f"ok dataset resolver archive (datasets={summary['dataset_count']}, "
            f"operations={summary['operation_count']}, members={summary['member_count']}, "
            f"path={args.check_archive})"
        )
        return 0

    manifest = args.operation_manifest
    registry = args.registry
    if args.source_rights and registry is None:
        registry = ROOT / "data/data-go-kr.registry.json"
    dataset_filter = {item.strip() for item in args.dataset_id if item.strip()} or None
    schema = _load_json(args.schema) if args.validate else None

    dataset_bytes, index_payload = build_resolver_payloads(
        manifest,
        registry=registry,
        rights_snapshot=args.source_rights,
        dataset_filter=dataset_filter,
        schema=schema,
        clearance_path=args.clearance,
    )
    write_or_check(args.output_dir, dataset_bytes, index_payload, check_only=args.check)
    verb = "ok" if args.check else "wrote"
    print(
        f"{verb} dataset resolvers (datasets={index_payload['dataset_count']}, "
        f"operations={index_payload['operation_count']}, out={args.output_dir})"
    )
    if args.archive is not None:
        pkg = package_resolver_archive(args.output_dir, args.archive)
        print(
            f"packaged dataset resolver archive (bytes={pkg['archive_bytes']}, "
            f"members={pkg['member_count']}, sha256={pkg['archive_sha256']}, "
            f"path={args.archive})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
