#!/usr/bin/env python3
"""Project pinned CLI missing-name heuristics over the exact historical catalogue."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter

from operation_safe_request_values import (
    CONTRACT, HISTORICAL_REVISION, PAGE_NAMES, RUN, SIZE_NAMES, read_historical_json, read_json_input, require,
)
from runtime_evidence_projection import upstream_operation_key

CLI_REVISION = "d4226321c1a4c6c7aa091753dc6f03f4ab04cddd"
# Mirrors VerificationParams in the producer-pinned CLI, not documented requiredness.
CLI_FILLED = PAGE_NAMES | SIZE_NAMES | {
    "type", "_type", "datatype", "data_type", "returntype", "return_type", "resulttype", "result_type",
    "acyear", "ac_year", "year", "yyyy", "stdyear", "std_year", "servicekey", "service_key", "apikey",
    "api_key", "authapikey", "auth_api_key", "authkey", "auth_key",
}
FMT = re.compile(r"(?<![a-z])(?:yyyy-mm-dd|yyyymmddhhmmss|yyyymmdd|yyyymm|yyyy)(?![a-z])", re.I)
DATE = re.compile(r"(?:base.?date|deal.?ymd|startdate|enddate|std_?dt|std_?yymm|std_?yy|begin_?(?:dt|de)|expry_?dt|"
                  r"(?:lib|reg|open|close|pbanc|bid|opbd)[a-z_]*(?:ymd|date)|기준일|기준연월|조회연월|개찰일|갱신시점|"
                  r"인허가일자|공고일\s*(?:시작|종료)|(?:시작|종료)\s*(?:일자|연월|년월|일시)|년월일시)", re.I)
REGION = re.compile(r"(?:lawd_?cd|stdg_?cd|si_?do_?(?:name|nm|cd)|sgg_?(?:nm|cd)|법정동|행정구역|시군구|지자체코드)", re.I)
AGENCY = re.compile(r"(?:(?:station|agency|org|office|instt|institution|atmy)[a-z_]*(?:code|id|cd|no)|"
                    r"기관코드|관측소|정류소|정류장|관할기관|관서코드)", re.I)
FREE_TEXT = re.compile(r"(?:keyword|search_?(?:word|text|term)|query_?text|검색어|키워드|자유\s*텍스트)", re.I)


def classify(name, label):
    text = f"{name} {label}"
    if re.search(r"(?:\bbrdt\b|생년월일|환자|주민등록)", text, re.I):
        return "other"
    if FMT.search(text) or DATE.search(text):
        return "date_period"
    if REGION.search(text):
        return "region_admin"
    if AGENCY.search(text):
        return "agency_station"
    if FREE_TEXT.search(text):
        return "free_text_keyword"
    return "other"


def operation_inventory(op, pointer):
    projected = []
    for index, param in enumerate(op["request_params"]):
        name = param["name"]
        normalized = name.strip().lower().replace("-", "_").replace(" ", "_")
        if not normalized or normalized in CLI_FILLED:
            continue
        label = param.get("label", "")
        format_hint = FMT.search(f"{name} {label}")
        projected.append({
            "name": name, "class": classify(name, label), "declared_type": param.get("type"),
            "date_format_hint": format_hint[0].upper() if format_hint else None,
            "published_code_system_label": bool(re.search(r"법정동코드", label)),
            "catalogue_selector": f"{pointer}/request_params/{index}",
        })
    return projected


def inventory(historical, registry):
    target_rows = [r for r in historical["results"] if r["status"] == "skipped"
                   and r["reason"] == "missing_required_params"]
    targets = {r["identity_key"]: r for r in target_rows}
    require(len(targets) == len(target_rows), "duplicate_projected_historical_identity")
    records = {}
    for i, dataset in enumerate(registry):
        for j, op in enumerate(dataset["operations"]):
            key = f'data_go_kr:{dataset["id"]}:{upstream_operation_key(op)}'
            if key not in targets:
                continue
            target = targets[key]
            require(key not in records and target["operation"] == op["name"]
                    and target["dataset_id"] == dataset["id"], "historical_inventory_binding_mismatch")
            require(not op.get("default_params") and not dataset.get("smoke"), "historical_override_not_supported")
            records[key] = operation_inventory(op, f"#/{i}/operations/{j}")
    require(records.keys() == targets.keys(), "historical_operation_missing")
    names, affected, only, dates, code_labels = (Counter() for _ in range(5))
    for params in records.values():
        classes = {p["class"] for p in params}
        names.update(p["class"] for p in params)
        affected.update(classes)
        if len(classes) == 1:
            only.update(classes)
        dates.update({p["date_format_hint"] for p in params if p["date_format_hint"] and p["class"] == "date_period"})
        if any(p["published_code_system_label"] for p in params if p["class"] == "region_admin"):
            code_labels["region_admin"] += 1
    return {
        "operation_count": len(records),
        "dataset_count": len({r["dataset_id"] for r in targets.values()}),
        "ops_without_projected_names": sum(not p for p in records.values()),
        "projected_names_by_class": dict(names),
        "ops_with_projected_class": dict(affected),
        "ops_exclusively_in_projected_class_theoretical_upper_bound": dict(only),
        "ops_with_date_format_hints": dict(dates),
        "ops_with_region_code_system_label": dict(code_labels),
        "explicit_projected_parameter_types": sum(p["declared_type"] is not None for ps in records.values() for p in ps),
        "observed_v3_missing_params": False,
        "confirmed_class_skip_transitions": 0,
    }, records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-projected-names", action="store_true", help="include diagnostic names and catalogue selectors")
    args = parser.parse_args()
    pins, _ = read_json_input(CONTRACT / "reviewed-sources.json")
    historical, historical_sha = read_historical_json(f"reports/runtime-freshness-imports/{RUN}.json",
                                                   pins["historical_import_sha256"])
    registry, registry_sha = read_historical_json("data/data-go-kr.registry.json", pins["registry_sha256"])
    result, records = inventory(historical, registry)
    result.update(schema_version="datapan.operation-safe-request-inventory.v1", historical_run_id=RUN,
                  historical_import_sha256=historical_sha, historical_revision=HISTORICAL_REVISION,
                  registry_sha256=registry_sha, cli_revision=CLI_REVISION)
    if args.include_projected_names:
        result["projected_operations"] = records
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
