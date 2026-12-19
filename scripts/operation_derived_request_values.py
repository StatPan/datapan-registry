"""Deterministic offline derivation from independently pinned JSON evidence.

No filesystem, fetch, request, catalogue mutation, or activation interface.
See contracts/operation-derived-request-values/README.md for the trust boundary.
"""

import hashlib
import html
import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


CONTRACT = "operation-derived-request-values.v1"
_ROLES = frozenset({"operation", "joint", "rule", "operator", "table", "row", "query"})
_KINDS = frozenset({"page", "page_size", "format", "code", "date"})
_SHA = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,96}")
_NAME = re.compile(r"(?:([A-Za-z_][A-Za-z0-9_]{0,63})|cond\[([A-Za-z_][A-Za-z0-9_]{0,63})::EQ\])")
_URL = re.compile(r"https://[A-Za-z0-9.-]+(/[A-Za-z0-9_.~/-]*)?")
_CODE = re.compile(r"[0-9]{1,7}")
_SELECTOR = re.compile(r"[ -~]{0,1024}")
_MAX_CAPTURE_AGE = timedelta(days=30)
# Closed vocabulary for the pinned portal dialect. Match the entire statement,
# never a positive substring inside a negation or a qualified comparison.
# An unqualified code label is neutral only on a wire EQ slot; it does not
# replace the independent code table or the exact-day operator evidence.
_PORTAL_EQ_TEXT = {
    "cond[BASE_DATE::EQ]": ("date", {"기준일과 일치", "exact day"}),
    "cond[OPN_ATMY_GRP_CD::EQ]": ("code", {"개방자치단체코드", "이상 여부 코드(001: 정상, 002: 이상)"}),
    "cond[exmn_ymd::EQ]": ("date", {"검색값과 조사일자가 일치하는 데이터를 검색"}),
    "cond[clcln_ymd::EQ]": ("date", {"검색값과 정산일자가 일치하는 데이터를 검색"}),
    "cond[spmt_ymd::EQ]": ("date", {"검색값과 출하일자가 일치하는 데이터를 검색"}),
    "cond[trhl_cd::EQ]": ("code", {"검색값과 공판장코드가 일치하는 데이터를 검색"}),
    "cond[ctgry_cd::EQ]": ("code", {"검색값과 부류코드가 일치하는 데이터를 검색"}),
    "cond[item_cd::EQ]": ("code", {"검색값과 품목코드가 일치하는 데이터를 검색"}),
    "cond[sgg_cd::EQ]": ("code", {"검색값과 시군구코드가 일치하는 데이터를 검색"}),
}
_RAW_PARAMETER_KEYS = frozenset({"name", "description", "type", "required", "in", "default", "example", "x-example",
                                 "format", "enum", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
                                 "minLength", "maxLength", "multipleOf"})
_OP = re.compile(r"data_go_kr:[0-9]{1,16}:[0-9]{1,16}")
# #993 receipt rule, restricted to the UTC whole-second precision of this contract.
_TIMESTAMP = re.compile(
    r"(?P<whole>[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])(?P<offset>Z)"
)
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ZONE = re.compile(r"(?:UTC|[A-Za-z_+-]+(?:/[A-Za-z0-9_+-]+)+)")
_SECRET_NAME = re.compile(r"auth|key|token|secret|passw|credential|cookie|session|signature|apikey|ssn|rrn|email|phone")
_COMMON = frozenset({"role", "scope", "parameter", "authority", "captured_at", "valid_from", "valid_until"})


@dataclass(frozen=True)
class EvidenceRef:
    """One grant from a trusted manifest, not from a candidate or the blob."""

    role: str
    parameter: str | None
    authority: str
    sha256: str
    pointer: str
    source_url: str
    source_sha256: str
    source_pointer: str


class _Blocked(Exception):
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason


def _require(condition, reason, *, missing=False):
    if not condition:
        raise _Blocked("missing_evidence" if missing else "rejected", reason)


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _timestamp(value):
    _require(_matches(_TIMESTAMP, value), "invalid_timestamp")
    try:
        result = datetime.fromisoformat(value)
        _require(result.isoformat(timespec="seconds").replace("+00:00", "Z") == value, "invalid_timestamp")
        return result
    except ValueError:
        raise _Blocked("rejected", "invalid_timestamp") from None


def _date(value):
    _require(_matches(_DAY, value), "invalid_calendar_date")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _Blocked("rejected", "invalid_calendar_date") from None


def _parameter(value):
    return (_matches(_NAME, value)
            and not _SECRET_NAME.search(value.replace("_", "").lower()))


def _parameter_base(value):
    direct, condition = _NAME.fullmatch(value).groups()
    return (direct or condition).replace("_", "").lower()


def _keys(record, *fields):
    _require(record.keys() == _COMMON.union(fields), "invalid_evidence_fields")


def _unique_keys(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate_json_key")
    return result


def _invalid_constant(_value):
    raise _Blocked("rejected", "invalid_evidence_json")


def _finite_float(value):
    number = float(value)
    _require(math.isfinite(number), "invalid_evidence_json")
    return number


def _json_document(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_float=_finite_float,
                      parse_constant=_invalid_constant)


def _pointer(document, pointer):
    """Resolve a canonical, plain RFC 6901 pointer without fallbacks."""
    if pointer == "":
        return document
    _require(pointer.startswith("/"), "invalid_evidence_pointer")
    for token in pointer[1:].split("/"):
        _require(not re.search(r"~(?![01])", token), "invalid_evidence_pointer")
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(document, dict) and token in document:
            document = document[token]
        elif (isinstance(document, list) and re.fullmatch(r"0|[1-9][0-9]{0,8}", token)
              and int(token) < len(document)):
            document = document[int(token)]
        else:
            raise _Blocked("rejected", "unresolved_evidence_pointer")
    return document


def _source_facts(record):
    # The issuer does not embed our provenance metadata or Registry digest preimage.
    excluded = {"role", "authority", "captured_at", "valid_from", "valid_until", "canonical_parameters"}
    return {name: value for name, value in record.items() if name not in excluded}


class _Evidence:
    def __init__(self, scope, now, authorities, refs, blobs):
        self.scope = scope
        self.now = now
        self.refs = {}
        self.used = set()
        self.documents = {}
        self.raw = {}
        self.sources = {}
        self.query_facts = None
        self.query_declarations = {}
        self.blobs = blobs
        _require(isinstance(refs, tuple) and len(refs) <= 128, "invalid_evidence_refs")
        for ref in refs:
            _require(isinstance(ref, EvidenceRef) and isinstance(ref.role, str) and ref.role in _ROLES
                     and _matches(_SHA, ref.sha256) and _matches(_SHA, ref.source_sha256)
                     and ref.sha256 != ref.source_sha256 and _matches(_URL, ref.source_url)
                     and len(ref.source_url) <= 512 and _matches(_SELECTOR, ref.pointer)
                     and _matches(_SELECTOR, ref.source_pointer), "invalid_evidence_ref")
            _require(_matches(_TOKEN, ref.authority) and ref.authority in authorities, "unknown_authority")
            _require(ref.parameter is None if ref.role in {"joint", "operation", "query"} else _parameter(ref.parameter),
                     "invalid_ref_parameter")
            key = (ref.role, ref.parameter)
            _require(key not in self.refs, "duplicate_evidence_ref")
            self.refs[key] = ref

    def _bytes(self, sha256):
        if sha256 not in self.raw:
            raw = self.blobs.get(sha256)
            _require(raw is not None, "missing_evidence_bytes", missing=True)
            _require(type(raw) is bytes and 0 < len(raw) <= 2 * 1024 * 1024, "invalid_evidence_bytes")
            _require(hashlib.sha256(raw).hexdigest() == sha256, "evidence_digest_mismatch")
            self.raw[sha256] = raw
        return self.raw[sha256]

    def _json(self, sha256, pointer):
        if sha256 not in self.documents:
            raw = self._bytes(sha256)
            try:
                self.documents[sha256] = _json_document(raw)
            except (ValueError, RecursionError):
                raise _Blocked("rejected", "invalid_evidence_json") from None
        return _pointer(self.documents[sha256], pointer)

    def _source(self, ref):
        pointer = ref.source_pointer
        if not pointer.startswith("bytes:"):
            return self._json(ref.source_sha256, pointer)
        match = re.fullmatch(r"bytes:(0|[1-9][0-9]{0,7}):([1-9][0-9]{0,7})(?:#(/.*))?", pointer)
        _require(match is not None, "invalid_source_byte_range")
        start, end = map(int, match.groups()[:2])
        raw = self._bytes(ref.source_sha256)
        _require(start < end <= len(raw), "invalid_source_byte_range")
        try:
            decoded = html.unescape(raw[start:end].decode("utf-8")) if match[3] else raw[start:end]
            return _pointer(_json_document(decoded.encode("utf-8") if isinstance(decoded, str) else decoded),
                            match[3] or "")
        except (ValueError, RecursionError):
            raise _Blocked("rejected", "invalid_source_assertion_json") from None

    def get(self, role, parameter=None):
        key = (role, parameter)
        ref = self.refs.get(key)
        _require(ref is not None, "missing_evidence_ref", missing=True)
        record = self._json(ref.sha256, ref.pointer)
        _require(isinstance(record, dict) and _COMMON <= record.keys(), "invalid_evidence_record")
        _require(record["scope"] == list(self.scope) and record["role"] == role
                 and record["parameter"] == parameter, "evidence_scope_mismatch")
        _require(record["authority"] == ref.authority, "evidence_authority_mismatch")
        start, end, captured = map(_timestamp, (record["valid_from"], record["valid_until"], record["captured_at"]))
        _require(start <= self.now < end and captured <= self.now and captured < end, "evidence_not_current")
        _require(self.now - captured <= _MAX_CAPTURE_AGE, "stale_evidence_capture")
        source = None if role == "query" else self._source(ref)
        if role not in {"table", "row", "query"}:
            semantic = self._swagger_rule(ref, record, source) if role == "rule" else None
            _require(isinstance(source, dict) and canonical_json(source if semantic is None else semantic)
                     == canonical_json(_source_facts(record)), "source_assertion_mismatch")
        self.sources[key] = source
        self.used.add(key)
        return record

    def _swagger_rule(self, ref, record, source):
        if self.query_facts is None or record.get("kind") not in ("page", "page_size", "format"):
            return None
        query_ref, query_record = self.query_facts
        if ref.source_sha256 != query_ref.source_sha256 or ref.source_url != query_ref.source_url:
            return None
        declaration = query_record["parameters"].get(ref.parameter)
        _require(declaration is not None and declaration["required"] is True
                 and ref.source_pointer == query_ref.source_pointer + declaration["pointer"].removesuffix("/required")
                 and isinstance(source, dict) and source.get("name") == ref.parameter,
                 "swagger_rule_parameter_unbound")
        kind = record["kind"]
        facts = {"scope": record["scope"], "parameter": ref.parameter, "kind": kind}
        if kind == "format":
            _require(source.get("type") == "string", "swagger_rule_parameter_unbound")
            facts["enum"] = source.get("enum")
        else:
            _require(source.get("type") == "integer" and source.get("exclusiveMinimum", False) is False
                     and source.get("exclusiveMaximum", False) is False and "enum" not in source
                     and "multipleOf" not in source, "swagger_rule_parameter_unbound")
            facts.update(minima=[source.get("minimum")], maximum=source.get("maximum"))
        return facts

    def output_refs(self):
        _require(self.used == self.refs.keys(), "unconsumed_evidence_ref")
        return [asdict(self.refs[key]) for key in sorted(self.refs)]


def _paging(kind, rule):
    _keys(rule, "kind", "minima", "maximum")
    minima = rule["minima"]
    _require(isinstance(minima, list) and len(minima) == 1, "ambiguous_paging_minimum")
    value = minima[0]
    maximum = rule["maximum"]
    _require(type(value) is int and 1 <= value <= (1 if kind == "page" else 10)
             and type(maximum) is int and maximum >= value, "unsafe_paging_minimum")
    return str(value)


def _format(rule):
    _keys(rule, "kind", "enum")
    enum = rule["enum"]
    _require(isinstance(enum, list) and len(enum) == 1, "ambiguous_format")
    _require(enum[0] in ("json", "xml"), "unsafe_format")
    return enum[0]


def _code(evidence, parameter, rule):
    _keys(rule, "kind", "table", "member")
    _require(_matches(_TOKEN, rule["table"]) and _matches(_TOKEN, rule["member"]), "invalid_code_applicability")
    table = evidence.get("table", parameter)
    row = evidence.get("row", parameter)
    _keys(table, "table", "rows")
    _keys(row, "table", "member", "value")
    table_ref = evidence.refs["table", parameter]
    row_ref = evidence.refs["row", parameter]
    _require(table_ref.sha256 == row_ref.sha256 and table_ref.authority == row_ref.authority
             and re.fullmatch(re.escape(table_ref.pointer) + r"/rows/(?:0|[1-9][0-9]{0,8})", row_ref.pointer),
             "code_row_not_in_table")
    _require(rule["table"] == table["table"] == row["table"] and rule["member"] == row["member"], "code_row_mismatch")
    rows = table["rows"]
    _require(isinstance(rows, list) and all(isinstance(item, dict) and _matches(_TOKEN, item.get("member")) for item in rows)
             and sum(item["member"] == rule["member"] for item in rows) == 1, "ambiguous_code_member")
    _require(_matches(_CODE, row["value"]), "unsafe_code")
    raw_rows = evidence.sources["table", parameter]
    raw_row = evidence.sources["row", parameter]
    _require(table_ref.source_sha256 == row_ref.source_sha256 and table_ref.source_url == row_ref.source_url
             and re.fullmatch(re.escape(table_ref.source_pointer) + r"/(?:0|[1-9][0-9]{0,8})", row_ref.source_pointer)
             and isinstance(raw_rows, list) and isinstance(raw_row, dict)
             and all(raw_row.get(field) == row[field]
                     for field in ("table", "member", "value", "valid_from", "valid_until")),
             "code_source_row_mismatch")
    _require(all(isinstance(item, dict) and _matches(_TOKEN, item.get("member")) for item in raw_rows)
             and sum(item["member"] == row["member"] for item in raw_rows) == 1, "ambiguous_code_member")
    return row["value"], _timestamp(row["valid_from"]), _timestamp(row["valid_until"])


def _latest_completed(evidence, parameter, rule):
    _keys(rule, "kind", "format", "timezone", "windows")
    operator = evidence.get("operator", parameter)
    _keys(operator, "operators", "meaning", "timezone")
    rule_ref, operator_ref = (evidence.refs[role, parameter] for role in ("rule", "operator"))
    _require(rule_ref.source_sha256 != operator_ref.source_sha256 and rule_ref.source_url != operator_ref.source_url,
             "operator_not_independent")
    _require(operator["operators"] == ["EQ"] and operator["meaning"] == "exact_completed_local_calendar_day"
             and operator["timezone"] == rule["timezone"], "operator_unproven")
    _require(rule["format"] in ("YYYYMMDD", "YYYY-MM-DD"), "unsupported_date_format")
    _require(_matches(_ZONE, rule["timezone"]), "invalid_timezone")
    try:
        zone = ZoneInfo(rule["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        raise _Blocked("rejected", "invalid_timezone") from None
    try:
        latest = evidence.now.astimezone(zone).date() - timedelta(days=1)
    except OverflowError:
        raise _Blocked("rejected", "invalid_completion_boundary") from None
    windows = rule["windows"]
    _require(isinstance(windows, list) and len(windows) <= 64, "invalid_date_windows")
    _require(bool(windows), "missing_date_windows", missing=True)
    earliest = date.min
    for window in windows:
        _require(isinstance(window, list) and len(window) == 2, "invalid_calendar_window")
        start, end = map(_date, window)
        _require(start <= end, "invalid_calendar_window")
        earliest, latest = max(earliest, start), min(latest, end)
    _require(earliest <= latest, "empty_date_intersection")
    value = latest.isoformat().replace("-", "") if rule["format"] == "YYYYMMDD" else latest.isoformat()
    try:
        start = datetime.combine(latest, time.min, zone).astimezone(UTC)
        end = datetime.combine(latest + timedelta(days=1), time.min, zone).astimezone(UTC)
    except OverflowError:
        raise _Blocked("rejected", "invalid_completion_boundary") from None
    _require(start < end <= evidence.now and start.astimezone(zone).date() == latest, "invalid_completion_boundary")
    return value, start, end


def _joint(evidence, values, dates, codes):
    record = evidence.get("joint")
    mode = record.get("mode")
    _require(mode in ("independent", "fixed"), "unproven_joint_mode")
    fields = ("parameters", "mode", "values") if mode == "fixed" else ("parameters", "mode")
    _keys(record, *fields)
    names = record["parameters"]
    _require(isinstance(names, list) and len(names) == len(values) and all(_parameter(name) for name in names)
             and set(names) == values.keys(), "joint_scope_mismatch")
    if mode == "fixed":
        _require(record["values"] == values, "joint_values_mismatch")
    # A currently valid code does not by itself establish coverage of a historical day.
    _require(all(first <= start < end <= last for start, end in dates for first, last in codes),
             "incompatible_code_date_validity")

def _canonical_operation(operation, scope, query=None):
    """Cross-check the full canonical digest preimage, not a labelled digest."""
    _keys(operation, "parameters", "access", "effect", "gate", "method", "endpoint", "canonical_parameters",
          "default_params", "conditional_parameters", "aliases", "smoke")
    _require(operation["access"] == "public_free_unrestricted" and operation["effect"] == "reviewed_bounded_read_only"
             and operation["gate"] == "unconditional_exact_query" and operation["method"] == "GET"
             and _matches(_URL, operation["endpoint"]) and len(operation["endpoint"]) <= 512,
             "operation_not_admitted")
    _require(operation["default_params"] in ({}, None) and operation["conditional_parameters"] == []
             and operation["aliases"] == {} and operation["smoke"] is None, "operation_override_not_admitted")
    parameters = operation["parameters"]
    _require(isinstance(parameters, dict) and len(parameters) <= 24, "invalid_parameter_contract")
    preimage = operation["canonical_parameters"]
    actual, constraints = _canonical_parameters(preimage, scope[4], query, operation["default_params"])
    _require(parameters.keys() == actual, "canonical_required_scope_mismatch")
    return parameters, constraints


def _canonical_parameters(preimage, expected_digest, query, defaults):
    """Check the frozen native preimage and independent all-field query projection."""
    _require(isinstance(preimage, dict) and preimage.keys() == {"operation_manifest_requirements", "registry_parameters"}
             and hashlib.sha256(canonical_json(preimage)).hexdigest() == expected_digest, "canonical_parameter_digest_mismatch")
    requirements, registry = preimage["operation_manifest_requirements"], preimage["registry_parameters"]
    _require(isinstance(registry, dict) and registry.keys() == {
                 "request", "request_names_en", "request_names", "response", "response_names_en", "response_names",
                 "default_params"}
             and registry["default_params"] == defaults and isinstance(requirements, dict)
             and requirements.keys() == {"all_request_parameters", "auth_parameter_names", "approval_parameter_names"},
             "canonical_parameter_shape_mismatch")
    auth = requirements["auth_parameter_names"]
    _require(isinstance(auth, list) and all(isinstance(name, str) and name.lower() in ("servicekey", "service_key") for name in auth)
             and len(auth) <= 1, "unsupported_auth_contract")
    wire, manifest = (registry["request"], requirements["all_request_parameters"])
    projected, constraints = [], {}
    needs_query = False
    for rows in (wire, manifest):
        _require(isinstance(rows, list) and len(rows) <= 128, "canonical_request_unproven")
        flags = {}
        for row in rows:
            _require(isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"]
                     and row["name"] not in flags and type(row.get("required")) is bool,
                     "canonical_request_unproven")
            name = row["name"]
            _require(("auth" not in row or row["auth"] is (name in auth))
                     and ("location" not in row or row["location"] == "query"), "canonical_scope_conflict")
            needs_query |= "location" not in row
            _require(row.keys() <= {"name", "label", "required", "location", "auth", "type", "enum_values", "enum_labels"},
                     "unsupported_canonical_constraint")
            for field in ("type", "enum_values"):
                if field in row:
                    constraint = constraints.setdefault(name, {})
                    _require(field not in constraint or canonical_json(constraint[field]) == canonical_json(row[field]),
                             "canonical_value_conflict")
                    constraint[field] = row[field]
            flags[name] = row["required"]
        _require(set(auth) <= flags.keys(), "canonical_auth_scope_mismatch")
        projected.append(flags)
    _require(projected[0] == projected[1], "canonical_required_scope_mismatch")
    # Keep condition operators part of the physical name: EQ and GTE are not aliases.
    names = projected[0]
    _require(len({name.lower().replace("_", "") for name in names}) == len(names), "parameter_alias_conflict")
    _require(requirements["approval_parameter_names"] == sorted(set(names) - set(auth)),
             "canonical_parameter_shape_mismatch")
    _require(not needs_query or query is not None, "missing_official_query_scope", missing=True)
    _require(query is None or query == names, "official_query_scope_mismatch")
    return {name for name, required in names.items() if required and name not in auth}, constraints


def _check_canonical_value(constraint, kind, value):
    expected = {"integer", "string"} if kind in {"page", "page_size"} else {"string"}
    _require("type" not in constraint or (isinstance(constraint["type"], str) and constraint["type"] in expected),
             "canonical_value_conflict")
    if "enum_values" in constraint:
        allowed = constraint["enum_values"]
        _require(isinstance(allowed, list) and len(allowed) == 1 and allowed[0] == value,
                 "canonical_value_conflict")


@cache
def _requiredness_extractor():
    # Reuse #998's source parser and ambiguity checks, never reimplement them here.
    path = Path(__file__).with_name("build-official-request-requiredness-proof.py")
    spec = spec_from_file_location("derived_values_requiredness_extractor", path)
    extractor = module_from_spec(spec)
    spec.loader.exec_module(extractor)
    return extractor


def _official_query(evidence, operation):
    if ("query", None) not in evidence.refs:
        return None
    record = evidence.get("query")
    _keys(record, "parameters", "operation_pointer", "operation_name", "capture")
    ref = evidence.refs["query", None]
    kinds = operation.get("parameters")
    _require(isinstance(kinds, dict), "invalid_parameter_contract")
    flags, blockers, declarations = _verified_query(evidence.scope[0].split(":")[1], evidence.scope[1], operation["endpoint"], record,
                                     evidence._bytes(ref.source_sha256), ref.source_sha256, ref.source_url,
                                     ref.source_pointer, kinds=kinds)
    if blockers:
        raise _Blocked("rejected", blockers[0])
    _require(record["capture"].get("retrieved_at") == record["captured_at"], "official_query_capture_mismatch")
    evidence.query_facts = ref, record
    evidence.query_declarations = declarations
    return flags


def _verified_query(dataset_id, official_id, endpoint, record, raw, source_sha, source_url, source_pointer,
                    *, kinds):
    """Replay a pinned #998-compatible raw portal capture against its normalized row."""
    extractor = _requiredness_extractor()
    capture = record["capture"]
    span = capture.get("swagger_byte_range") if isinstance(capture, dict) else None
    _require(isinstance(span, list) and len(span) == 2 and all(type(n) is int for n in span)
             and 0 <= span[0] < span[1] <= len(raw) and source_pointer == f"bytes:{span[0]}:{span[1]}"
             and capture.get("sha256") == source_sha == hashlib.sha256(raw).hexdigest()
             and capture.get("url") == source_url, "official_query_capture_mismatch")
    _timestamp(capture.get("retrieved_at"))
    try:
        document = extractor.detail(raw, dataset_id, capture)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise _Blocked("rejected", "official_operation_rights_or_scope_unverified") from None
    _require(isinstance(record["parameters"], dict) and isinstance(document, dict)
             and all(isinstance(name, str) and isinstance(fact, dict) for name, fact in record["parameters"].items()),
             "official_query_scope_mismatch")
    try:
        observed = extractor.facts_for_operation(document, endpoint, record["operation_name"],
                                                 official_id, record["operation_pointer"], record["parameters"])
        observed = extractor.corroborate_mirrors(document, record["operation_name"], official_id, observed)
        hints = extractor.conditional_hints(document, record["operation_pointer"], observed,
                                             official_id=official_id, summary=record["operation_name"])
        # The extraction checks named facts. Independently reject unlisted or ambiguous declarations.
        endpoint_declaration = _pointer(document, record["operation_pointer"].removeprefix("#"))
        path_declaration = _pointer(document, record["operation_pointer"].removeprefix("#").rsplit("/", 1)[0])
        raw_names = [row["name"] for source in (endpoint_declaration, path_declaration)
                     for row in source.get("parameters", [])]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise _Blocked("rejected", "official_query_scope_mismatch") from None
    _require(canonical_json(observed) == canonical_json(record["parameters"])
             and len(raw_names) == len(observed) and set(raw_names) == observed.keys(), "official_query_scope_mismatch")
    blockers = []
    if hints:
        blockers.append("conditional_query_requirement")
    operator_blocker = _operator_blocker(observed, document, kinds)
    if operator_blocker:
        blockers.append(operator_blocker)
    declarations = {name: _pointer(document, fact["pointer"].removeprefix("#").removesuffix("/required"))
                    for name, fact in observed.items()}
    return {name: fact["required"] for name, fact in observed.items()}, tuple(blockers), declarations


def _operator_blocker(facts, document, kinds):
    """Check raw semantics first; a misclassified review must not mask a source conflict."""
    blocker = None
    for name, fact in facts.items():
        if not fact["required"]:
            continue
        root = fact["pointer"].removeprefix("#").removesuffix("/required")
        texts = [_description(_pointer(document, root), "description")]
        for mirror in fact.get("corroborating_pointers", []):
            row = _pointer(document, mirror.removeprefix("#").rsplit("/", 1)[0])
            texts.append(_description(row, "paramtrDc"))
        statements = {text.strip() for text in texts}
        if (name == "cond[BASE_DATE::EQ]" and
                "데이터기준일자(YYYYMMDD) 미만의 값(해당 일자기준의 상태값을 확인할 수 있습니다.)" in statements):
            return "conflicting_date_operator"
        if name.startswith("cond[") and _NAME.fullmatch(name):
            expected, allowed = _PORTAL_EQ_TEXT.get(name, (None, ()))
        elif kinds.get(name) == "date":
            expected, allowed = "date", ("exact day", "기준일과 일치")
        elif kinds.get(name) == "code":
            expected, allowed = "code", ("exact code", "코드와 일치")
        else:
            continue
        if len(statements) != 1 or not statements.issubset(allowed):
            blocker = "unproven_official_eq_semantics"
        elif name in kinds and kinds[name] != expected and not blocker:
            # A scope-only replay may have no reviewed kind. Full evaluation
            # independently requires coverage of every mandatory parameter.
            blocker = "official_eq_kind_mismatch"
    return blocker


def _description(record, field):
    value = record.get(field, "")
    _require(isinstance(value, str), "malformed_official_parameter_description")
    return value


def _check_official_value(declaration, kind, value):
    """Conjoin raw Swagger constraints with the independently reviewed value rule."""
    _description(declaration, "description")
    _require(declaration.keys() <= _RAW_PARAMETER_KEYS, "unsupported_official_value_constraint")
    is_paging = kind in ("page", "page_size")
    source_type = declaration.get("type")
    source_format = declaration.get("format")
    if source_type == "string":
        wire_value = value
        if source_format == "date":
            _require(kind == "date" and _matches(_DAY, value), "official_value_constraint_conflict")
        else:
            _require("format" not in declaration, "unsupported_official_value_constraint")
        for field, comparator in (("minLength", int.__ge__), ("maxLength", int.__le__)):
            if field not in declaration:
                continue
            limit = declaration[field]
            _require(type(limit) is int and limit >= 0, "malformed_official_value_constraint")
            _require(comparator(len(value), limit), "official_value_constraint_conflict")
        _require(not declaration.keys() & {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"},
                 "unsupported_official_value_constraint")
    elif source_type == "integer" and is_paging:
        _require("format" not in declaration or source_format in ("int32", "int64"),
                 "unsupported_official_value_constraint")
        _require(not declaration.keys() & {"minLength", "maxLength"}, "malformed_official_value_constraint")
        wire_value = int(value)
        minimum, maximum = declaration.get("minimum"), declaration.get("maximum")
        for field, bound in (("minimum", minimum), ("maximum", maximum)):
            _require(field not in declaration or type(bound) is int, "malformed_official_value_constraint")
        for field, bound in (("exclusiveMinimum", minimum), ("exclusiveMaximum", maximum)):
            _require(field not in declaration or (type(declaration[field]) is bool and bound is not None),
                     "malformed_official_value_constraint")
        # Paging derives the documented minimum, not any convenient in-range value.
        _require(minimum is None or wire_value == minimum + declaration.get("exclusiveMinimum", False),
                 "official_value_constraint_conflict")
        _require(maximum is None or wire_value <= maximum - declaration.get("exclusiveMaximum", False),
                 "official_value_constraint_conflict")
        if "multipleOf" in declaration:
            divisor = declaration["multipleOf"]
            _require(type(divisor) is int and divisor > 0, "malformed_official_value_constraint")
            _require(wire_value % divisor == 0, "official_value_constraint_conflict")
    else:
        raise _Blocked("rejected", "unsupported_official_value_constraint")
    if "enum" in declaration:
        allowed = declaration["enum"]
        _require(isinstance(allowed, list) and bool(allowed)
                 and all(type(member) is type(wire_value) for member in allowed)
                 and len(set(allowed)) == len(allowed), "malformed_official_value_constraint")
        _require(wire_value in allowed and (kind not in ("page", "page_size", "format") or len(allowed) == 1),
                 "official_value_constraint_conflict")


def evaluate(*, scope, evaluation_time, authorities, refs, blobs):
    """Evaluate one trusted scope; return a complete non-activating envelope or a redacted blocker.

    Only ``blobs`` may originate from untrusted input. ``scope``, ``authorities``
    and ``refs`` must come from an independent review channel (see contract).
    ``evaluation_time`` is the explicit UTC instant for this replay.
    """
    try:
        _require(isinstance(scope, tuple) and len(scope) == 5 and _matches(_OP, scope[0])
                 and _matches(_TOKEN, scope[1]) and _matches(_TOKEN, scope[2]) and _matches(_SHA, scope[3]) and _matches(_SHA, scope[4]),
                 "invalid_operation_scope")
        _require(isinstance(authorities, frozenset) and hasattr(blobs, "get"), "invalid_trust_inputs")
        evidence = _Evidence(scope, _timestamp(evaluation_time), authorities, refs, blobs)
        operation = evidence.get("operation")
        query = _official_query(evidence, operation)
        parameters, constraints = _canonical_operation(operation, scope, query)
        _require(bool(parameters), "no_required_non_auth_parameters")
        for parameter, kind in parameters.items():
            _require(_parameter(parameter) and (not parameter.startswith("cond[") or kind in ("date", "code")),
                     "unsafe_parameter")
            _require(isinstance(kind, str) and kind in _KINDS, "unsupported_parameter_kind")
            if parameter in _PORTAL_EQ_TEXT:
                _require(kind == _PORTAL_EQ_TEXT[parameter][0], "official_eq_kind_mismatch")
        _require(len({_parameter_base(name) for name in parameters}) == len(parameters), "parameter_alias_conflict")
        values, dates, codes = {}, [], []
        for parameter, kind in sorted(parameters.items(), key=lambda item: (item[1] != "date", item[0])):
            rule = evidence.get("rule", parameter)
            _require(rule.get("kind") == kind, "rule_kind_mismatch")
            if kind in {"page", "page_size"}:
                values[parameter] = _paging(kind, rule)
            elif kind == "format":
                values[parameter] = _format(rule)
            elif kind == "code":
                values[parameter], first, last = _code(evidence, parameter, rule)
                codes.append((first, last))
            else:
                values[parameter], first, last = _latest_completed(evidence, parameter, rule)
                dates.append((first, last))
            _check_canonical_value(constraints.get(parameter, {}), kind, values[parameter])
            if parameter in evidence.query_declarations:
                _check_official_value(evidence.query_declarations[parameter], kind, values[parameter])
        _joint(evidence, values, dates, codes)
        return {"contract": CONTRACT, "status": "derived_complete", "binding_kind": "derived",
                "scope": list(scope), "evaluated_at": evaluation_time, "default_params": dict(sorted(values.items())),
                "evidence_refs": evidence.output_refs()}
    except _Blocked as blocked:
        return {"status": blocked.status, "reason": blocked.reason}
    except (UnicodeError, RecursionError):
        return {"status": "rejected", "reason": "invalid_evidence_json"}


def canonical_json(document):
    """Stable compact UTF-8 for the derivation proof and normalized params."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def proof_bytes(proof):
    """Versioned proof file bytes; the final LF is part of its digest."""
    return canonical_json(proof) + b"\n"


def evaluate_for_rotation(*, scope, evaluation_time, authorities, refs, blobs):
    """Return (offline proof/outcome, CLI-shaped operation or None); never issue a plan."""
    proof = evaluate(scope=scope, evaluation_time=evaluation_time, authorities=authorities, refs=refs, blobs=blobs)
    if proof["status"] != "derived_complete":
        return proof, None
    refs = {ref[key] for ref in proof["evidence_refs"] for key in ("sha256", "source_sha256")}
    refs.add(hashlib.sha256(proof_bytes(proof)).hexdigest())
    return proof, {"op_id": scope[3], "binding_kind": "derived", "default_params": dict(proof["default_params"]),
                   "evidence_refs": sorted(refs)}
