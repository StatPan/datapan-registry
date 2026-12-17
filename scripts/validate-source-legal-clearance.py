#!/usr/bin/env python3
"""Validate fail-closed legal and ToS onboarding clearance for all checked-in sources."""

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
DEFAULT_SCHEMA_PATH = pathlib.Path("schemas/datapan.source-legal-clearance.v1.schema.json")
DEFAULT_SOURCES_DIR = pathlib.Path("sources")


def _load_json(path: pathlib.Path) -> object:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def validate_clearance(
    policy_path: pathlib.Path = DEFAULT_POLICY_PATH,
    schema_path: pathlib.Path = DEFAULT_SCHEMA_PATH,
    sources_dir: pathlib.Path = DEFAULT_SOURCES_DIR,
) -> list[str]:
    """Return validation error messages (empty list means all 4 legal gates pass)."""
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
            errors.append(f"duplicate source_id in legal clearance policy: {source_id}")
            continue
        seen_ids.add(source_id)

        review_status = entry["review_status"]
        default_zone = entry["default_zone"]
        tos = entry["tos_and_proxy_boundary"]
        third_party = entry["third_party_rights_boundary"]
        attribution = entry["attribution_and_modification_boundary"]
        privacy = entry["privacy_and_scope_boundary"]

        if review_status == "verified":
            tos_url = tos["tos_url"]
            if not isinstance(tos_url, str) or not tos_url.startswith(("http://", "https://")):
                errors.append(
                    f"{source_id}: verified status requires non-null http(s) tos_url"
                )
            if not isinstance(tos["tos_reviewed_at"], str) or not tos["tos_reviewed_at"]:
                errors.append(
                    f"{source_id}: verified status requires non-null tos_reviewed_at"
                )

        if review_status == "pending_review" and default_zone != "zone_a_byo_only":
            errors.append(
                f"{source_id}: pending_review must fail closed to default_zone=zone_a_byo_only"
            )

        if review_status == "blocked" and default_zone != "blocked":
            errors.append(
                f"{source_id}: blocked review_status requires default_zone=blocked"
            )

        if default_zone == "zone_b_hosted_eligible":
            if review_status != "verified":
                errors.append(
                    f"{source_id}: zone_b_hosted_eligible requires review_status=verified"
                )
            if tos["hosted_derived_layer_allowed"] is not True:
                errors.append(
                    f"{source_id}: zone_b_hosted_eligible requires hosted_derived_layer_allowed=true"
                )
            if third_party["policy"] == "prohibited":
                errors.append(
                    f"{source_id}: zone_b_hosted_eligible forbidden when third_party_rights_boundary.policy=prohibited"
                )
            if privacy["pii_risk"] == "personal_data_blocked":
                errors.append(
                    f"{source_id}: zone_b_hosted_eligible forbidden when pii_risk=personal_data_blocked"
                )

        if third_party["policy"] == "mixed_per_dataset_fail_closed":
            if third_party["requires_dataset_level_whitelist"] is not True:
                errors.append(
                    f"{source_id}: mixed_per_dataset_fail_closed requires requires_dataset_level_whitelist=true"
                )
            if entry["zone_b_requires_dataset_whitelist"] is not True:
                errors.append(
                    f"{source_id}: mixed_per_dataset_fail_closed requires zone_b_requires_dataset_whitelist=true"
                )

        if attribution["attribution_required"] is True and not attribution["attribution_fields"]:
            errors.append(
                f"{source_id}: attribution_required=true requires non-empty attribution_fields"
            )

        if privacy["non_government_disclaimer_required"] is not True:
            errors.append(
                f"{source_id}: non_government_disclaimer_required must be true"
            )

    missing_ids = sorted(expected_source_ids - seen_ids)
    if missing_ids:
        errors.append(
            "sources/*.json missing legal clearance entries: " + ", ".join(missing_ids)
        )
    unknown_ids = sorted(seen_ids - expected_source_ids)
    if unknown_ids:
        errors.append(
            "legal clearance policy contains unknown source_ids without sources/*.json: "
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
        print(
            f"ok {entry['source_id']}: status={entry['review_status']} zone={entry['default_zone']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
