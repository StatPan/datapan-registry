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


def operation_name(row, field="operation_name"):
    name = row.get(field)
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"missing or blank {field}")
    return name.strip()


def registry_operation_key(source):
    # Same identity as generate-data-go-kr-operation-manifest. Non-API rows
    # can lack an upstream key; never treat the empty string as an identity.
    raw = source.get("raw") or {}
    if source.get("system") == "safetydata.go.kr":
        value = raw.get("source_interface_id") or raw.get("data_sn")
    elif raw.get("operation_declaration_id") is not None:
        value = raw.get("operation_declaration_key")
    else:
        value = raw.get("operation_seq")
    return str(value or "").strip()


def validate_source_identities(manifest, registry):
    """Admit the complete data.go.kr join before filtering or emitting any operation."""
    systems = {}

    def register_system(dataset_id, system):
        if system not in ("data.go.kr", "safetydata.go.kr"):
            raise ValueError("unexpected operation source_system")
        if systems.setdefault(dataset_id, system) != system:
            raise ValueError("conflicting operation source_system for dataset")

    def check_source(row):
        provider = required_id(row, "provider")
        if canonicalize_source_id(provider) != "data_go_kr":
            raise ValueError("conflicting provider")
        if "source_id" in row and canonicalize_source_id(required_id(row, "source_id")) != "data_go_kr":
            raise ValueError("conflicting source_id")
        return provider

    keyed = {}
    unkeyed = {}
    named_keys = {}
    for dataset_id, row in registry.items():
        check_source(row)
        if "source_system" in row:
            register_system(dataset_id, required_id(row, "source_system"))
        # The dataset's source.system identifies the portal, not the upstream
        # operation. A data.go.kr dataset may legitimately use safetydata.go.kr.
        source = row.get("source") or {}
        if "system" in source and required_id(source, "system") != "data.go.kr":
            raise ValueError("conflicting registry portal")
        for operation in row.get("operations") or []:
            if not isinstance(operation, dict):
                raise ValueError("invalid registry operation")
            if "provider" in operation:
                check_source(operation)
            source = operation.get("source") or {}
            name = (dataset_id, operation_name(operation, "name"))
            upstream_key = registry_operation_key(source)
            if name in unkeyed or (not upstream_key and name in named_keys):
                raise ValueError("ambiguous registry operation name")
            if upstream_key:
                identity = (dataset_id, upstream_key)
                if identity in keyed:
                    raise ValueError("duplicate registry operation key")
                keyed[identity] = operation
                named_keys.setdefault(name, set()).add(upstream_key)
            else:
                unkeyed[name] = operation
            if "system" in source:
                register_system(dataset_id, required_id(source, "system"))
            if "source_system" in operation:
                register_system(dataset_id, required_id(operation, "source_system"))

    operations = manifest.get("operations") if isinstance(manifest, dict) else None
    if not isinstance(operations, list) or not operations:
        raise ValueError("missing manifest operations")
    admitted = []
    upstream = set()
    for op in unique_index(operations, "operation_id").values():
        provenance = op.get("provenance")
        dataset_id = required_id(provenance, "dataset_id")
        provider = check_source(provenance)
        if provider != "data.go.kr":
            raise ValueError("unexpected manifest provider")
        register_system(dataset_id, required_id(provenance, "source_system"))
        upstream_key = required_id(provenance, "upstream_operation_key")
        key = (dataset_id, provider, upstream_key)
        if key in upstream:
            raise ValueError("duplicate upstream_operation_key for dataset")
        upstream.add(key)
        name = (dataset_id, operation_name(provenance))
        metadata = keyed.get((dataset_id, upstream_key))
        if metadata is not None and operation_name(metadata, "name") != name[1]:
            raise ValueError("registry operation name conflicts with manifest")
        if metadata is None and name in named_keys:
            raise ValueError("registry operation key conflicts with manifest")
        admitted.append((op, dataset_id, provider, metadata or unkeyed.get(name, {})))
    for (dataset_id, _), keys in named_keys.items():
        if len(keys) > 1 and any((dataset_id, "data.go.kr", k) not in upstream for k in keys):
            raise ValueError("unresolved duplicate registry operation name")
    return admitted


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
        # An archived entry must not outlive its enclosing snapshot.
        if "expires_at" in snapshot and (
            "expires_at" not in row
            or parse_utc_timestamp(snapshot["expires_at"]) < parse_utc_timestamp(row["expires_at"])
        ):
            rights[row["spec_id"]] = row | {"expires_at": snapshot["expires_at"]}
    # Optional on the wire, but an unknown price cannot grant hosted access.
    return {key: {"is_free": None} | row for key, row in rights.items()}
