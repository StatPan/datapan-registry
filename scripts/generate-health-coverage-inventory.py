#!/usr/bin/env python3
"""Generate a machine-readable health coverage inventory for datapan-health.

Joins `sources/*.json`, `data/data-go-kr.registry.json`,
`policy/source-legal-clearance.v1.json`, and `reports/health-probe-catalog.json`
into `data/health-coverage-inventory.json` so `datapan-health` can compare every
registered dataset/source against actual health probing without hiding gaps.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
from collections import Counter
from typing import Any

SCHEMA_VERSION = "datapan.health-coverage-inventory.v1"
DEFAULT_OUTPUT = pathlib.Path("data/health-coverage-inventory.json")


def _sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_clearance_by_source(clearance_path: pathlib.Path) -> dict[str, dict[str, Any]]:
    payload = json.loads(clearance_path.read_text(encoding="utf-8"))
    return {
        str(entry["source_id"]): entry
        for entry in payload.get("sources", [])
        if isinstance(entry, dict) and entry.get("source_id")
    }


def _load_probed_dataset_ids(probe_catalog_path: pathlib.Path) -> set[str]:
    if not probe_catalog_path.is_file():
        return set()
    payload = json.loads(probe_catalog_path.read_text(encoding="utf-8"))
    probed: set[str] = set()
    for entry in payload.get("entries", []):
        if not isinstance(entry, dict):
            continue
        aliases = entry.get("aliases") if isinstance(entry.get("aliases"), dict) else {}
        dataset_id = str(aliases.get("dataset_id") or "").strip()
        if dataset_id:
            probed.add(dataset_id)
    return probed


def _public_scope_for_source(clearance: dict[str, Any] | None) -> str:
    if not clearance:
        return "unreviewed_byo_local"
    status = str(clearance.get("clearance_status") or "unreviewed")
    modes = clearance.get("allowed_delivery_modes") or []
    allowed_lics = (clearance.get("allowed_rights_scope") or {}).get("allowed_licenses") or []
    if status == "cleared" and "hosted_derived_layer" in modes:
        return f"cleared_whitelist:{','.join(allowed_lics)}"
    return "unreviewed_byo_local"


def build_inventory(
    *,
    sources_dir: pathlib.Path = pathlib.Path("sources"),
    registry_path: pathlib.Path = pathlib.Path("data/data-go-kr.registry.json"),
    clearance_path: pathlib.Path = pathlib.Path("policy/source-legal-clearance.v1.json"),
    probe_catalog_path: pathlib.Path = pathlib.Path("reports/health-probe-catalog.json"),
    generated_at: str | None = None,
) -> dict[str, Any]:
    clearance_by_source = _load_clearance_by_source(clearance_path)
    probed_dataset_ids = _load_probed_dataset_ids(probe_catalog_path)
    registry_bytes = registry_path.read_bytes()
    registry_sha256 = hashlib.sha256(registry_bytes).hexdigest()
    registry_entries = json.loads(registry_bytes.decode("utf-8"))
    if not isinstance(registry_entries, list):
        raise ValueError(f"Expected list in {registry_path}")

    entries: list[dict[str, Any]] = []
    source_profiles = sorted(sources_dir.glob("*.json"))
    data_go_kr_clearance = clearance_by_source.get("data_go_kr")
    data_go_kr_scope = _public_scope_for_source(data_go_kr_clearance)

    # 1. Include every non-data_go_kr registered source profile explicitly.
    other_sources_count = 0
    for profile_path in source_profiles:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        source_id = str(profile.get("source_id") or "").strip()
        if not source_id or source_id == "data_go_kr":
            continue
        other_sources_count += 1
        clearance = clearance_by_source.get(source_id)
        entries.append(
            {
                "id": source_id,
                "name": str(profile.get("provider") or profile.get("display_name") or source_id),
                "source": source_id,
                "organization": str(profile.get("provider") or source_id),
                "update_cadence": str(profile.get("refresh_cadence") or profile.get("cadence") or "unscheduled"),
                "public_scope": _public_scope_for_source(clearance),
                "status": str(profile.get("status") or "candidate"),
                "health_probed": source_id in probed_dataset_ids,
                "operations_count": 0,
                "last_updated_at": str(profile.get("reviewed_at") or profile.get("updated_at") or ""),
            }
        )

    # 2. Include every dataset registered in data/data-go-kr.registry.json.
    data_go_kr_count = 0
    seen_ids: set[str] = set()
    for item in registry_entries:
        if not isinstance(item, dict):
            continue
        spec_id = str(item.get("id") or "").strip()
        if not spec_id or spec_id in seen_ids:
            continue
        seen_ids.add(spec_id)
        data_go_kr_count += 1

        raw_source = ((item.get("source") or {}).get("raw") or {}) if isinstance(item.get("source"), dict) else {}
        is_deleted = str(raw_source.get("is_list_deleted") or raw_source.get("is_deleted") or "N").upper() == "Y"
        status = "deleted" if is_deleted else "active"
        cadence = str(raw_source.get("update_cycle") or "unobserved").strip() or "unobserved"
        updated_at = str(raw_source.get("updated_at") or "").strip()
        ops = item.get("operations") if isinstance(item.get("operations"), list) else []

        entries.append(
            {
                "id": f"data_go_kr:{spec_id}",
                "name": str(item.get("title") or spec_id),
                "source": "data_go_kr",
                "organization": str(item.get("organization") or raw_source.get("org_nm") or "unknown"),
                "update_cadence": cadence,
                "public_scope": data_go_kr_scope,
                "status": status,
                "health_probed": spec_id in probed_dataset_ids,
                "operations_count": len(ops),
                "last_updated_at": updated_at,
            }
        )

    entries.sort(key=lambda row: row["id"])

    by_source = dict(sorted(Counter(e["source"] for e in entries).items()))
    by_public_scope = dict(sorted(Counter(e["public_scope"] for e in entries).items()))
    by_status = dict(sorted(Counter(e["status"] for e in entries).items()))
    health_probed_count = sum(1 for e in entries if e["health_probed"])
    total_entries = len(entries)
    unprobed_count = total_entries - health_probed_count
    coverage_pct = round((health_probed_count / max(total_entries, 1)) * 100.0, 4)

    # Derive deterministic generated_at from input data if not supplied.
    if generated_at is None:
        clearance_raw = json.loads(clearance_path.read_text(encoding="utf-8"))
        generated_at = str(clearance_raw.get("updated_at") or "1970-01-01T00:00:00Z")

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "source_registry_sha256": registry_sha256,
        "probe_catalog_sha256": _sha256_file(probe_catalog_path) if probe_catalog_path.is_file() else None,
        "summary": {
            "total_registered_sources": len(source_profiles),
            "total_registered_entries": total_entries,
            "data_go_kr_datasets": data_go_kr_count,
            "other_registered_sources": other_sources_count,
            "health_probed_entries": health_probed_count,
            "unprobed_entries": unprobed_count,
            "health_coverage_percent": coverage_pct,
            "by_source": by_source,
            "by_public_scope": by_public_scope,
            "by_status": by_status,
        },
        "entries": entries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--sources-dir", type=pathlib.Path, default=pathlib.Path("sources"))
    parser.add_argument("--registry", type=pathlib.Path, default=pathlib.Path("data/data-go-kr.registry.json"))
    parser.add_argument("--clearance", type=pathlib.Path, default=pathlib.Path("policy/source-legal-clearance.v1.json"))
    parser.add_argument("--probe-catalog", type=pathlib.Path, default=pathlib.Path("reports/health-probe-catalog.json"))
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--generated-at", default=None)
    args = parser.parse_args(argv)

    inventory = build_inventory(
        sources_dir=args.sources_dir,
        registry_path=args.registry,
        clearance_path=args.clearance,
        probe_catalog_path=args.probe_catalog,
        generated_at=args.generated_at,
    )
    rendered = json.dumps(inventory, ensure_ascii=False, separators=(",", ":")) + "\n"

    if args.check:
        if not args.output.is_file():
            print(f"FAIL missing inventory file: {args.output}", file=sys.stderr)
            return 1
        actual = args.output.read_text(encoding="utf-8")
        if actual != rendered:
            print(f"FAIL inventory drift detected: {args.output}", file=sys.stderr)
            return 1
        print(json.dumps({"status": "ok", "output": str(args.output), "summary": inventory["summary"]}, ensure_ascii=False))
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered, encoding="utf-8")
    print(json.dumps({"status": "wrote", "output": str(args.output), "summary": inventory["summary"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
