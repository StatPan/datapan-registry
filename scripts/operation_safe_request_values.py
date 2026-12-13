#!/usr/bin/env python3
"""Offline, fail-closed extraction of published first-page controls."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from operation_document_evidence import (
    EvidenceError,
    _inline_swagger,
    _json_load_no_duplicates,
    _json_pointer_child,
    _json_pointer_tokens,
    parse_openapi_evidence,
)
from runtime_evidence_projection import operation_contract, upstream_operation_key

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts/operation-safe-request-values"
RUN = "49090621613"
HISTORICAL_REVISION = "a22ff041959deeee4a72353d0118e3394a7552f7"
MAX_PAGE_BYTES = 2_500_000
PAGE_NAMES = {"pageno", "page_no", "page", "pageindex", "page_index"}
SIZE_NAMES = {"numofrows", "num_of_rows", "rows", "perpage", "per_page", "pagesize", "page_size", "limit"}
RIGHTS = {
    "@type": "CreativeWork",
    "name": "이용허락범위 제한 없음",
    "url": "https://www.data.go.kr/ugs/selectPortalPolicyView.do",
}
# Accept only the whole description in these two formats, not a keyword hit in prose.
PAGE_TEXT = re.compile(r"페이지\s*번호\s*\(기본값:\s*([1-9][0-9]?)\)")
SIZE_TEXT = re.compile(r"한 페이지 결과\s*수\s*\(기본값:\s*([1-9][0-9]?),\s*최대값:\s*([1-9][0-9]{0,5})\)")
PAGE_ROLE = re.compile(r"페이지\s*번호(?:\s*\(|$)")
SIZE_ROLE = re.compile(r"한 페이지 결과\s*수(?:\s*\(|$)")


class Rejected(ValueError):
    """The supplied source does not establish the requested operation facts."""


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def dataset_jsonld(raw, dataset_id):
    text = raw.decode("utf-8")
    blocks = list(re.finditer(r'<script\s+type="application/ld\+json"\s*>(.*?)</script\s*>', text, re.S))
    require(len(blocks) == 1, "rights_selector_not_unique")
    match = blocks[0]
    obj = _json_load_no_duplicates(match[1])
    require(isinstance(obj, dict) and obj.get("@type") == "Dataset"
            and obj.get("@context") == "https://schema.org" and obj.get("identifier") == dataset_id
            and obj.get("url") == f"https://www.data.go.kr/data/{dataset_id}/openapi.do",
            "rights_dataset_mismatch")
    return obj, [len(text[:match.start(1)].encode()), len(text[:match.end(1)].encode())]


def jsonld(raw, dataset_id):
    obj, byte_range = dataset_jsonld(raw, dataset_id)
    require(obj.get("license") == RIGHTS and obj.get("isAccessibleForFree") is True,
            "rights_not_admitted")
    return byte_range


def small_int(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]?", value):
        return int(value)
    return None


def published_value(param, label, *, page):
    """Return value and source field; conflicting or malformed evidence stays absent."""
    if set(param) - {"in", "name", "required", "description", "type", "format", "default",
                     "example", "x-example", "enum", "minimum", "maximum", "minLength",
                     "maxLength", "exclusiveMinimum", "exclusiveMaximum"}:
        return None
    kind = param.get("type")
    if kind not in {"string", "integer"} or param.get("format") not in {None, "int32", "int64"}:
        return None
    if kind == "string" and param.get("format") is not None:
        return None
    description = param.get("description")
    role = PAGE_ROLE if page else SIZE_ROLE
    if not any(isinstance(text, str) and role.match(text.strip()) for text in (description, label)):
        return None
    pattern = PAGE_TEXT if page else SIZE_TEXT
    matches = [pattern.fullmatch(text.strip()) if isinstance(text, str) else None for text in (description, label)]
    picks = [(key, small_int(param[key])) for key in ("default", "example", "x-example") if key in param]
    for match, field in zip(matches, ("description", "catalogue_label"), strict=True):
        if match:
            picks.append((field, int(match[1])))
    if not picks or len({value for _, value in picks}) != 1:
        return None
    field, value = picks[0]
    if value is None or not 1 <= value <= (1 if page else 10):
        return None
    if not page and any(match and value > int(match[2]) for match in matches):
        return None
    wire = str(value) if kind == "string" else value
    for explicit in ("default", "example", "x-example"):
        if explicit in param and (type(param[explicit]) is not type(wire) or param[explicit] != wire):
            return None
    try:
        if "enum" in param and (not isinstance(param["enum"], list)
                                or not any(type(v) is type(wire) and v == wire for v in param["enum"])):
            return None
        for bound, exclusive in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum")):
            if exclusive in param and (type(param[exclusive]) is not bool or bound not in param):
                return None
            if bound in param:
                limit = param[bound]
                if kind != "integer" or type(limit) is not int or value == limit and param.get(exclusive):
                    return None
                if (bound == "minimum" and value < limit) or (bound == "maximum" and value > limit):
                    return None
        for bound, compare in (("minLength", int.__lt__), ("maxLength", int.__gt__)):
            if bound in param and (kind != "string" or type(param[bound]) is not int or param[bound] < 0
                                   or compare(len(str(wire)), param[bound])):
                return None
    except TypeError:
        return None
    return field, str(value)


def explicit_query_parameters(item, declared, operation_pointer):
    """Resolve exact case-sensitive path/operation query declarations, without refs."""
    params = {}
    for owner, pointer in ((item, operation_pointer.rsplit("/", 1)[0]), (declared, operation_pointer)):
        declarations = owner.get("parameters", [])
        require(isinstance(declarations, list), "parameters_invalid")
        this_level = set()
        for index, param in enumerate(declarations):
            require(isinstance(param, dict) and "$ref" not in param and param.get("in") == "query"
                    and type(param.get("required")) is bool, "parameter_not_explicit_query")
            name = param.get("name")
            require(isinstance(name, str) and bool(name) and name.casefold() not in this_level,
                    "parameter_ambiguous")
            this_level.add(name.casefold())
            require(name.casefold() not in params or params[name.casefold()][0]["name"] == name,
                    "parameter_case_conflict")
            params[name.casefold()] = (param, f"{pointer}/parameters/{index}")
    return params


def derive(dataset, op, op_index, manifest, raw, review, *, registry_sha, manifest_sha, registry_pointer):
    """Extract values only under exact, independently reviewed source bindings."""
    require(0 < len(raw) <= MAX_PAGE_BYTES and sha256(raw) == review["sha256"], "source_digest_mismatch")
    p = manifest["provenance"]
    dataset_id = dataset["id"]
    key = upstream_operation_key(op)
    endpoint = op.get("endpoint")
    identity = f"data_go_kr:{dataset_id}:{key}"
    require(identity == review["identity_key"] and manifest["operation_id"] == review["operation_id"]
            and endpoint == review["endpoint"], "review_binding_mismatch")
    require(p["dataset_id"] == dataset_id and p["upstream_operation_key"] == key
            and p["operation_name"] == op["name"] and p["provider"] == p["source_system"] == "data.go.kr"
            and manifest["protocol"] == "REST", "registry_identity_mismatch")
    transport = manifest["transport"]
    require(transport["endpoint"] == endpoint and transport["method"] == "GET" and transport["action"] is None
            and re.fullmatch(r"https://apis\.data\.go\.kr(?:/[A-Za-z0-9_.-]+)+", endpoint)
            and not any(part in {".", ".."} for part in endpoint.split("/")), "transport_not_admitted")
    require(op.get("method", "GET") == "GET" and op.get("http_method", "GET") == "GET"
            and not op.get("default_params") and not dataset.get("smoke"), "registry_override_not_admitted")
    registry_source = op["source"]
    catalogue = registry_source["raw"]
    require(registry_source["system"] == "data.go.kr"
            and catalogue["list_id"] == dataset_id and catalogue["operation_url"] == endpoint
            and catalogue["operation_nm"] == op["name"] and catalogue["api_type"] == "REST"
            and all(catalogue.get(k) == value for k, value in {
                "is_charged": "무료", "is_confirmed_for_dev_nm": "자동승인", "is_confirmed_for_prod_nm": "자동승인",
                "is_deleted": "N", "is_list_deleted": "N", "share_scope_nm": "행정/공공/민간",
            }.items()) and not any(record.get(field) for record in (dataset, op, catalogue, dataset["source"]["raw"])
                        for field in ("license", "license_type", "lic", "rights", "third_party_rights")),
            "catalogue_access_not_admitted")
    contract = operation_contract(dataset, op, op_index, manifest)
    require(contract["contract_complete"], "registry_contract_incomplete")

    rights_range = jsonld(raw, dataset_id)
    parsed = parse_openapi_evidence(manifest, page_raw=raw, page_retrieved_at=review["retrieved_at"])
    require(parsed["transport"]["http_method"]["value"] == "GET", "official_method_mismatch")
    document, swagger_range = _inline_swagger(raw)
    operation_pointer = parsed["transport"]["http_method"]["source_refs"][0]["locator"]["json_pointer"]
    _, path, method = _json_pointer_tokens(operation_pointer)
    item = document["paths"][path]
    require(method == "get" and set(item) <= {"get", "parameters"}, "operation_method_ambiguous")
    declared = item["get"]
    require(declared["operationId"] == review["official_operation_id"]
            and review["effect"] == "reviewed_read_only_retrieval", "effect_not_admitted")

    params = explicit_query_parameters(item, declared, operation_pointer)
    require(sum(name in PAGE_NAMES for name in params) <= 1
            and sum(name in SIZE_NAMES for name in params) <= 1, "pagination_roles_ambiguous")
    registry_params = op["request_params"]
    registry_by_name = {param["name"]: (i, param) for i, param in enumerate(registry_params)}
    require(len(registry_by_name) == len(registry_params)
            and set(registry_by_name) == {param["name"] for param, _ in params.values()}
            and registry_params == manifest["requirements"]["all_request_parameters"], "parameter_contract_conflict")
    auth = manifest["requirements"]["auth_parameter_names"]
    require(auth == ["serviceKey"] and params.get("servicekey", ({},))[0].get("required") is True,
            "authentication_contract_not_admitted")

    values = {}
    openapi_required = []
    for folded, (param, pointer) in sorted(params.items()):
        name = param["name"]
        if not param["required"] or name in auth:
            continue
        openapi_required.append(name)
        allowed = folded in PAGE_NAMES or folded in SIZE_NAMES
        index, registry_param = registry_by_name[name]
        choice = published_value(param, registry_param.get("label"), page=folded in PAGE_NAMES) if allowed else None
        if choice is None:
            continue
        field, value = choice
        source = ({"kind": "catalogue", "json_pointer": f"{registry_pointer}/request_params/{index}/label"}
                  if field == "catalogue_label" else
                  {"kind": "inline_swagger", "json_pointer": _json_pointer_child(pointer, field)})
        values[name] = {"value": value, "declaration_pointer": pointer, "source_selector": source}
    unresolved = sorted(set(openapi_required) - values.keys())
    return {
        "identity_key": identity, "dataset_id": dataset_id, "operation_id": manifest["operation_id"],
        "operation_name": op["name"], "official_operation_id": declared["operationId"], "endpoint": endpoint, "method": "GET",
        "parameter_contract_sha256": contract["parameter_contract_sha256"],
        "registry": {"sha256": registry_sha, "operation_pointer": registry_pointer, "manifest_sha256": manifest_sha},
        "official_detail": {
            "url": f"https://www.data.go.kr/data/{dataset_id}/openapi.do", "sha256": review["sha256"],
            "retrieved_at": review["retrieved_at"], "operation_pointer": operation_pointer,
            "inline_swagger_byte_range": list(swagger_range), "rights_jsonld_byte_range": rights_range,
            "rights_selector": "#/license", "effect": review["effect"],
            "effect_selectors": ["#/info/title", operation_pointer + "/description"],
        },
        "safe_required_values": values,
        "unresolved_official_required_params": unresolved,
        "status": "no_bounded_values" if not values else "partial" if unresolved else "official_required_covered",
        "runtime_executable": False,
    }


def historical_assessment(report, operation_results):
    """Join reviewed evidence to the immutable import by exact operation identity."""
    require(report.get("run_id") == RUN, "historical_run_mismatch")
    historical = [row for row in report["results"] if row.get("status") == "skipped"
                  and row.get("reason") == "missing_required_params"]
    by_key = {row["identity_key"]: row for row in historical}
    require(len(by_key) == len(historical), "duplicate_historical_identity")
    require(len({row["identity_key"] for row in operation_results}) == len(operation_results),
            "duplicate_assessment_identity")
    records = []
    for evidence in sorted(operation_results, key=lambda row: row["identity_key"]):
        key = evidence["identity_key"]
        historical_row = by_key.get(key)
        require(historical_row is not None and historical_row["dataset_id"] == evidence["dataset_id"]
                and historical_row["operation"] == evidence["operation_name"], "historical_identity_mismatch")
        # These controls were already populated by the pinned consumer. Even an
        # official-required-complete set of such controls cannot close a CLI skip.
        require(all(name.casefold() in PAGE_NAMES | SIZE_NAMES for name in evidence["safe_required_values"]),
                "assessment_policy_mismatch")
        records.append({**evidence, "historical_contract_binding_sha256": historical_row["contract_binding_sha256"],
                        "historical_result_sha256": historical_row["result_sha256"],
                        "historical_disposition": ("no_skip_transition_pagination_already_supplied"
                                                   if evidence["safe_required_values"] else "no_bounded_values")})
    return {
        "historical_missing_required_ops": len(historical),
        "historical_missing_required_dataset_ids": len({row["dataset_id"] for row in historical}),
        "reviewed_status_counts": dict(sorted(Counter(row["status"] for row in records).items())),
        "reviewed_ops": len(records),
        "reviewed_dataset_ids": len({row["dataset_id"] for row in records}),
        "unassessed_ops": len(historical) - len(records),
        "confirmed_skip_transitions": 0,
        "supplemental_v3_missing_params": "not_supplied_not_inferred",
        "operations": records,
    }


def read_json_input(path, expected_sha=None):
    raw = path.read_bytes()
    actual_sha = sha256(raw)
    require(expected_sha is None or actual_sha == expected_sha, "input_digest_mismatch")
    return json.loads(raw), actual_sha


def historical_blob(path, *, absent_ok=False):
    """Read the named blob at the immutable historical commit, not checkout bytes."""
    process = subprocess.run(["git", "show", f"{HISTORICAL_REVISION}:{path}"], cwd=ROOT,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if process.returncode and absent_ok:
        return None
    require(process.returncode == 0, "historical_git_blob_unavailable")
    return process.stdout


def read_historical_json(path, expected_sha):
    raw = historical_blob(path)
    if raw.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
        pointer = re.fullmatch(rb"version https://git-lfs\.github\.com/spec/v1\noid sha256:([a-f0-9]{64})\nsize ([0-9]+)\n", raw)
        require(pointer is not None and pointer[1].decode() == expected_sha, "historical_lfs_pointer_mismatch")
        oid = pointer[1].decode()
        info = subprocess.run(["git", "lfs", "env"], cwd=ROOT, capture_output=True, text=True, check=False)
        media = [line.partition("=")[2] for line in info.stdout.splitlines() if line.startswith("LocalMediaDir=")]
        require(info.returncode == 0 and len(media) == 1 and Path(media[0]).is_absolute(), "historical_lfs_cache_missing")
        obj = Path(media[0]) / oid[:2] / oid[2:4] / oid
        require(obj.is_file() and obj.stat().st_size == int(pointer[2]), "historical_lfs_object_missing_or_wrong_size")
        raw = obj.read_bytes()
        require(len(raw) == int(pointer[2]), "historical_lfs_wrong_size")
    actual_sha = sha256(raw)
    require(actual_sha == expected_sha, "historical_input_digest_mismatch")
    return json.loads(raw), actual_sha


def build(captures):
    source_review, review_sha = read_json_input(CONTRACT / "reviewed-sources.json")
    reviews = {row["identity_key"]: row for row in source_review["sources"]}
    require(set(captures) <= reviews.keys() and len(reviews) == len(source_review["sources"]),
            "capture_not_reviewed")
    manifest, manifest_sha = read_historical_json("reports/data-go-kr/operation-manifest.json", source_review["manifest_sha256"])
    registry, registry_sha = read_historical_json("data/data-go-kr.registry.json", source_review["registry_sha256"])
    require(manifest["source_snapshot"]["sha256"] == registry_sha, "manifest_snapshot_mismatch")
    historical, report_sha = read_historical_json(f"reports/runtime-freshness-imports/{RUN}.json",
                                                 source_review["historical_import_sha256"])
    results = []
    for identity, capture in sorted(captures.items()):
        _, dataset_id, key = identity.split(":")
        datasets = [(i, row) for i, row in enumerate(registry) if row["id"] == dataset_id]
        manifests = [row for row in manifest["operations"] if row["provenance"]["dataset_id"] == dataset_id
                     and row["provenance"]["upstream_operation_key"] == key]
        require(len(datasets) == len(manifests) == 1, "source_identity_not_unique")
        dataset_index, dataset = datasets[0]
        operations = [(i, op) for i, op in enumerate(dataset["operations"]) if upstream_operation_key(op) == key]
        require(len(operations) == 1, "registry_operation_not_unique")
        op_index, op = operations[0]
        with capture.open("rb") as stream:
            raw = stream.read(MAX_PAGE_BYTES + 1)
        result = derive(dataset, op, op_index, manifests[0], raw, reviews[identity], registry_sha=registry_sha,
                        manifest_sha=manifest_sha, registry_pointer=f"#/{dataset_index}/operations/{op_index}")
        results.append(result)
    return {
        "schema_version": "datapan.operation-safe-request-values.v1",
        "source_review_sha256": review_sha,
        "historical_run_id": RUN,
        "historical_revision": HISTORICAL_REVISION,
        "historical_import_sha256": report_sha,
        **historical_assessment(historical, results),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", action="append", nargs=2, metavar=("IDENTITY", "LOCAL_HTML"), required=True)
    args = parser.parse_args()
    captures = {key: Path(path) for key, path in args.capture}
    if len(captures) != len(args.capture):
        parser.error("duplicate capture identity")
    try:
        result = build(captures)
    except (Rejected, EvidenceError, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        parser.exit(1, f"evidence rejected ({exc if isinstance(exc, (Rejected, EvidenceError)) else type(exc).__name__})\n")
    print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
