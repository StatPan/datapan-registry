#!/usr/bin/env python3
"""Reconcile projected missing names against exactly bound official required flags."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from operation_document_evidence import EvidenceError, _inline_swagger, _json_pointer_child, _parse_html
from operation_safe_request_inventory import CLI_REVISION, inventory
from runtime_evidence_projection import operation_contract, upstream_operation_key
from operation_safe_request_values import (
    CONTRACT, HISTORICAL_REVISION, MAX_PAGE_BYTES, Rejected, RIGHTS, RUN, dataset_jsonld, explicit_query_parameters,
    historical_blob, read_historical_json, read_json_input, require, sha256,
)

BUCKETS = ("all_optional", "some_optional", "all_required", "unknown_requiredness")


def bucket(projected_names, flags):
    projected_flags = [flags.get(name) for name in projected_names]
    if not projected_flags or any(type(flag) is not bool for flag in projected_flags):
        return "unknown_requiredness"
    if all(projected_flags):
        return "all_required"
    if not any(projected_flags):
        return "all_optional"
    return "some_optional"


def source_rights(raw, dataset_id):
    try:
        obj, byte_range = dataset_jsonld(raw, dataset_id)
    except (Rejected, EvidenceError):
        return "unverified", None
    license_data = obj.get("license")
    rights = "unverified"
    if isinstance(license_data, dict):
        name, url = license_data.get("name"), license_data.get("url")
        if license_data == RIGHTS and obj.get("isAccessibleForFree") is True:
            rights = "unrestricted_free"
        elif ((isinstance(name, str) and re.search(r"제\s*3\s*자|상업적 이용금지|비영리|변경금지", name))
              or (isinstance(url, str) and re.fullmatch(r"https://www\.kogl\.or\.kr/info/licenseType[234]\.do", url))):
            rights = "explicitly_restricted"
    if obj.get("isAccessibleForFree") is False:
        rights = "explicitly_restricted"
    return rights, {"byte_range": byte_range, "license_pointer": "#/license", "free_access_pointer": "#/isAccessibleForFree"}


def official_document(raw, dataset_id):
    require(_parse_html(raw).hidden.get("publicDataPk") == [dataset_id], "catalogue_dataset_identity_mismatch")
    spec, byte_range = _inline_swagger(raw)
    require(isinstance(spec.get("paths"), dict) and "https" in spec.get("schemes", []), "official_https_paths_missing")
    host = spec.get("host")
    base = spec.get("basePath", "")
    require(isinstance(host, str) and re.fullmatch(r"apis\.data\.go\.kr(?:/[A-Za-z0-9_.-]+)*/?", host)
            and isinstance(base, str) and re.fullmatch(r"(?:/[A-Za-z0-9_.-]+)*/?", base), "official_host_or_base_mismatch")
    return spec, byte_range, f"https://{host.rstrip('/')}{base.rstrip('/')}"


def flags_for_operation(document, endpoint_prefix, row, registry_operation):
    transport = row["transport"]
    endpoint = transport["endpoint"]
    require(row["protocol"] == "REST" and transport.get("method") == "GET" and transport.get("action") is None
            and endpoint == registry_operation.get("endpoint") and endpoint.startswith(endpoint_prefix + "/")
            and urlsplit(endpoint).hostname == "apis.data.go.kr", "exact_gateway_get_not_bound")
    path = endpoint[len(endpoint_prefix):]
    require(re.fullmatch(r"(?:/[A-Za-z0-9_.-]+)+", path) and not any(k in {".", ".."} for k in path.split("/")),
            "unsafe_endpoint_path")
    path_item = document["paths"].get(path)
    require(isinstance(path_item, dict) and set(path_item) <= {"get", "parameters"}, "official_get_missing_or_ambiguous")
    declaration = path_item.get("get")
    require(isinstance(declaration, dict) and declaration.get("summary") == registry_operation["name"]
            and declaration.get("summary") == row["provenance"]["operation_name"]
            and isinstance(declaration.get("operationId"), str) and bool(declaration["operationId"]),
            "official_operation_identity_mismatch")
    pointer = f'{_json_pointer_child("#/paths", path)}/get'
    params = explicit_query_parameters(path_item, declaration, pointer)
    require({p["name"] for p, _ in params.values()} == {p["name"] for p in registry_operation["request_params"]},
            "official_catalogue_parameter_names_differ")
    return declaration["operationId"], pointer, {p["name"]: (p["required"], f"{selector}/required") for p, selector in params.values()}


def load_persisted_evidence(evidence_dir, row, operation):
    p = row["provenance"]
    path = f'{evidence_dir}/{p["dataset_id"]}-{p["upstream_operation_key"]}.json'
    raw = historical_blob(path, absent_ok=True)
    if raw is None:
        return None
    ev = json.loads(raw)
    identity = ev["identity"]
    transport = ev["transport"]
    sources = ev["source_bindings"]
    require(identity["dataset_id"] == p["dataset_id"] and identity["operation_id"] == row["operation_id"]
            and identity["upstream_operation_key"] == p["upstream_operation_key"]
            and identity["operation_name"] == operation["name"] and identity["provider"] == "data.go.kr"
            and identity["source_system"] == "data.go.kr" and identity["protocol"] == "REST"
            and len(sources) == 1 and sources[0]["capture_role"] == "catalogue_identity_and_inline_openapi_operation",
            "persisted_evidence_binding_mismatch")
    require(row["transport"]["endpoint"] == operation["endpoint"]
            == f'https://{transport["host"]["value"]}{transport["path"]["value"]}'
            and row["transport"]["method"] == transport["http_method"]["value"] == "GET"
            and transport["scheme"]["value"] == "https", "persisted_transport_mismatch")
    params = ev["parameters"]
    require(len(params) == len({p["name"] for p in params})
            and {p["name"] for p in params} == {p["name"] for p in operation["request_params"]}, "persisted_parameter_mismatch")
    flags = {}
    for param in params:
        req = param["requiredness"]
        refs = req["source_refs"]
        if (param["location"]["value"] != "query" or req["status"] != "documented"
                or req["value"] not in {"optional", "required"} or len(refs) != 1):
            continue
        selector = refs[0]["locator"]
        if (selector.get("kind") != "html_inline_json" or selector.get("source_id") != "catalogue_detail_page"
                or not selector.get("json_pointer", "").endswith("/required")):
            continue
        flags[param["name"]] = (req["value"] == "required", selector["json_pointer"])
    origin = sources[0]["origin"]
    require(origin["scheme"] == "https" and origin["host"] == "www.data.go.kr" and origin["method"] == "GET"
            and origin["path"] == f'/data/{p["dataset_id"]}/openapi.do', "persisted_source_origin_mismatch")
    binding = {"path": path, "report_sha256": sha256(raw),
               "sha256": sources[0]["sha256"], "retrieved_at": sources[0]["retrieved_at"]}
    return flags, binding


def read_receipts(path, root, earlier):
    receipts = {}
    statuses = {}
    for line in path.read_text().splitlines():
        key, status, *fields = line.split("\t")
        require(bool(re.fullmatch(r"[0-9]{1,12}", key)) and key not in statuses, "capture_receipt_invalid")
        statuses[key] = status
        if status == "200" and len(fields) == 2:
            receipts[key] = (root / key / "page.html", fields[0], fields[1])
    for key, data in earlier.items():
        require(key not in statuses, "duplicate_capture_dataset")
        statuses[key] = "200"
        receipts[key] = (root.parent / f"official-{key}" / "page.html", data["retrieved_at"], data["sha256"])
    return receipts, dict(Counter(statuses.values()))


def audit(registry, manifest, projected, receipts):
    rows = {}
    for row in manifest["operations"]:
        p = row["provenance"]
        key = f'data_go_kr:{p["dataset_id"]}:{p["upstream_operation_key"]}'
        if key in projected:
            require(key not in rows, "duplicate_manifest_operation")
            rows[key] = row
    results = []
    captures = {}
    for dataset in registry:
        dataset_id = dataset["id"]
        relevant = [(i, op) for i, op in enumerate(dataset["operations"]) if item_key(dataset_id, op) in projected]
        if not relevant:
            continue
        rights, document, prefix = "unverified", None, None
        if dataset_id in receipts:
            path, retrieved_at, source_sha = receipts[dataset_id]
            with path.open("rb") as stream:
                raw = stream.read(MAX_PAGE_BYTES + 1)
            require(0 < len(raw) <= MAX_PAGE_BYTES and sha256(raw) == source_sha, "requiredness_capture_digest_mismatch")
            captures[dataset_id] = {"sha256": source_sha, "retrieved_at": retrieved_at,
                                    "url": f"https://www.data.go.kr/data/{dataset_id}/openapi.do"}
            try:
                rights, rights_selector = source_rights(raw, dataset_id)
                if rights_selector:
                    captures[dataset_id]["rights_selector"] = rights_selector
                document, byte_range, prefix = official_document(raw, dataset_id)
                captures[dataset_id]["swagger_byte_range"] = list(byte_range)
            except (Rejected, EvidenceError, TypeError, UnicodeError):
                pass
        for op_index, op in relevant:
            key = item_key(dataset_id, op)
            row = rows.get(key)
            names = [param["name"] for param in projected[key]]
            mark, binding, selector, official_id, problem = {}, None, None, None, "no_official_capture" if dataset_id not in receipts else "no_inline_spec"
            if row and document is not None:
                try:
                    official_id, selector, mark = flags_for_operation(document, prefix, row, op)
                    binding = {"capture_dataset_id": dataset_id, "sha256": captures[dataset_id]["sha256"],
                               "retrieved_at": captures[dataset_id]["retrieved_at"]}
                    problem = None
                except Rejected as exc:
                    problem = str(exc)
                except (TypeError, KeyError, AttributeError, ValueError):
                    problem = "official_operation_declaration_invalid"
            # A document without proven current operation binding must not turn stale
            # persisted flags into a current claim. Older facts are fallback only where
            # no new capture was obtained, and have no rights verification attached.
            if row and dataset_id not in receipts:
                try:
                    saved = load_persisted_evidence("reports/operation-document-evidence/v2", row, op)
                    if saved:
                        mark, binding = saved
                        problem = None
                except (Rejected, EvidenceError, KeyError, TypeError, ValueError):
                    problem = "persisted_evidence_not_bound"
            # Catalogue restrictions may narrow the source, never widen it.
            operation_rights = rights
            for owner in (dataset, dataset["source"].get("raw", {}), op, op["source"].get("raw", {})):
                if owner.get("third_party_rights") is True or owner.get("lic") == "05":
                    operation_rights = "explicitly_restricted"
                elif operation_rights == "unrestricted_free" and any(owner.get(f) for f in ("license", "license_type", "lic", "rights")):
                    operation_rights = "unverified"
            result = {"identity_key": key, "rights": operation_rights,
                      "bucket": bucket(names, {name: fact[0] for name, fact in mark.items()}),
                      "projected_params": {name: ({"required": mark[name][0], "pointer": mark[name][1]} if name in mark else None)
                                           for name in names}}
            if row:
                result.update(operation_id=row["operation_id"], endpoint=row["transport"]["endpoint"],
                              parameter_contract_sha256=operation_contract(dataset, op, op_index, row)["parameter_contract_sha256"])
            if binding:
                result.update(binding=binding, operation_pointer=selector, official_operation_id=official_id)
            if problem:
                result["reason"] = problem
            results.append(result)
    require(len(results) == len(projected), "requiredness_denominator_mismatch")
    layered = {}
    for rights in ("unrestricted_free", "explicitly_restricted", "unverified"):
        counts = Counter(row["bucket"] for row in results if row["rights"] == rights)
        layered[rights] = {k: counts[k] for k in BUCKETS}
    return {"rights_by_requiredness": layered, "capture_count": len(captures), "captures": captures,
            "operations": sorted(results, key=lambda row: row["identity_key"])}


def item_key(dataset_id, operation):
    return f"data_go_kr:{dataset_id}:{upstream_operation_key(operation)}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture-receipts", type=Path, required=True)
    parser.add_argument("--capture-root", type=Path, required=True)
    parser.add_argument("--include-per-operation", action="store_true")
    args = parser.parse_args()
    pins, _ = read_json_input(CONTRACT / "reviewed-sources.json")
    earlier, _ = read_json_input(CONTRACT / "requiredness-initial-captures.json")
    report, report_sha = read_historical_json(f"reports/runtime-freshness-imports/{RUN}.json", pins["historical_import_sha256"])
    registry, registry_sha = read_historical_json("data/data-go-kr.registry.json", pins["registry_sha256"])
    manifest, manifest_sha = read_historical_json("reports/data-go-kr/operation-manifest.json", pins["manifest_sha256"])
    cohort, projected = inventory(report, registry)
    receipts, statuses = read_receipts(args.capture_receipts, args.capture_root, earlier)
    output = audit(registry, manifest, projected, receipts)
    output.update(schema_version="datapan.operation-safe-request-requiredness.v1", cli_revision=CLI_REVISION,
                  historical_run_id=RUN, historical_revision=HISTORICAL_REVISION, historical_import_sha256=report_sha,
                  registry_sha256=registry_sha,
                  manifest_sha256=manifest_sha, cohort_operations=cohort["operation_count"],
                  cohort_dataset_ids=cohort["dataset_count"], capture_http_status_counts=statuses, observed_v3_missing_params=False,
                  observed_skip_transitions=0)
    if not args.include_per_operation:
        output.pop("operations")
    print(json.dumps(output, indent=2, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
