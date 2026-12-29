#!/usr/bin/env python3
"""Validate positive whitelist clearance for all checked-in source profiles."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from source_legal_clearance import validate_clearance_payload  # noqa: E402


DEFAULT_POLICY_PATH = pathlib.Path("policy/source-legal-clearance.v1.json")
DEFAULT_SCHEMA_PATH = pathlib.Path(
    "schemas/datapan.source-legal-clearance.v1.schema.json"
)
DEFAULT_SOURCES_DIR = pathlib.Path("sources")
def _load_json(path: pathlib.Path) -> object:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def validate_clearance(
    policy_path: pathlib.Path = DEFAULT_POLICY_PATH,
    schema_path: pathlib.Path = DEFAULT_SCHEMA_PATH,
    sources_dir: pathlib.Path = DEFAULT_SOURCES_DIR,
) -> list[str]:
    """Return validation error messages (empty list means positive whitelist gates pass)."""
    try:
        schema = _load_json(schema_path)
    except Exception as exc:  # noqa: BLE001
        return [f"failed to load schema {schema_path}: {exc}"]

    try:
        policy = _load_json(policy_path)
    except Exception as exc:  # noqa: BLE001
        return [f"failed to load legal clearance policy {policy_path}: {exc}"]

    return validate_clearance_payload(policy, schema, sources_dir)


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
