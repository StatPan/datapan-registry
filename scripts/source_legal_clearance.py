#!/usr/bin/env python3
"""Canonical fail-closed evaluator for policy/source-legal-clearance.v1.json.

Single source of truth consumed by registry generators:
- scripts/generate-dataset-resolvers.py
- scripts/build-unified-api-specs.py
- scripts/build-public-catalog-index.py

Any missing, unreadable, malformed, mismatched, unreviewed, expired, or
non-whitelisted input resolves strictly fail-closed to ``byo_local_only``.
"""

from __future__ import annotations

import copy
import json
import pathlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import jsonschema

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_CLEARANCE_PATH = ROOT / "policy/source-legal-clearance.v1.json"
EXPECTED_SCHEMA_VERSION = "datapan.source-legal-clearance.v1"
EXPECTED_POLICY_VERSION = "2026.12.23-whitelist"
HOSTED_DELIVERY_MODE = "hosted_derived_layer"
POLICY_BYO_LOCAL_ONLY = "byo_local_only"
POLICY_HOSTED_PACK_OK = "hosted_pack_ok"

PROVIDER_TO_SOURCE_ID: dict[str, str] = {
    "data_go_kr": "data_go_kr",
    "data.go.kr": "data_go_kr",
    "www.data.go.kr": "data_go_kr",
    "apis.data.go.kr": "data_go_kr",
    "ecos": "ecos",
    "ecos.bok.or.kr": "ecos",
    "kosis": "kosis",
    "kosis.kr": "kosis",
    "open_assembly": "open_assembly",
    "open.assembly.go.kr": "open_assembly",
    "seoul_open_data": "seoul_open_data",
    "data.seoul.go.kr": "seoul_open_data",
    "openapi.seoul.go.kr:8088": "seoul_open_data",
}

_ISO_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)

UNSET = object()

_POLICY_CACHE: dict[tuple[str, int, int, int], dict[str, Any] | None] = {}


@dataclass(frozen=True)
class ClearanceDecision:
    distribution_policy: str
    hosted_eligible: bool
    reason: str
    source_id: str | None = None
    policy_version: str | None = None


def canonicalize_source_id(source_or_provider: Any) -> str | None:
    """Normalize a source_id or provider hostname into its canonical source_id."""
    if not isinstance(source_or_provider, str):
        return None
    token = source_or_provider.strip().lower()
    if not token:
        return None
    return PROVIDER_TO_SOURCE_ID.get(token, token)


def parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an explicit timezone-aware RFC 3339 / ISO-8601 timestamp into UTC."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _ISO_TIMESTAMP_RE.match(text):
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _check_optional_expiry(container: dict[str, Any], now_utc: datetime) -> str | None:
    """Return a failure reason if optional ``expires_at`` is present and invalid or expired."""
    if "expires_at" not in container:
        return None
    expires_at = parse_utc_timestamp(container["expires_at"])
    if expires_at is None:
        return "invalid_expires_at"
    if expires_at <= now_utc:
        return "clearance_expired"
    return None


REQUIRED_ATTRIBUTION_FIELDS = frozenset(
    {"source_provider", "dataset_title", "observed_at", "license_code"}
)


def _load_json(path: pathlib.Path) -> object:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def validate_clearance_payload(
    policy: object, schema: dict[str, Any], sources_dir: pathlib.Path
) -> list[str]:
    """Validate the exact policy consumed by generators and the standalone CLI."""
    errors: list[str] = []
    validator = jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.FormatChecker()
    )
    schema_errors = sorted(
        validator.iter_errors(policy), key=lambda err: list(err.path)
    )
    for err in schema_errors:
        loc = ".".join(str(part) for part in err.path) or "<root>"
        errors.append(f"schema error at {loc}: {err.message}")
    if errors:
        return errors

    assert isinstance(policy, dict)
    allowed_hosted_licenses = set(policy["allowed_hosted_licenses"])

    expected_source_ids: set[str] = set()
    profile_paths = sorted(sources_dir.glob("*.json"))
    if not profile_paths:
        return [f"no source profiles found in {sources_dir}"]
    for profile_path in profile_paths:
        try:
            profile_data = _load_json(profile_path)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"failed to load source profile {profile_path}: {exc}")
            continue
        if isinstance(profile_data, dict) and isinstance(
            profile_data.get("source_id"), str
        ):
            expected_source_ids.add(profile_data["source_id"])
        else:
            errors.append(f"source profile missing string source_id: {profile_path}")

    seen_ids: set[str] = set()
    entries: list[dict[str, Any]] = policy["sources"]
    for entry in entries:
        source_id = entry["source_id"]
        if source_id in seen_ids:
            errors.append(f"duplicate source_id in whitelist policy: {source_id}")
            continue
        seen_ids.add(source_id)

        clearance_status = entry["clearance_status"]
        delivery_modes = entry["allowed_delivery_modes"]
        tos = entry["tos_evidence"]
        rights = entry["allowed_rights_scope"]
        attribution = entry["required_attribution"]

        if "byo_local" not in delivery_modes:
            errors.append(f"{source_id}: allowed_delivery_modes must include 'byo_local'")

        if clearance_status == "unreviewed":
            if delivery_modes != ["byo_local"]:
                errors.append(
                    f"{source_id}: unreviewed sources must restrict allowed_delivery_modes to ['byo_local']"
                )
            if rights["allowed_licenses"] != []:
                errors.append(
                    f"{source_id}: unreviewed sources must restrict allowed_licenses to []"
                )

        if "hosted_derived_layer" in delivery_modes:
            if clearance_status != "cleared":
                errors.append(
                    f"{source_id}: 'hosted_derived_layer' requires clearance_status='cleared'"
                )
            tos_url = tos["tos_url"]
            if not isinstance(tos_url, str) or not tos_url.startswith("https://"):
                errors.append(
                    f"{source_id}: 'hosted_derived_layer' requires https:// tos_evidence.tos_url"
                )
            if not isinstance(tos["reviewed_at"], str) or not tos["reviewed_at"]:
                errors.append(
                    f"{source_id}: 'hosted_derived_layer' requires non-empty tos_evidence.reviewed_at"
                )
            if not rights["allowed_licenses"]:
                errors.append(
                    f"{source_id}: 'hosted_derived_layer' requires non-empty allowed_licenses"
                )
            if not set(rights["allowed_licenses"]).issubset(allowed_hosted_licenses):
                errors.append(
                    f"{source_id}: allowed_licenses must stay within policy allowed_hosted_licenses"
                )
            if rights["require_third_party_rights_clear"] is not True:
                errors.append(
                    f"{source_id}: 'hosted_derived_layer' requires require_third_party_rights_clear=true"
                )

        missing_attr_fields = sorted(
            REQUIRED_ATTRIBUTION_FIELDS - set(attribution["fields"])
        )
        if missing_attr_fields:
            errors.append(
                f"{source_id}: required_attribution.fields missing {', '.join(missing_attr_fields)}"
            )

        allowed_licenses = set(rights["allowed_licenses"])
        invalid_attribution_licenses = sorted(
            set(rights.get("attribution_required_licenses") or []) - allowed_licenses
        )
        if invalid_attribution_licenses:
            errors.append(
                f"{source_id}: attribution_required_licenses must be a subset of allowed_licenses: "
                + ", ".join(invalid_attribution_licenses)
            )

    missing_ids = sorted(expected_source_ids - seen_ids)
    if missing_ids:
        errors.append(
            "sources/*.json missing whitelist entries: " + ", ".join(missing_ids)
        )
    unknown_ids = sorted(seen_ids - expected_source_ids)
    if unknown_ids:
        errors.append(
            "whitelist policy contains unknown source_ids without sources/*.json: "
            + ", ".join(unknown_ids)
        )

    return errors


def _matches_canonical_policy(policy: dict[str, Any]) -> bool:
    """In-memory callers may add expiry limits, never grant additional rights."""
    canonical = _load_cached_policy_readonly()
    if canonical is None:
        return False
    candidate = copy.deepcopy(policy)
    candidate.pop("expires_at", None)
    sources = candidate.get("sources")
    if not isinstance(sources, list):
        return False
    for source in sources:
        if not isinstance(source, dict):
            return False
        for item in (source, source.get("tos_evidence"), source.get("allowed_rights_scope")):
            if isinstance(item, dict):
                item.pop("expires_at", None)
    # Python equality alone treats 1/0 as true/false.
    try:
        return candidate == canonical and json.dumps(candidate, sort_keys=True) == json.dumps(canonical, sort_keys=True)
    except (TypeError, ValueError):
        return False


def _load_cached_policy_readonly(
    path: pathlib.Path | str | None = None,
) -> dict[str, Any] | None:
    """Load and cache policy/source-legal-clearance.v1.json for internal read-only use."""
    target = pathlib.Path(path) if path is not None else DEFAULT_CLEARANCE_PATH
    try:
        resolved = target.resolve()
        stat = resolved.stat()
    except OSError:
        return None
    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    if cache_key not in _POLICY_CACHE:
        _POLICY_CACHE[cache_key] = _read_validated_policy(resolved)
    parsed = _POLICY_CACHE[cache_key]
    # A path override may locate a copy, not replace the repository authority.
    if parsed is not None and path is not None and parsed != _load_cached_policy_readonly():
        return None
    return parsed


def _read_validated_policy(resolved: pathlib.Path) -> dict[str, Any] | None:
    try:
        parsed = _load_json(resolved)
        schema = _load_json(ROOT / "schemas/datapan.source-legal-clearance.v1.schema.json")
        if not isinstance(parsed, dict) or not isinstance(schema, dict):
            return None
        if validate_clearance_payload(parsed, schema, ROOT / "sources"):
            return None
    except (OSError, ValueError, jsonschema.SchemaError):
        return None
    return parsed


def load_source_legal_clearance(
    path: pathlib.Path | str | None = None,
) -> dict[str, Any] | None:
    """Load policy/source-legal-clearance.v1.json fail-closed (None on any error).

    Returns a deep copy so callers cannot mutate the in-process cache.
    """
    cached = _load_cached_policy_readonly(path)
    return copy.deepcopy(cached) if cached is not None else None


def _deny(
    reason: str,
    *,
    source_id: str | None = None,
    policy_version: str | None = None,
) -> ClearanceDecision:
    return ClearanceDecision(
        distribution_policy=POLICY_BYO_LOCAL_ONLY,
        hosted_eligible=False,
        reason=reason,
        source_id=source_id,
        policy_version=policy_version,
    )


def evaluate_hosted_clearance(
    source_or_provider: Any,
    rights: Any,
    *,
    clearance_policy: dict[str, Any] | None | object = UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
    require_fetch_ok: bool = False,
    require_is_free: bool = False,
    dataset: dict[str, Any] | None = None,
) -> ClearanceDecision:
    """Evaluate Zone B hosted eligibility fail-closed against canonical clearance policy."""
    now_utc = datetime.now(UTC) if now is None else parse_utc_timestamp(now)
    if now_utc is None:
        return _deny("invalid_clock")

    policy: Any
    if clearance_policy is UNSET:
        policy = _load_cached_policy_readonly(clearance_path)
    else:
        policy = clearance_policy

    if not isinstance(policy, dict):
        return _deny("missing_or_invalid_clearance_policy")

    if policy.get("schema_version") != EXPECTED_SCHEMA_VERSION:
        return _deny("schema_version_mismatch")

    policy_version = policy.get("policy_version")
    if not isinstance(policy_version, str) or policy_version != EXPECTED_POLICY_VERSION:
        return _deny(
            "policy_version_mismatch",
            policy_version=policy_version if isinstance(policy_version, str) else None,
        )

    if clearance_policy is not UNSET and not _matches_canonical_policy(policy):
        return _deny("noncanonical_clearance_policy", policy_version=policy_version)

    policy_expiry_err = _check_optional_expiry(policy, now_utc)
    if policy_expiry_err is not None:
        return _deny(policy_expiry_err, policy_version=policy_version)

    raw_global_licenses = policy.get("allowed_hosted_licenses")
    if (
        not isinstance(raw_global_licenses, list)
        or not raw_global_licenses
        or not all(isinstance(item, str) and item.strip() for item in raw_global_licenses)
    ):
        return _deny("invalid_global_allowed_licenses", policy_version=policy_version)
    global_allowed = {item.strip().lower() for item in raw_global_licenses}

    sources = policy.get("sources")
    if not isinstance(sources, list) or not sources:
        return _deny("missing_sources", policy_version=policy_version)

    canonical_source_id = canonicalize_source_id(source_or_provider)
    if canonical_source_id is None:
        return _deny("missing_source_id", policy_version=policy_version)

    if not isinstance(rights, dict):
        return _deny(
            "missing_rights",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    rights_expiry_err = _check_optional_expiry(rights, now_utc)
    if rights_expiry_err is not None:
        return _deny(
            rights_expiry_err,
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    if dataset is not None:
        if not isinstance(dataset, dict):
            return _deny(
                "invalid_dataset",
                source_id=canonical_source_id,
                policy_version=policy_version,
            )
        dataset_expiry_err = _check_optional_expiry(dataset, now_utc)
        if dataset_expiry_err is not None:
            return _deny(
                dataset_expiry_err,
                source_id=canonical_source_id,
                policy_version=policy_version,
            )

    for key in ("source_id", "provider"):
        raw_ref = rights.get(key)
        if raw_ref is not None and str(raw_ref).strip():
            rights_source_id = canonicalize_source_id(raw_ref)
            if rights_source_id != canonical_source_id:
                return _deny(
                    "source_provider_mismatch",
                    source_id=canonical_source_id,
                    policy_version=policy_version,
                )

    matches = [
        entry
        for entry in sources
        if isinstance(entry, dict) and entry.get("source_id") == canonical_source_id
    ]
    if len(matches) != 1:
        return _deny(
            "unknown_or_duplicate_source",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )
    source_entry = matches[0]

    if source_entry.get("clearance_status") != "cleared":
        return _deny(
            "source_not_cleared",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    delivery_modes = source_entry.get("allowed_delivery_modes")
    if not isinstance(delivery_modes, list) or HOSTED_DELIVERY_MODE not in delivery_modes:
        return _deny(
            "hosted_delivery_mode_not_allowed",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    source_expiry_err = _check_optional_expiry(source_entry, now_utc)
    if source_expiry_err is not None:
        return _deny(
            source_expiry_err,
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    if "tos_evidence" in source_entry:
        tos_evidence = source_entry["tos_evidence"]
        if not isinstance(tos_evidence, dict):
            return _deny(
                "invalid_tos_evidence",
                source_id=canonical_source_id,
                policy_version=policy_version,
            )
        tos_expiry_err = _check_optional_expiry(tos_evidence, now_utc)
        if tos_expiry_err is not None:
            return _deny(
                tos_expiry_err,
                source_id=canonical_source_id,
                policy_version=policy_version,
            )

    rights_scope = source_entry.get("allowed_rights_scope")
    if not isinstance(rights_scope, dict):
        return _deny(
            "missing_allowed_rights_scope",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    scope_expiry_err = _check_optional_expiry(rights_scope, now_utc)
    if scope_expiry_err is not None:
        return _deny(
            scope_expiry_err,
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    raw_source_licenses = rights_scope.get("allowed_licenses")
    if (
        not isinstance(raw_source_licenses, list)
        or not raw_source_licenses
        or not all(isinstance(item, str) and item.strip() for item in raw_source_licenses)
    ):
        return _deny(
            "source_allowed_licenses_empty",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )
    source_allowed = {item.strip().lower() for item in raw_source_licenses}

    if rights_scope.get("require_third_party_rights_clear") is not True:
        return _deny(
            "third_party_rights_gate_missing",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    if require_fetch_ok or "fetch_status" in rights:
        if str(rights.get("fetch_status") or "").strip() != "ok":
            return _deny(
                "fetch_status_not_ok",
                source_id=canonical_source_id,
                policy_version=policy_version,
            )

    if require_is_free or "is_free" in rights:
        if rights.get("is_free") is not True:
            return _deny(
                "not_confirmed_free",
                source_id=canonical_source_id,
                policy_version=policy_version,
            )

    license_code = rights.get("license_code")
    if not isinstance(license_code, str) or not license_code.strip():
        return _deny(
            "missing_license_code",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )
    if license_code not in source_allowed or license_code not in global_allowed:
        return _deny(
            "license_not_whitelisted",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    if rights.get("commercial_ok") is not True:
        return _deny(
            "commercial_not_ok",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    if rights.get("third_party_rights") is not False:
        return _deny(
            "third_party_rights_not_clear",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    derivative_ok = rights.get("derivative_ok")
    if derivative_ok is not True:
        return _deny(
            "derivative_not_ok",
            source_id=canonical_source_id,
            policy_version=policy_version,
        )

    return ClearanceDecision(
        distribution_policy=POLICY_HOSTED_PACK_OK,
        hosted_eligible=True,
        reason="cleared",
        source_id=canonical_source_id,
        policy_version=policy_version,
    )


def classify_distribution_policy(
    source_or_provider: Any,
    rights: Any,
    *,
    clearance_policy: dict[str, Any] | None | object = UNSET,
    clearance_path: pathlib.Path | str | None = None,
    now: datetime | str | None = None,
    require_fetch_ok: bool = False,
    require_is_free: bool = False,
    dataset: dict[str, Any] | None = None,
) -> str:
    """Return ``hosted_pack_ok`` iff cleared by canonical policy, else ``byo_local_only``."""
    return evaluate_hosted_clearance(
        source_or_provider,
        rights,
        clearance_policy=clearance_policy,
        clearance_path=clearance_path,
        now=now,
        require_fetch_ok=require_fetch_ok,
        require_is_free=require_is_free,
        dataset=dataset,
    ).distribution_policy
