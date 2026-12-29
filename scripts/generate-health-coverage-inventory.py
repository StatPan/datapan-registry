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
import importlib.util
import json
import pathlib
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from rights_inputs import parse_unique_json  # noqa: E402
from rights_snapshot import check_time  # noqa: E402
from source_legal_clearance import classify_distribution_policy, load_source_legal_clearance  # noqa: E402

SCHEMA_VERSION = "datapan.health-coverage-inventory.v1"
DEFAULT_OUTPUT = pathlib.Path("data/health-coverage-inventory.json")
DEFAULT_CADENCE_SNAPSHOT = pathlib.Path("data/data-go-kr.cadence-snapshot.v1.json")
DEFAULT_DELETED_REPLACEMENTS = pathlib.Path("policy/deleted-dataset-replacements.v1.json")

_URL_VALIDATOR_PATH = pathlib.Path(__file__).resolve().parent / "validate-registry-endpoint-urls.py"
_URL_SPEC = importlib.util.spec_from_file_location("validate_registry_endpoint_urls", _URL_VALIDATOR_PATH)
assert _URL_SPEC and _URL_SPEC.loader
_URL_MOD = importlib.util.module_from_spec(_URL_SPEC)
_URL_SPEC.loader.exec_module(_URL_MOD)
audit_endpoint_url = _URL_MOD.audit_endpoint_url
extract_operation_endpoint = _URL_MOD.extract_operation_endpoint
PLACEHOLDER_STRINGS = frozenset(
    {"", "unobserved", "unscheduled", "unknown", "none", "null", "source-dependent"}
)
CADENCE_NORMALIZATION: dict[str, tuple[str, int]] = {
    "실시간": ("realtime", 1),
    "매시간": ("hourly", 1),
    "일간": ("daily", 1),
    "주간": ("weekly", 7),
    "월간": ("monthly", 30),
    "분기": ("quarterly", 90),
    "반기": ("semiannual", 180),
    "연간": ("annual", 365),
    "수시": ("irregular", 365),
}
INFERRED_CADENCE_BY_API_TYPE: dict[str, tuple[str, str, int]] = {
    "REST": ("추정:실시간", "realtime", 1),
    "LINK": ("추정:실시간", "realtime", 1),
    "SOAP": ("추정:실시간", "realtime", 1),
    "candidate": ("추정:수시", "irregular", 365),
}
DEFAULT_INFERRED_CADENCE: tuple[str, str, int] = ("추정:수시", "irregular", 365)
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


def _load_clearance(clearance_path: pathlib.Path) -> tuple[dict[str, dict[str, Any]], str]:
    # Derive scope and timestamp from the same validated policy snapshot.
    policy = load_source_legal_clearance(clearance_path) or {}
    rows = {entry["source_id"]: entry for entry in policy.get("sources", [])}
    return rows, policy.get("updated_at") or "1970-01-01T00:00:00Z"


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


def _load_cadence_snapshot(
    snapshot_path: pathlib.Path | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if snapshot_path is None or not snapshot_path.is_file():
        return {}, {}
    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    entries = payload.get("entries") if isinstance(payload.get("entries"), dict) else {}
    return payload, {
        str(spec_id): val
        for spec_id, val in entries.items()
        if str(spec_id).strip() and isinstance(val, dict)
    }


def _resolve_cadence(
    declared_raw: str | None,
    api_type: str,
) -> tuple[str, str, int, str, bool]:
    """Return (update_cadence, cadence_normalized, cadence_days, cadence_source, cadence_is_inferred)."""
    text = str(declared_raw or "").strip()
    if text and text.lower() not in PLACEHOLDER_STRINGS:
        normalized, days = CADENCE_NORMALIZATION.get(text, ("irregular", 365))
        return text, normalized, days, "source_declared", False
    label, normalized, days = INFERRED_CADENCE_BY_API_TYPE.get(api_type, DEFAULT_INFERRED_CADENCE)
    return label, normalized, days, "inferred_by_type", True


def _resolve_response_schema_status(api_type: str, operations: list[Any]) -> str:
    if len(operations) == 0:
        return "missing_no_spec"
    has_response_schema = any(
        isinstance(op, dict) and bool(op.get("response_params"))
        for op in operations
    )
    if has_response_schema:
        return "present"
    if api_type == "LINK":
        return "missing_unfillable_link"
    return "missing_fillable"


def _resolve_no_spec_classification(api_type: str, status: str, operations_count: int) -> str:
    if operations_count > 0:
        return "has_spec"
    if status == "deleted":
        return "deleted"
    if api_type == "LINK":
        return "unregistered_link"
    if api_type == "REST":
        return "unregistered_rest"
    if api_type == "candidate":
        return "unregistered_candidate"
    return "unregistered_other"


def _resolve_sweep_eligibility(status: str) -> tuple[str, str | None]:
    if status == "deleted":
        return "excluded_deleted", "source_deleted_on_portal"
    if status == "candidate":
        return "excluded_candidate", "candidate_source_profile_only"
    return "eligible", None


def compute_cadence_breakdown(entries: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(entries)
    denom = max(total, 1)
    by_source = dict(sorted(Counter(str(e.get("cadence_source") or "unknown") for e in entries).items()))
    by_normalized = dict(sorted(Counter(str(e.get("cadence_normalized") or "unknown") for e in entries).items()))
    by_raw_value = dict(sorted(Counter(str(e.get("update_cadence") or "") for e in entries).items()))
    declared_count = by_source.get("source_declared", 0)
    inferred_count = by_source.get("inferred_by_type", 0)
    return {
        "declared_count": declared_count,
        "declared_percent": round((declared_count / denom) * 100.0, 2),
        "inferred_count": inferred_count,
        "inferred_percent": round((inferred_count / denom) * 100.0, 2),
        "by_source": by_source,
        "by_normalized": by_normalized,
        "by_raw_value": by_raw_value,
    }


def compute_schema_completeness(entries: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(entries)
    denom = max(total, 1)
    counts = Counter(str(e.get("response_schema_status") or "missing_no_spec") for e in entries)
    present = counts.get("present", 0)
    missing_fillable = counts.get("missing_fillable", 0)
    missing_unfillable_link = counts.get("missing_unfillable_link", 0)
    missing_no_spec = counts.get("missing_no_spec", 0)
    total_missing = total - present
    return {
        "present": present,
        "present_percent": round((present / denom) * 100.0, 2),
        "missing_fillable": missing_fillable,
        "missing_unfillable_link": missing_unfillable_link,
        "missing_no_spec": missing_no_spec,
        "total_missing": total_missing,
        "missing_percent": round((total_missing / denom) * 100.0, 2),
    }


def compute_no_spec_breakdown(entries: list[dict[str, Any]]) -> dict[str, int]:
    return dict(
        sorted(
            Counter(
                str(e.get("no_spec_classification") or "unregistered_other")
                for e in entries
                if e.get("operations_count", 0) == 0
            ).items()
        )
    )


def compute_sweep_eligibility_breakdown(entries: list[dict[str, Any]]) -> dict[str, int]:
    return dict(sorted(Counter(str(e.get("sweep_eligibility") or "eligible") for e in entries).items()))


def _load_source_rights_by_spec_id(source_rights_path: pathlib.Path | None) -> dict[str, dict[str, Any]]:
    if source_rights_path is None or not source_rights_path.is_file():
        return {}
    payload = parse_unique_json(source_rights_path.read_bytes())
    by_spec: dict[str, dict[str, Any]] = {}
    for entry in payload.get("entries", []):
        if not isinstance(entry, dict):
            continue
        spec_id = str(entry.get("spec_id") or "").strip()
        if spec_id in by_spec:
            raise ValueError(f"duplicate source rights for {spec_id}")
        if spec_id:
            by_spec[spec_id] = entry
    return by_spec


def _public_scope_for_source(clearance: dict[str, Any] | None) -> str:
    if not isinstance(clearance, dict):
        return "unreviewed_byo_local"
    if clearance.get("clearance_status") != "cleared":
        return "unreviewed_byo_local"
    policy = load_source_legal_clearance()
    if not policy or clearance not in policy["sources"]:
        return "unreviewed_byo_local"
    if "hosted_derived_layer" not in clearance["allowed_delivery_modes"]:
        return "unreviewed_byo_local"
    rights = clearance["allowed_rights_scope"]
    if rights["require_third_party_rights_clear"] is not True or not rights["allowed_licenses"]:
        return "unreviewed_byo_local"
    return f"cleared_whitelist:{','.join(rights['allowed_licenses'])}"


def _dataset_public_scope(source_scope: str, rights: dict[str, Any] | None, dataset: dict[str, Any], now: str) -> str:
    # Cadence observations are not evidence of a dataset's usage rights.
    if not rights or not source_scope.startswith("cleared_whitelist:"):
        return "unreviewed_byo_local"
    if rights.get("provider") != "data.go.kr" or rights.get("fetch_status") != "ok":
        return "unreviewed_byo_local"
    try:
        check_time(rights, "observed_at", now)
    except ValueError:
        return "unreviewed_byo_local"
    policy = classify_distribution_policy(
        "data_go_kr", rights, dataset=dataset, now=now, require_fetch_ok=True, require_is_free=True,
    )
    return source_scope if policy == "hosted_pack_ok" else "unreviewed_byo_local"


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


def _load_deleted_replacements(
    policy_path: pathlib.Path | None,
) -> dict[str, dict[str, Any]]:
    if policy_path is None or not policy_path.is_file():
        return {}
    payload = json.loads(policy_path.read_text(encoding="utf-8"))
    datasets = payload.get("datasets") if isinstance(payload.get("datasets"), dict) else {}
    return {
        str(spec_id): val
        for spec_id, val in datasets.items()
        if str(spec_id).strip() and isinstance(val, dict)
    }


def compute_url_defect_breakdown(entries: list[dict[str, Any]]) -> dict[str, Any]:
    by_type: dict[str, list[str]] = defaultdict(list)
    for entry in entries:
        spec_id = str(entry.get("id") or "")
        for defect in entry.get("url_defects") or []:
            by_type[str(defect)].append(spec_id)
    return {
        code: {
            "dataset_count": len(ids),
            "dataset_ids": sorted(ids),
        }
        for code, ids in sorted(by_type.items())
    }


def assert_inventory_gates(
    inventory: dict[str, Any],
    *,
    require_cadence_snapshot: bool = False,
) -> list[str]:
    """Enforce coded pass/fail invariants on the generated inventory."""
    failures: list[str] = []
    entries = inventory.get("entries") or []
    summary = inventory.get("summary") or {}

    candidate_in_entries = [e.get("id") for e in entries if e.get("status") == "candidate"]
    if candidate_in_entries:
        failures.append(f"candidate rows present in entries[]: {candidate_in_entries}")

    valid_replacement_statuses = {"replaced", "discontinued_no_direct_replacement"}
    active_ids = {str(e.get("id")) for e in entries if e.get("status") == "active"}
    deleted_entries = [e for e in entries if e.get("status") == "deleted"]
    for entry in deleted_entries:
        if entry.get("sweep_eligibility") != "excluded_deleted":
            failures.append(f"deleted entry not excluded_deleted: {entry.get('id')}")
        rep_status = entry.get("replacement_status")
        if rep_status not in valid_replacement_statuses:
            failures.append(f"deleted entry invalid or missing replacement policy status: {entry.get('id')} ({rep_status})")
        elif rep_status == "replaced":
            rep_id = str(entry.get("replacement_dataset_id") or "").strip()
            if not rep_id or rep_id not in active_ids:
                failures.append(f"deleted entry replacement_dataset_id not active in entries[]: {entry.get('id')} -> {rep_id!r}")

    fill_rates = summary.get("field_fill_rates") or {}
    cadence_empty = int((fill_rates.get("update_cadence") or {}).get("empty", 0))
    if cadence_empty != 0:
        failures.append(f"update_cadence empty count {cadence_empty} != 0")

    if require_cadence_snapshot:
        if inventory.get("inventory_version") == "unversioned":
            failures.append("inventory_version is unversioned despite cadence snapshot requirement")
        declared_pct = float((summary.get("cadence_breakdown") or {}).get("declared_percent", 0.0))
        if declared_pct < 90.0:
            failures.append(f"cadence declared_percent {declared_pct}% < 90.0%")

    return failures


def build_inventory(
    *,
    sources_dir: pathlib.Path = pathlib.Path("sources"),
    registry_path: pathlib.Path = pathlib.Path("data/data-go-kr.registry.json"),
    clearance_path: pathlib.Path = pathlib.Path("policy/source-legal-clearance.v1.json"),
    probe_catalog_path: pathlib.Path = pathlib.Path("reports/health-probe-catalog.json"),
    cadence_snapshot_path: pathlib.Path | None = None,
    deleted_replacements_path: pathlib.Path | None = None,
    source_rights_path: pathlib.Path | None = None,
    registry_recorded_at: str | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    clearance_by_source, updated_at = _load_clearance(clearance_path)
    probed_dataset_ids = _load_probed_dataset_ids(probe_catalog_path)
    snapshot_meta, snapshot_by_spec = _load_cadence_snapshot(cadence_snapshot_path)
    deleted_replacements = _load_deleted_replacements(deleted_replacements_path)
    rights_by_spec = dict(snapshot_by_spec)
    source_rights = _load_source_rights_by_spec_id(source_rights_path)
    for spec_id, override in source_rights.items():
        merged = dict(rights_by_spec.get(spec_id) or {})
        merged.update(override)
        rights_by_spec[spec_id] = merged
    registry_bytes = registry_path.read_bytes()
    registry_sha256 = hashlib.sha256(registry_bytes).hexdigest()
    registry_entries = json.loads(registry_bytes.decode("utf-8"))
    if not isinstance(registry_entries, list):
        raise ValueError(f"Expected list in {registry_path}")

    effective_generated_at = generated_at or updated_at
    effective_registry_recorded_at = (
        _normalize_iso_utc(registry_recorded_at)
        if registry_recorded_at
        else (_git_last_commit_utc(registry_path) or _normalize_iso_utc(effective_generated_at))
    )

    entries: list[dict[str, Any]] = []
    candidate_sources: list[dict[str, Any]] = []
    source_profiles = sorted(sources_dir.glob("*.json"))
    data_go_kr_clearance = clearance_by_source.get("data_go_kr")
    data_go_kr_scope = _public_scope_for_source(data_go_kr_clearance)

    # 1. Separate non-data_go_kr candidate source profiles from dataset entries[].
    for profile_path in source_profiles:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        source_id = str(profile.get("source_id") or "").strip()
        if not source_id or source_id == "data_go_kr":
            continue
        clearance = clearance_by_source.get(source_id)
        refs = profile.get("references") if isinstance(profile.get("references"), dict) else {}
        metadata_reviewed_at = str(refs.get("last_reviewed_at") or "").strip()
        recorded_at = _normalize_iso_utc(
            str(profile.get("reviewed_at") or "") or effective_registry_recorded_at
        )
        status = str(profile.get("status") or "candidate")
        cadence, cadence_norm, cadence_days, cadence_source, cadence_inferred = _resolve_cadence(
            str(profile.get("refresh_cadence") or profile.get("cadence") or ""),
            "candidate",
        )
        sweep_eligibility, exclusion_reason = _resolve_sweep_eligibility(status)
        candidate_sources.append(
            {
                "id": source_id,
                "name": str(profile.get("provider") or profile.get("display_name") or source_id),
                "source": source_id,
                "organization": str(profile.get("provider") or source_id),
                "status": status,
                "public_scope": _public_scope_for_source(clearance),
                "metadata_reviewed_at": metadata_reviewed_at,
                "registry_recorded_at": recorded_at,
                "update_cadence": cadence,
                "cadence_normalized": cadence_norm,
                "cadence_days": cadence_days,
                "cadence_source": cadence_source,
                "cadence_is_inferred": cadence_inferred,
                "sweep_eligibility": sweep_eligibility,
                "exclusion_reason": exclusion_reason,
                "promotion": profile.get("promotion") if isinstance(profile.get("promotion"), dict) else {},
                "catalogue": profile.get("catalogue") if isinstance(profile.get("catalogue"), dict) else {},
            }
        )
    candidate_sources.sort(key=lambda row: row["id"])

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
        api_type = str(raw_source.get("api_type") or "UNKNOWN").strip().upper() or "UNKNOWN"
        cadence, cadence_norm, cadence_days, cadence_source, cadence_inferred = _resolve_cadence(
            str(rights_entry.get("update_cycle") or raw_source.get("update_cycle") or ""),
            api_type,
        )
        declared_updated = str(rights_entry.get("modified_at") or raw_source.get("updated_at") or "").strip()
        rights_observed_at = _normalize_iso_utc(str(rights_entry.get("observed_at") or ""))
        ops = item.get("operations") if isinstance(item.get("operations"), list) else []
        callable_ops = sum(
            1
            for op in ops
            if isinstance(op, dict) and extract_operation_endpoint(op).strip()
        )
        url_defects_set: set[str] = set()
        for op in ops:
            if isinstance(op, dict):
                url_defects_set.update(audit_endpoint_url(api_type, extract_operation_endpoint(op)))
        sweep_eligibility, exclusion_reason = _resolve_sweep_eligibility(status)
        replacement_info = deleted_replacements.get(spec_id) if status == "deleted" else None

        entry = {
            "id": f"data_go_kr:{spec_id}",
            "name": str(item.get("title") or spec_id),
            "source": "data_go_kr",
            "api_type": api_type,
            "organization": str(item.get("organization") or raw_source.get("org_nm") or "unknown"),
            "update_cadence": cadence,
            "cadence_normalized": cadence_norm,
            "cadence_days": cadence_days,
            "cadence_source": cadence_source,
            "cadence_is_inferred": cadence_inferred,
            "public_scope": _dataset_public_scope(
                data_go_kr_scope, source_rights.get(spec_id) if not is_deleted else None, item, effective_generated_at,
            ),
            "status": status,
            "sweep_eligibility": sweep_eligibility,
            "exclusion_reason": exclusion_reason,
            "replacement_dataset_id": (replacement_info or {}).get("replacement_dataset_id"),
            "replacement_status": (replacement_info or {}).get("status"),
            "health_probed": spec_id in probed_dataset_ids,
            "operations_count": len(ops),
            "callable_operations_count": callable_ops,
            "url_defects": sorted(url_defects_set),
            "response_schema_status": _resolve_response_schema_status(api_type, ops),
            "no_spec_classification": _resolve_no_spec_classification(api_type, status, len(ops)),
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
    other_sources_count = len(candidate_sources)
    unprobed_count = total_entries - health_probed_count
    coverage_pct = round((health_probed_count / max(total_entries, 1)) * 100.0, 4)

    cadence_breakdown = compute_cadence_breakdown(entries)
    snapshot_version = str(snapshot_meta.get("snapshot_version") or "unversioned")
    cadence_enrichment = {
        "version": snapshot_version,
        "enriched_at": str(snapshot_meta.get("generated_at") or effective_generated_at),
        "snapshot_path": (
            str(cadence_snapshot_path)
            if cadence_snapshot_path is not None and cadence_snapshot_path.is_file()
            else None
        ),
        "snapshot_sha256": (
            _sha256_file(cadence_snapshot_path)
            if cadence_snapshot_path is not None and cadence_snapshot_path.is_file()
            else None
        ),
        "source_runs": list(snapshot_meta.get("source_runs") or []),
        "declared_count": cadence_breakdown["declared_count"],
        "inferred_count": cadence_breakdown["inferred_count"],
        "inferred_defaults_by_api_type": {
            key: {"label": val[0], "normalized": val[1], "days": val[2]}
            for key, val in sorted(INFERRED_CADENCE_BY_API_TYPE.items())
        },
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "inventory_version": snapshot_version,
        "generated_at": effective_generated_at,
        "registry_recorded_at": effective_registry_recorded_at,
        "source_registry_sha256": registry_sha256,
        "probe_catalog_sha256": _sha256_file(probe_catalog_path) if probe_catalog_path.is_file() else None,
        "source_rights_sha256": (
            _sha256_file(source_rights_path)
            if source_rights_path is not None and source_rights_path.is_file()
            else None
        ),
        "deleted_replacements_sha256": (
            _sha256_file(deleted_replacements_path)
            if deleted_replacements_path is not None and deleted_replacements_path.is_file()
            else None
        ),
        "cadence_enrichment": cadence_enrichment,
        "summary": {
            "total_registered_sources": len(source_profiles),
            "total_registered_entries": total_entries,
            "data_go_kr_datasets": data_go_kr_count,
            "candidate_sources_count": other_sources_count,
            "other_registered_sources": other_sources_count,
            "health_probed_entries": health_probed_count,
            "unprobed_entries": unprobed_count,
            "health_coverage_percent": coverage_pct,
            "by_source": by_source,
            "by_api_type": by_api_type,
            "by_public_scope": by_public_scope,
            "by_status": by_status,
            "field_fill_rates": compute_field_fill_rates(entries),
            "cadence_breakdown": cadence_breakdown,
            "schema_completeness": compute_schema_completeness(entries),
            "no_spec_breakdown": compute_no_spec_breakdown(entries),
            "sweep_eligibility": compute_sweep_eligibility_breakdown(entries),
            "url_defect_breakdown": compute_url_defect_breakdown(entries),
            "spec_completeness": compute_spec_completeness(entries),
        },
        "candidate_sources": candidate_sources,
        "entries": entries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--verify-gates", action="store_true")
    parser.add_argument("--sources-dir", type=pathlib.Path, default=pathlib.Path("sources"))
    parser.add_argument("--registry", type=pathlib.Path, default=pathlib.Path("data/data-go-kr.registry.json"))
    parser.add_argument("--clearance", type=pathlib.Path, default=pathlib.Path("policy/source-legal-clearance.v1.json"))
    parser.add_argument("--probe-catalog", type=pathlib.Path, default=pathlib.Path("reports/health-probe-catalog.json"))
    parser.add_argument(
        "--cadence-snapshot",
        type=pathlib.Path,
        default=DEFAULT_CADENCE_SNAPSHOT,
        help="Versioned datapan.cadence-snapshot.v1 JSON to enrich update_cadence and modified_at",
    )
    parser.add_argument(
        "--deleted-replacements",
        type=pathlib.Path,
        default=DEFAULT_DELETED_REPLACEMENTS,
        help="Policy mapping deleted datasets to replacement status/IDs",
    )
    parser.add_argument(
        "--source-rights",
        type=pathlib.Path,
        default=None,
        help="Optional datapan.source-rights.v1 catalog JSON overriding cadence snapshot entries",
    )
    parser.add_argument(
        "--registry-recorded-at",
        default=None,
        help="UTC ISO timestamp when the registry snapshot was committed/recorded",
    )
    parser.add_argument(
        "--assert-gates",
        action="store_true",
        help="Fail loudly (exit 1) if any coded inventory invariant fails",
    )
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--generated-at", default=None)
    args = parser.parse_args(argv)

    enforce_gates = bool(args.assert_gates or args.verify_gates)
    if enforce_gates and (args.cadence_snapshot is None or not args.cadence_snapshot.is_file()):
        print(
            f"FAIL inventory-gate: cadence snapshot missing: {args.cadence_snapshot}",
            file=sys.stderr,
        )
        return 1

    inventory = build_inventory(
        sources_dir=args.sources_dir,
        registry_path=args.registry,
        clearance_path=args.clearance,
        probe_catalog_path=args.probe_catalog,
        cadence_snapshot_path=args.cadence_snapshot,
        deleted_replacements_path=args.deleted_replacements,
        source_rights_path=args.source_rights,
        registry_recorded_at=args.registry_recorded_at,
        generated_at=args.generated_at,
    )
    if enforce_gates:
        gate_failures = assert_inventory_gates(
            inventory,
            require_cadence_snapshot=True,
        )
        if gate_failures:
            for msg in gate_failures:
                print(f"FAIL inventory-gate: {msg}", file=sys.stderr)
            return 1
    rendered = json.dumps(inventory, ensure_ascii=False, separators=(",", ":")) + "\n"

    if args.check or args.verify_gates:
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
