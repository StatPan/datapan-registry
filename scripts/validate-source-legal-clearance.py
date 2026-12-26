#!/usr/bin/env python3
"""Validate positive whitelist clearance for all checked-in source profiles."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

try:
    import jsonschema
except ImportError as exc:  # pragma: no cover - environment guard
    raise SystemExit(
        "missing dependency: install jsonschema before running legal clearance validation"
    ) from exc


DEFAULT_POLICY_PATH = pathlib.Path("policy/source-legal-clearance.v1.json")
DEFAULT_SCHEMA_PATH = pathlib.Path(
    "schemas/datapan.source-legal-clearance.v1.schema.json"
)
DEFAULT_SOURCES_DIR = pathlib.Path("sources")
REQUIRED_ATTRIBUTION_FIELDS = frozenset(
    {"source_provider", "dataset_title", "observed_at", "license_code"}
)


def _load_json(path: pathlib.Path) -> object:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def validate_clearance(
    policy_path: pathlib.Path = DEFAULT_POLICY_PATH,
    schema_path: pathlib.Path = DEFAULT_SCHEMA_PATH,
    sources_dir: pathlib.Path = DEFAULT_SOURCES_DIR,
) -> list[str]:
    """Return validation error messages (empty list means positive whitelist gates pass)."""
    errors: list[str] = []

    try:
        schema = _load_json(schema_path)
    except Exception as exc:  # noqa: BLE001
        return [f"failed to load schema {schema_path}: {exc}"]

    try:
        policy = _load_json(policy_path)
    except Exception as exc:  # noqa: BLE001
        return [f"failed to load legal clearance policy {policy_path}: {exc}"]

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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", default=DEFAULT_POLICY_PATH, type=pathlib.Path)
    parser.add_argument("--schema", default=DEFAULT_SCHEMA_PATH, type=pathlib.Path)
    parser.add_argument("--sources-dir", default=DEFAULT_SOURCES_DIR, type=pathlib.Path)
    args = parser.parse_args()

    errors = validate_clearance(
        policy_path=args.policy,
        schema_path=args.schema,
        sources_dir=args.sources_dir,
    )
    if errors:
        for err in errors:
            print(f"FAIL {err}", file=sys.stderr)
        return 1

    policy = _load_json(args.policy)
    assert isinstance(policy, dict)
    for entry in policy["sources"]:
        modes = ",".join(entry["allowed_delivery_modes"])
        print(
            f"ok {entry['source_id']}: status={entry['clearance_status']} modes=[{modes}]"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
