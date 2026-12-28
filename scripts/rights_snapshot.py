"""Validate the complete join before any generator writes output."""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema

from source_legal_clearance import canonicalize_source_id, parse_utc_timestamp

# Weekly refresh plus one missed cycle; output timestamps are not a clock.
MAX_AGE = timedelta(days=14)
SCHEMA = Path(__file__).resolve().parents[1] / "schemas/datapan.source-rights.v1.schema.json"


def load_unique_json(path: Path):
    """Reject repeated members at any depth before dict conversion loses evidence."""
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON member")
        return obj

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)


def registry_index(rows: list) -> dict[str, dict]:
    if not isinstance(rows, list):
        raise ValueError("expected registry rows")
    return unique_index(rows, "id")


def required_id(row, field):
    key = row.get(field) if isinstance(row, dict) else None
    if not isinstance(key, str) or not key.strip() or key != key.strip():
        raise ValueError(f"missing or ambiguous {field}")
    return key


def unique_index(rows, field):
    result = {}
    for row in rows:
        key = required_id(row, field)
        if key in result:
            raise ValueError(f"duplicate {field}")
        result[key] = row
    return result


def manifest_operations(manifest):
    """Validate identities before filtering by dataset, protocol or endpoint."""
    operations = manifest.get("operations")
    if not isinstance(operations, list) or not operations:
        raise ValueError("missing manifest operations")
    providers = {}
    for op in unique_index(operations, "operation_id").values():
        provenance = op.get("provenance")
        dataset_id = required_id(provenance, "dataset_id")
        required_id(provenance, "upstream_operation_key")
        provider = operation_provider(provenance)
        if providers.setdefault(dataset_id, provider) != provider:
            raise ValueError("conflicting operation providers for dataset")
        yield op, dataset_id, provider


def operation_provider(provenance):
    provider = provenance.get("provider") if isinstance(provenance, dict) else None
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("missing operation provider")
    return provider.strip()


def check_time(record, field, now):
    clock = datetime.now(UTC) if now is None else parse_utc_timestamp(now)
    if clock is None:
        raise ValueError("invalid validation clock")
    stamp = parse_utc_timestamp(record.get(field))
    if stamp is None or not clock - MAX_AGE <= stamp <= clock:
        raise ValueError(f"stale or invalid {field}")
    if "expires_at" in record:
        expiry = parse_utc_timestamp(record["expires_at"])
        if expiry is None or expiry <= clock:
            raise ValueError("expired source rights")


def validated_rights(snapshot, registry, now=None):
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    # Accept only the optional expiry extension on top of the v1 contract.
    for node in (schema, schema["$defs"]["entry"]):
        node["properties"]["expires_at"] = {"type": "string", "format": "date-time"}
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    if not validator.is_valid(snapshot):
        raise ValueError("invalid source-rights v1 snapshot")
    rights = unique_index(snapshot["entries"], "spec_id")
    if snapshot["entry_count"] != len(rights) or not rights.keys() <= registry.keys():
        raise ValueError("inconsistent rights count or missing registry identity")
    if canonicalize_source_id(snapshot["provider"]) != "data_go_kr":
        raise ValueError("unexpected rights source")
    now = datetime.now(UTC) if now is None else now
    check_time(snapshot, "generated_at", now)
    for row in rights.values():
        if canonicalize_source_id(row["provider"]) != "data_go_kr":
            raise ValueError("missing or conflicting rights provider")
        check_time(row, "observed_at", now)
    # Optional on the wire, but an unknown price cannot grant hosted access.
    return {key: {"is_free": None} | row for key, row in rights.items()}
