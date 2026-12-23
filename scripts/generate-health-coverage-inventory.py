#!/usr/bin/env python3
"""Generate a machine-readable health coverage inventory for datapan-health.

Joins `sources/*.json`, `data/data-go-kr.registry.json`,
`policy/source-legal-clearance.v1.json`, `reports/health-probe-catalog.json`,
and an optional `datapan.source-rights.v1` catalog into
`data/health-coverage-inventory.json` so `datapan-health` can compare every
registered dataset/source against actual health probing and freshness targets
without hiding coverage or metadata gaps.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = "datapan.health-coverage-inventory.v1"
DEFAULT_OUTPUT = pathlib.Path("data/health-coverage-inventory.json")
PLACEHOLDER_STRINGS = frozenset({"", "unobserved", "unscheduled", "unknown", "none", "null"})
MINIMUM_SPEC_FIELDS = (
    "id",
    "source",
    "api_type",
    "status",
    "public_scope",
    "source_declared_updated_at",
    "registry_recorded_at",
    "update_cadence",
    "operations_count",
    "callable_operations_count",
)
FILL_RATE_FIELDS = (
    "id",
    "source",
    "update_cadence",
    "source_declared_updated_at",
    "last_updated_at",
    "public_scope",
    "status",
    "operations_count",
    "callable_operations_count",
)


def _sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _normalize_iso_utc(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return raw.strip()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _git_last_commit_utc(path: pathlib.Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "log", "-1", "--format=%cI", "--", str(path)],
            cwd=path.parent if path.parent.exists() else None,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        ).strip()
        return _normalize_iso_utc(out)
    except Exception:  # noqa: BLE001
        return ""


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


def _load_source_rights_by_spec_id(source_rights_path: pathlib.Path | None) -> dict[str, dict[str, Any]]:
    if source_rights_path is None or not source_rights_path.is_file():
        return {}
    payload = json.loads(source_rights_path.read_text(encoding="utf-8"))
    by_spec: dict[str, dict[str, Any]] = {}
    for entry in payload.get("entries", []):
        if not isinstance(entry, dict):
            continue
        spec_id = str(entry.get("spec_id") or "").strip()
        if spec_id:
            by_spec[spec_id] = entry
    return by_spec


def _public_scope_for_source(clearance: dict[str, Any] | None) -> str:
    if not clearance:
        return "unreviewed_byo_local"
    status = str(clearance.get("clearance_status") or "unreviewed")
    modes = clearance.get("allowed_delivery_modes") or []
    allowed_lics = (clearance.get("allowed_rights_scope") or {}).get("allowed_licenses") or []
    if status == "cleared" and "hosted_derived_layer" in modes:
        return f"cleared_whitelist:{','.join(allowed_lics)}"
    return "unreviewed_byo_local"


def _is_field_empty(field: str, value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in PLACEHOLDER_STRINGS
    if field in ("operations_count", "callable_operations_count"):
        return value == 0
    return False


def _compute_spec_defects(entry: dict[str, Any]) -> list[str]:
    defects: list[str] = []
    if _is_field_empty("update_cadence", entry.get("update_cadence")):
        defects.append("missing_update_cadence")
    if _is_field_empty("source_declared_updated_at", entry.get("source_declared_updated_at")):
        defects.append("missing_source_declared_updated_at")
    if entry.get("operations_count", 0) == 0:
        defects.append("zero_operations")
    elif entry.get("callable_operations_count", 0) == 0:
        defects.append("missing_callable_endpoint")
    if entry.get("status") == "deleted":
        defects.append("deleted_status")
    if entry.get("status") == "candidate":
        defects.append("candidate_unregistered_spec")
    return sorted(defects)


def compute_field_fill_rates(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Compute exact filled/empty counts and percentages for freshness-critical fields."""
    total = len(entries)
    denom = max(total, 1)
    rates: dict[str, dict[str, Any]] = {}
    for field in FILL_RATE_FIELDS:
        empty = sum(1 for entry in entries if _is_field_empty(field, entry.get(field)))
        filled = total - empty
        rates[field] = {
            "filled": filled,
            "empty": empty,
            "fill_percent": round((filled / denom) * 100.0, 2),
            "empty_percent": round((empty / denom) * 100.0, 2),
        }
    return rates


def compute_spec_completeness(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize minimum-spec completeness and defect clustering."""
    total = len(entries)
    denom = max(total, 1)
    spec_ready_entries = 0
    probe_spec_ready_entries = 0
    entries_with_any_defect = 0
    entries_with_non_cadence_defect = 0
    defects_by_type: Counter[str] = Counter()
    defects_by_source: dict[str, Counter[str]] = defaultdict(Counter)
    defects_by_api_type: dict[str, Counter[str]] = defaultdict(Counter)
    non_cadence_orgs: Counter[tuple[str, str, str]] = Counter()

    for entry in entries:
        defects = entry.get("spec_defects") or []
        if entry.get("spec_ready"):
            spec_ready_entries += 1
        if entry.get("probe_spec_ready"):
            probe_spec_ready_entries += 1
        if defects:
            entries_with_any_defect += 1
        has_non_cadence = any(d != "missing_update_cadence" for d in defects)
        if has_non_cadence:
            entries_with_non_cadence_defect += 1
            non_cadence_orgs[(
                str(entry.get("organization") or "unknown"),
                str(entry.get("source") or "unknown"),
                str(entry.get("api_type") or "UNKNOWN"),
            )] += 1
        source = str(entry.get("source") or "unknown")
        api_type = str(entry.get("api_type") or "UNKNOWN")
        for defect in defects:
            defects_by_type[defect] += 1
            defects_by_source[source][defect] += 1
            defects_by_api_type[api_type][defect] += 1

    top_orgs = [
        {"organization": org, "source": src, "api_type": api_type, "count": count}
        for (org, src, api_type), count in sorted(
            non_cadence_orgs.items(),
            key=lambda item: (-item[1], item[0][0], item[0][1], item[0][2]),
        )[:15]
    ]

    return {
        "minimum_spec_fields": list(MINIMUM_SPEC_FIELDS),
        "spec_ready_entries": spec_ready_entries,
        "spec_ready_percent": round((spec_ready_entries / denom) * 100.0, 2),
        "probe_spec_ready_entries": probe_spec_ready_entries,
        "probe_spec_ready_percent": round((probe_spec_ready_entries / denom) * 100.0, 2),
        "entries_with_any_defect": entries_with_any_defect,
        "entries_with_non_cadence_defect": entries_with_non_cadence_defect,
        "defects_by_type": dict(sorted(defects_by_type.items())),
        "defects_by_source": {
            src: dict(sorted(counts.items()))
            for src, counts in sorted(defects_by_source.items())
        },
        "defects_by_api_type": {
            api_type: dict(sorted(counts.items()))
            for api_type, counts in sorted(defects_by_api_type.items())
        },
        "top_non_cadence_defective_organizations": top_orgs,
    }


def build_inventory(
    *,
    sources_dir: pathlib.Path = pathlib.Path("sources"),
    registry_path: pathlib.Path = pathlib.Path("data/data-go-kr.registry.json"),
    clearance_path: pathlib.Path = pathlib.Path("policy/source-legal-clearance.v1.json"),
    probe_catalog_path: pathlib.Path = pathlib.Path("reports/health-probe-catalog.json"),
    source_rights_path: pathlib.Path | None = None,
    registry_recorded_at: str | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    clearance_by_source = _load_clearance_by_source(clearance_path)
    probed_dataset_ids = _load_probed_dataset_ids(probe_catalog_path)
    rights_by_spec = _load_source_rights_by_spec_id(source_rights_path)
    registry_bytes = registry_path.read_bytes()
    registry_sha256 = hashlib.sha256(registry_bytes).hexdigest()
    registry_entries = json.loads(registry_bytes.decode("utf-8"))
    if not isinstance(registry_entries, list):
        raise ValueError(f"Expected list in {registry_path}")

    clearance_raw = json.loads(clearance_path.read_text(encoding="utf-8"))
    effective_generated_at = generated_at or str(clearance_raw.get("updated_at") or "1970-01-01T00:00:00Z")
    effective_registry_recorded_at = (
        _normalize_iso_utc(registry_recorded_at)
        if registry_recorded_at
        else (_git_last_commit_utc(registry_path) or _normalize_iso_utc(effective_generated_at))
    )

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
        declared_updated = str(profile.get("source_updated_at") or profile.get("updated_at") or "").strip()
        recorded_at = _normalize_iso_utc(
            str(profile.get("reviewed_at") or "") or effective_registry_recorded_at
        )
        entry = {
            "id": source_id,
            "name": str(profile.get("provider") or profile.get("display_name") or source_id),
            "source": source_id,
            "api_type": "candidate",
            "organization": str(profile.get("provider") or source_id),
            "update_cadence": str(profile.get("refresh_cadence") or profile.get("cadence") or "unscheduled"),
            "public_scope": _public_scope_for_source(clearance),
            "status": str(profile.get("status") or "candidate"),
            "health_probed": source_id in probed_dataset_ids,
            "operations_count": 0,
            "callable_operations_count": 0,
            "source_declared_updated_at": declared_updated,
            "registry_recorded_at": recorded_at,
            "source_rights_observed_at": "",
            "last_updated_at": declared_updated,
        }
        spec_defects = _compute_spec_defects(entry)
        entry["spec_defects"] = spec_defects
        entry["spec_ready"] = len(spec_defects) == 0
        entry["probe_spec_ready"] = not any(d != "missing_update_cadence" for d in spec_defects)
        entries.append(entry)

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
        rights_entry = rights_by_spec.get(spec_id) or {}
        is_deleted = str(raw_source.get("is_list_deleted") or raw_source.get("is_deleted") or "N").upper() == "Y"
        status = "deleted" if is_deleted else "active"
        cadence = (
            str(rights_entry.get("update_cycle") or raw_source.get("update_cycle") or "unobserved").strip()
            or "unobserved"
        )
        declared_updated = str(rights_entry.get("modified_at") or raw_source.get("updated_at") or "").strip()
        rights_observed_at = _normalize_iso_utc(str(rights_entry.get("observed_at") or ""))
        ops = item.get("operations") if isinstance(item.get("operations"), list) else []
        api_type = str(raw_source.get("api_type") or "UNKNOWN").strip().upper() or "UNKNOWN"
        callable_ops = sum(
            1
            for op in ops
            if isinstance(op, dict) and str(op.get("endpoint") or op.get("url") or op.get("full_url") or "").strip()
        )

        entry = {
            "id": f"data_go_kr:{spec_id}",
            "name": str(item.get("title") or spec_id),
            "source": "data_go_kr",
            "api_type": api_type,
            "organization": str(item.get("organization") or raw_source.get("org_nm") or "unknown"),
            "update_cadence": cadence,
            "public_scope": data_go_kr_scope,
            "status": status,
            "health_probed": spec_id in probed_dataset_ids,
            "operations_count": len(ops),
            "callable_operations_count": callable_ops,
            "source_declared_updated_at": declared_updated,
            "registry_recorded_at": effective_registry_recorded_at,
            "source_rights_observed_at": rights_observed_at,
            "last_updated_at": declared_updated,
        }
        spec_defects = _compute_spec_defects(entry)
        entry["spec_defects"] = spec_defects
        entry["spec_ready"] = len(spec_defects) == 0
        entry["probe_spec_ready"] = not any(d != "missing_update_cadence" for d in spec_defects)
        entries.append(entry)

    entries.sort(key=lambda row: row["id"])

    by_source = dict(sorted(Counter(e["source"] for e in entries).items()))
    by_api_type = dict(sorted(Counter(e["api_type"] for e in entries).items()))
    by_public_scope = dict(sorted(Counter(e["public_scope"] for e in entries).items()))
    by_status = dict(sorted(Counter(e["status"] for e in entries).items()))
    health_probed_count = sum(1 for e in entries if e["health_probed"])
    total_entries = len(entries)
    unprobed_count = total_entries - health_probed_count
    coverage_pct = round((health_probed_count / max(total_entries, 1)) * 100.0, 4)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": effective_generated_at,
        "registry_recorded_at": effective_registry_recorded_at,
        "source_registry_sha256": registry_sha256,
        "probe_catalog_sha256": _sha256_file(probe_catalog_path) if probe_catalog_path.is_file() else None,
        "source_rights_sha256": (
            _sha256_file(source_rights_path)
            if source_rights_path is not None and source_rights_path.is_file()
            else None
        ),
        "summary": {
            "total_registered_sources": len(source_profiles),
            "total_registered_entries": total_entries,
            "data_go_kr_datasets": data_go_kr_count,
            "other_registered_sources": other_sources_count,
            "health_probed_entries": health_probed_count,
            "unprobed_entries": unprobed_count,
            "health_coverage_percent": coverage_pct,
            "by_source": by_source,
            "by_api_type": by_api_type,
            "by_public_scope": by_public_scope,
            "by_status": by_status,
            "field_fill_rates": compute_field_fill_rates(entries),
            "spec_completeness": compute_spec_completeness(entries),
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
    parser.add_argument(
        "--source-rights",
        type=pathlib.Path,
        default=None,
        help="Optional datapan.source-rights.v1 catalog JSON to populate update_cadence and observed timestamps",
    )
    parser.add_argument(
        "--registry-recorded-at",
        default=None,
        help="UTC ISO timestamp when the registry snapshot was committed/recorded",
    )
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--generated-at", default=None)
    args = parser.parse_args(argv)

    inventory = build_inventory(
        sources_dir=args.sources_dir,
        registry_path=args.registry,
        clearance_path=args.clearance,
        probe_catalog_path=args.probe_catalog,
        source_rights_path=args.source_rights,
        registry_recorded_at=args.registry_recorded_at,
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
