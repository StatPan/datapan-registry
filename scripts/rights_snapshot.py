"""Validate the complete join before any generator writes output."""
import hashlib
import ipaddress
import json
import logging
import re
import runpy
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

import jsonschema

from source_legal_clearance import canonicalize_source_id, parse_utc_timestamp

# Weekly refresh plus one missed cycle; output timestamps are not a clock.
MAX_AGE = timedelta(days=14)
_PATH_TYPE = type(Path())
SCHEMA = Path(__file__).resolve().parents[1] / "schemas/datapan.source-rights.v1.schema.json"


def load_unique_json(path: Path):
    if type(path) is not _PATH_TYPE:
        raise ValueError("original JSON path required")
    return _parse_unique_json(path.read_bytes())


def _load_registry(source_input: Path | bytes, manifest: dict):
    """Hash and parse one read; JSON reserialization cannot prove file identity."""
    raw = source_input.read_bytes() if type(source_input) is _PATH_TYPE else source_input
    if type(raw) is not bytes:
        raise ValueError("original registry bytes required for provenance")
    source = manifest.get("source_snapshot") if isinstance(manifest, dict) else None
    if (not isinstance(source, dict) or source.get("bytes") != len(raw)
            or source.get("sha256") != hashlib.sha256(raw).hexdigest()):
        raise ValueError("registry bytes do not match manifest source_snapshot")
    return _parse_unique_json(raw)


def _parse_unique_json(raw: bytes):
    """Reject repeated members at any depth before dict conversion loses evidence."""
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON member")
        return obj

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)


def _registry_index(rows: list) -> dict[str, dict]:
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
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or value != value.strip():
        raise ValueError("invalid registry upstream key")
    return value


_generator = runpy.run_path(str(Path(__file__).with_name("generate-data-go-kr-operation-manifest.py")))
_MANIFEST = jsonschema.Draft202012Validator(json.loads(
    SCHEMA.with_name("datapan.data-go-kr-operation-manifest.v1.schema.json").read_text(encoding="utf-8")
))


def check_endpoint(endpoint):
    """Validate the original transport before URL parsing can discard controls."""
    if (not endpoint.startswith(("https://", "http://")) or "#" in endpoint or "\\" in endpoint
            or any(c.isspace() or not c.isprintable() for c in endpoint)
            or re.search(r"%(?![0-9a-fA-F]{2})", endpoint)):
        raise ValueError("invalid operation endpoint")
    url = urlsplit(endpoint)
    host = url.hostname
    if (not host or url.username is not None or url.port == 0 or "%" in url.netloc
            or not re.fullmatch(r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::[0-9]+)?", url.netloc)):
        raise ValueError("invalid endpoint authority")
    if ":" in host or host.rsplit(".", 1)[-1].isdigit():
        ipaddress.ip_address(host)
    elif len(host) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                                for label in host.split(".")):
        raise ValueError("invalid endpoint host")
    path = unquote(url.path, errors="strict")
    if (not path.startswith("/") or "//" in path or "\\" in path or "%" in path
            or path.count("/") != url.path.count("/") or any(not c.isprintable() for c in path)
            or any(part in (".", "..") for part in path.split("/"))):
        raise ValueError("invalid endpoint path")


def parameter_index(rows):
    if not isinstance(rows, list):
        raise ValueError("invalid parameter list")
    # Preserve the declaration order of distinct names. Within each name,
    # prefer a nonempty description, then lexical order, never arrival order.
    result = {}
    differences = set()
    for row in rows:
        name = required_id(row, "name")
        if name not in result:
            result[name] = row
            continue
        previous = result[name]
        if parameter_structure(previous) != parameter_structure(row):
            raise ValueError("conflicting parameter definitions")
        if description_key(previous) != description_key(row):
            differences.add(name)
            result[name] = min(previous, row, key=description_key)
    if differences:
        logging.getLogger(__name__).warning("normalized description differences: %d", len(differences))
    return result


def parameter_structure(row):
    # JSON comparison distinguishes booleans from numbers, including in enums.
    fields = {k: v for k, v in row.items() if k not in ("label", "description")}
    return json.dumps(fields, sort_keys=True, allow_nan=False)


def description_key(row):
    for field in ("label", "description"):
        if row.get(field) is not None and not isinstance(row[field], str):
            raise ValueError("invalid parameter description")
    text = row.get("label") or row.get("description") or ""
    return not text.strip(), text, json.dumps(row, sort_keys=True)


def catalog_url(dataset_id):
    if not re.fullmatch(r"[1-9][0-9]*", dataset_id):
        raise ValueError("invalid data.go.kr dataset ID")
    return f"https://www.data.go.kr/catalog/{dataset_id}/openapi.json"


def check_portal(dataset_id, url):
    # Both spellings identify exactly one dataset. Unique IDs plus this binding
    # also rule out duplicate portals, without restricting shared API endpoints.
    if url not in (catalog_url(dataset_id), f"https://www.data.go.kr/data/{dataset_id}/openapi.do"):
        raise ValueError("conflicting or missing data.go.kr portal URL")


def check_operation_url(dataset_id, system, url, raw):
    catalog = catalog_url(dataset_id)
    if system == "data.go.kr":
        if url != catalog:
            raise ValueError("conflicting operation source_url")
    elif system == "safetydata.go.kr":
        match = re.fullmatch(r"https://www[.]safetydata[.]go[.]kr/disaster-data/view[?]dataSn=([0-9]+)", url)
        if not match or raw.get("data_sn", match[1]) != match[1]:
            raise ValueError("conflicting safetydata operation URL")
    else:
        raise ValueError("unexpected operation source_system")


def check_aliases(row, dataset_id, *, context=""):
    if not isinstance(row, dict):
        raise ValueError("invalid source metadata")
    if "portal_url" in row:
        check_portal(dataset_id, row["portal_url"])
    if "meta_url" in row and row["meta_url"] != catalog_url(dataset_id):
        raise ValueError("conflicting meta_url")
    for field in ("provider", "source_id"):
        if field in row and canonicalize_source_id(required_id(row, field)) != "data_go_kr":
            raise ValueError(f"conflicting {context}{field}")
    for field in ("spec_id", "dataset_id", "list_id"):
        if field in row and required_id(row, field) != dataset_id:
            raise ValueError(f"conflicting {context}{field}")


@lru_cache(maxsize=1)
def validate_contract(serialized):
    # Cache only success for identical immutable content, never a mutable dict.
    manifest = json.loads(serialized)
    if not _MANIFEST.is_valid(manifest):
        raise ValueError("invalid operation manifest v1")
    if manifest["identity_contract"]["fields"] != _generator["IDENTITY_FIELDS"]:
        raise ValueError("unexpected operation identity contract")
    ops = manifest["operations"]
    summary = manifest["summary"]
    protocols = Counter(op["protocol"] for op in ops)
    if (summary["api_operations"] != len(ops)
            or summary["protocols"] != {k: protocols[k] for k in ("REST", "SOAP")}
            or summary["eligibility"] != Counter(op["eligibility"]["status"] for op in ops)):
        raise ValueError("inconsistent operation summary")
    for op in ops:
        prov, transport = op["provenance"], op["transport"]
        url = required_id(prov, "source_url")
        check_operation_url(prov["dataset_id"], prov["source_system"], url, {})
        endpoint = transport["endpoint"]
        if endpoint is not None:
            required_id(transport, "endpoint")
        readiness, eligibility = op["call_readiness"], op["eligibility"]
        required_id(readiness, "reason")
        missing = endpoint is None
        if (missing != (readiness["status"] == "endpoint_missing")
                or missing != (eligibility["status"] == "excluded")
                or missing != (eligibility["excluded_reason"] == "endpoint_missing")
                or (readiness["status"] == "approval_required") != (eligibility["status"] == "approval_required")
                or (eligibility["status"] == "approval_required") != (eligibility["excluded_reason"] == "required_parameter_approval")):
            raise ValueError("inconsistent endpoint eligibility")
        if op["protocol"] == "SOAP":
            method = required_id(transport, "action")
            if transport["method"] is not None or transport["method_evidence"] != "soap_action":
                raise ValueError("invalid SOAP transport")
        else:
            method = "GET"
            if transport["method"] != method or transport["action"] is not None or transport["method_evidence"] == "soap_action":
                raise ValueError("invalid REST transport")
        fields = [prov["provider"], prov["dataset_id"], op["protocol"], prov["source_system"],
                  prov["upstream_operation_key"], endpoint or "", method, prov["operation_name"]]
        if op["operation_id"] != _generator["length_prefixed_sha256"](fields):
            raise ValueError("operation identity does not match metadata")
        req = op["requirements"]
        params = req["all_request_parameters"]
        parameter_index(params)
        _, auth, approval = _generator["parameter_rows"]({"request_params": params})
        if auth != req["auth_parameter_names"] or approval != req["approval_parameter_names"]:
            raise ValueError("conflicting parameter identities")


def _validate_source_identities(manifest, registry):
    """Admit the complete data.go.kr join before filtering or emitting any operation."""
    systems = {}

    def register_system(dataset_id, system):
        if system not in ("data.go.kr", "safetydata.go.kr"):
            raise ValueError("unexpected operation source_system")
        if systems.setdefault(dataset_id, system) != system:
            raise ValueError("conflicting operation source_system for dataset")

    validate_contract(json.dumps(manifest, ensure_ascii=False, allow_nan=False))
    projected = {}
    keyed = {}
    unkeyed = set()
    keyed_names = set()
    for dataset_id, row in (registry or {}).items():
        required_id(row, "provider")
        check_aliases(row, dataset_id)
        if "source_url" in row and row["source_url"] != catalog_url(dataset_id):
            raise ValueError("conflicting dataset source_url")
        if "source_system" in row:
            register_system(dataset_id, required_id(row, "source_system"))
        # The dataset's source.system identifies the portal, not the upstream
        # operation. A data.go.kr dataset may legitimately use safetydata.go.kr.
        source = row.get("source", {})
        check_aliases(source, dataset_id)
        check_portal(dataset_id, source.get("url"))
        if required_id(source, "system") != "data.go.kr":
            raise ValueError("conflicting registry portal")
        raw = source.get("raw", {})
        check_aliases(raw, dataset_id)
        for record in (source, raw):
            if (record.get("source_system", "data.go.kr") != "data.go.kr"
                    or record.get("source_url", catalog_url(dataset_id)) != catalog_url(dataset_id)):
                raise ValueError("conflicting registry portal metadata")
        operations = row.get("operations", [])
        if not isinstance(operations, list):
            raise ValueError("invalid registry operations")
        for operation in operations:
            if not isinstance(operation, dict):
                raise ValueError("invalid registry operation")
            # Keep the original rows intact for the manifest projection below.
            normalized = operation.copy()
            for field in ("request_params", "response_params"):
                if field in operation:
                    normalized[field] = list(parameter_index(operation[field]).values())
            check_aliases(operation, dataset_id)
            source = operation.get("source", {})
            check_aliases(source, dataset_id)
            raw = source.get("raw", {})
            check_aliases(raw, dataset_id)
            system = required_id(source, "system")
            url = required_id(source, "url")
            register_system(dataset_id, system)
            check_operation_url(dataset_id, system, url, raw)
            if any(r.get("source_url", url) != url or r.get("source_system", system) != system
                   for r in (operation, source, raw)):
                raise ValueError("conflicting registry operation source")
            for field in ("source_url", "endpoint", "protocol", "operation_id", "upstream_operation_key"):
                if field in operation:
                    required_id(operation, field)
            name = (dataset_id, operation_name(operation, "name"))
            upstream_key = registry_operation_key(source)
            if not upstream_key and _generator["protocol_for"](row, operation):
                raise ValueError("missing registry upstream key")
            if name in unkeyed or (not upstream_key and name in keyed_names):
                raise ValueError("ambiguous registry operation name")
            if upstream_key:
                identity = (dataset_id, upstream_key)
                if identity in keyed:
                    raise ValueError("duplicate registry operation key")
                keyed[identity] = normalized
                keyed_names.add(name)
            else:
                unkeyed.add(name)

    # Rebuild keyed operations from the actual registry, not the supplied digest.
    if registry is not None:
        rows = list(registry.values())
        projections, _ = _generator["project_operations"](rows)
        for item in projections:
            prov = item["provenance"]
            projected[prov["dataset_id"], prov["upstream_operation_key"]] = item
    operations = manifest["operations"]
    admitted = []
    malformed = 0
    upstream = set()
    for op in unique_index(operations, "operation_id").values():
        provenance = op.get("provenance")
        dataset_id = required_id(provenance, "dataset_id")
        provider = required_id(provenance, "provider")
        if provider != "data.go.kr":
            raise ValueError("unexpected manifest provider")
        register_system(dataset_id, required_id(provenance, "source_system"))
        upstream_key = required_id(provenance, "upstream_operation_key")
        key = (dataset_id, provider, upstream_key)
        if key in upstream:
            raise ValueError("duplicate upstream_operation_key for dataset")
        upstream.add(key)
        name = operation_name(provenance)
        metadata = keyed.get((dataset_id, upstream_key))
        if metadata is not None and operation_name(metadata, "name") != name:
            raise ValueError("registry operation name conflicts with manifest")
        if registry is None:  # Manifest-only resolver, without rights.
            metadata = {}
        else:
            # Names are not identity evidence, even when unique in this snapshot.
            if metadata is None:
                raise ValueError("missing registry operation for manifest key")
            if projected.pop((dataset_id, upstream_key), None) != op:
                raise ValueError("manifest conflicts with registry operation")
        aliases = {"source_url": provenance["source_url"], "upstream_operation_key": upstream_key,
                   "operation_id": op["operation_id"], "protocol": op["protocol"],
                   "endpoint": op["transport"]["endpoint"], "operation_name": provenance["operation_name"]}
        source = metadata.get("source") or {}
        aliases.update(http_method=op["transport"]["method"], source_system=provenance["source_system"], method=op["transport"]["method"],
                       action=op["transport"]["action"], method_evidence=op["transport"]["method_evidence"])
        if (any(record.get(k, v) != v for record in (metadata, source, source.get("raw", {})) for k, v in aliases.items())
                or source.get("url", aliases["source_url"]) != aliases["source_url"]):
            raise ValueError("conflicting registry operation metadata")
        # Exclusion is a transport decision, never a shortcut past identity checks.
        if aliases["endpoint"] is None:
            continue
        try:
            check_endpoint(aliases["endpoint"])
        except ValueError:
            malformed += 1
            continue
        admitted.append((op, dataset_id, provider, metadata))
    if projected or keyed.keys() - {(ds, key) for ds, _, key in upstream}:
        raise ValueError("registry operations missing from manifest")
    if malformed:
        if not admitted:
            raise ValueError("no valid operation endpoint; refusing empty replacement")
        logging.getLogger(__name__).warning("excluded malformed operation endpoints: %d", malformed)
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


def _check_observations(rights, registry, now=None):
    """Check every observation, including filtered datasets."""
    clock = datetime.now(UTC) if now is None else now
    for key, row in rights.items():
        if required_id(row, "spec_id") != key or key not in registry:
            raise ValueError("inconsistent observation identity")
        check_aliases(row, key, context="rights ")
        if row.get("source_url") != catalog_url(key):
            raise ValueError("conflicting rights source_url")
        check_time(row, "observed_at", clock)


def _rights_schema():
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    # Accept only the optional expiry extension on top of the v1 contract.
    for node in (schema, schema["$defs"]["entry"]):
        node["properties"]["expires_at"] = {"type": "string", "format": "date-time"}
    return schema


def load_join(manifest_path: Path, registry: Path | bytes, rights: Path | None, now=None, *, catalog=False):
    """Admit one private parse of each original, never caller-owned rows or maps."""
    if type(manifest_path) is not _PATH_TYPE:
        raise ValueError("original operation manifest path required")
    manifest = load_unique_json(manifest_path)
    rows = _load_registry(registry, manifest)
    if catalog and isinstance(rows, dict):
        if rows.keys() not in ({"specs"}, {"services"}):
            raise ValueError("expected exactly one registry section: specs or services")
        rows = next(iter(rows.values()))
    index = _registry_index(rows)
    snapshot, observations = None, {}
    if rights is not None:
        if type(rights) is not _PATH_TYPE:
            raise ValueError("original source-rights path and digest required")
        pin = rights.with_name(rights.name + ".sha256")
        if pin.is_symlink() or rights.is_symlink() or not pin.is_file():
            raise ValueError("missing source-rights digest")
        expected = pin.read_bytes().strip()
        raw = rights.read_bytes()
        if type(raw) is not bytes or expected != hashlib.sha256(raw).hexdigest().encode():
            raise ValueError("source-rights digest mismatch")
        snapshot = _parse_unique_json(raw)
        observations = _validated_rights(snapshot, index, now)
    elif catalog:
        raise ValueError("catalog requires source rights")
    admitted = _validate_source_identities(manifest, index)
    return manifest, index, admitted, snapshot, observations


def manifest_only_operations(manifest):
    return _validate_source_identities(manifest, None)


def _validated_rights(snapshot, registry, now=None):
    validator = jsonschema.Draft202012Validator(_rights_schema(), format_checker=jsonschema.FormatChecker())
    if not validator.is_valid(snapshot):
        raise ValueError("invalid source-rights v1 snapshot")
    for field in ("observation_source", "rights_boundary_note", "provider"):
        required_id(snapshot, field)
    rights = unique_index(snapshot["entries"], "spec_id")
    if snapshot["entry_count"] != len(rights):
        raise ValueError("inconsistent rights count")
    if canonicalize_source_id(snapshot["provider"]) != "data_go_kr":
        raise ValueError("unexpected rights source")
    now = datetime.now(UTC) if now is None else now
    check_time(snapshot, "generated_at", now)
    _check_observations(rights, registry, now)
    # Optional on the wire, but an unknown price cannot grant hosted access.
    return {key: {"is_free": None} | restrict_expiry(row, snapshot) for key, row in rights.items()}


def restrict_expiry(row, container):
    """Carry the earliest deadline into a detached observation without changing the source."""
    if "expires_at" not in container:
        return row
    deadline = parse_utc_timestamp(container["expires_at"])
    if deadline is None:
        raise ValueError("invalid container expiry")
    if "expires_at" in row and parse_utc_timestamp(row["expires_at"]) <= deadline:
        return row
    return row | {"expires_at": container["expires_at"]}
