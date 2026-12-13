#!/usr/bin/env python3
"""Replay independently located public guide code facts; never issue a review."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree
from jsonschema import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_provider_result_codes import Evidence, MANIFEST, ROOT, MiB, bounded, require, sha, strict_json
from operation_document_evidence import DOWNLOAD_ROUTE, MAX_GUIDE_BYTES, _docx_tables, _parse_html

PROVENANCE = ROOT / "contracts/provider-result-code-guides/official-xml.v1.json"


def code_path(example):
    start = example.find("<?xml")
    if start < 0:
        start = example.find("<")
    require(start >= 0 and not re.search(r"<!\s*(?:DOCTYPE|ENTITY)", example, re.I), "unsafe or missing XML sample")
    root = ElementTree.fromstring(example[start:])
    matches = []
    pending = [(root, [])]
    while pending:
        node, prefix = pending.pop()
        name = node.tag
        if name.startswith("{"):
            namespace, name = name[1:].split("}", 1)
        else:
            namespace = ""
        path = [*prefix, {"namespace": namespace, "local_name": name}]
        if name == "resultCode":
            require(not list(node) and node.text is not None, "response code is not a scalar XML text node")
            matches.append((path, node.text))
        pending.extend((child, path) for child in node)
    require(len(matches) == 1, "response sample has no unique provider-code path")
    return matches[0]


def capture_index(root, manifest):
    index = {}
    for line in bounded(manifest, 128 * 1024).decode().splitlines():
        url, hexdigest, date, raw_path, status = line.split("\t")
        path = Path(raw_path).resolve()
        require(path.is_relative_to(root.resolve()) and url not in index, "invalid or duplicate capture locator")
        index[url] = hexdigest, date, path, status
    return index


def read_capture(index, ref, cap):
    digest, date, path, status = index[ref["url"]]
    require(status == "200" and digest == ref["sha256"] and date == ref["retrieved_at"], "capture metadata differs")
    raw = bounded(path, cap)
    require(sha(raw) == digest and len(raw) == ref["bytes"], "capture bytes differ")
    return raw


def validate(fact, registration, evidence, index):
    identity = registration["provenance"]
    dataset, operation = fact["dataset_id"], fact["operation_name"]
    require((identity["dataset_id"], identity["upstream_operation_key"], identity["operation_name"]) ==
            (dataset, fact["operation_key"], operation), "registered operation mismatch")
    parent = fact["parent"]
    require(parent["url"] == f"https://www.data.go.kr/data/{dataset}/openapi.do", "unexpected catalogue URL")
    page = _parse_html(read_capture(index, parent, 2 * MiB))
    require(page.hidden.get("publicDataPk") == [dataset] and sum(
        option.get("value") == fact["operation_key"] and option.get("name") == operation for option in page.options
    ) == 1, "catalogue operation selector mismatch")
    require(len(page.attachments) == 1, "catalogue guide selector is not unique")
    attachment, sequence = page.attachments[0]
    guide = fact["guide"]
    require(guide["url"] == f"https://www.data.go.kr{DOWNLOAD_ROUTE}?" +
            urlencode({"atchFileId": attachment, "fileDetailSn": sequence}), "guide is not bound to the exact catalogue page")
    tables = _docx_tables(read_capture(index, guide, MAX_GUIDE_BYTES))

    def cell(which):
        table, row, column = fact["cells"][which]
        require(all(type(i) is int and i >= 0 for i in (table, row, column)), "invalid guide cell locator")
        return tables[table][row][column]

    header, output, sample = (fact["cells"][key][0] for key in ("operation", "field", "response_sample"))
    require(output == header + 2 and sample == header + 3 and fact["cells"]["map"][0] == output
            and fact["cells"]["request_example"][0] == fact["cells"]["response_label"][0] == sample
            and fact["cells"]["field"][:2] == fact["cells"]["map"][:2],
            "guide field and sample do not share the exact operation section")
    require(cell("operation") == operation, "guide operation title mismatch")
    require(cell("field") == "resultCode", "guide describes another response field")
    declared = re.fullmatch(r'조회 성공 “(1)”실패 “(0)”|(200):정상(300):실패', cell("map"))
    require(declared is not None, "guide lacks an exact positive and error declaration")
    success, error = [v for v in declared.groups() if v is not None]
    require(cell("response_label") == "응답 메시지", "sample is not labeled an official response")
    match = re.search(r"https?://[^\s<>]+", cell("request_example"))
    require(match is not None, "guide does not bind the endpoint")
    guide_endpoint = urlsplit(match[0])
    registered = urlsplit(registration["transport"]["endpoint"])
    require((guide_endpoint.hostname, guide_endpoint.path) == (registered.hostname, registered.path), "guide endpoint host/path differs")
    require((guide_endpoint.scheme, registered.scheme) == tuple(fact["guide_and_registry_schemes"]), "transport revision differs")
    path, literal = code_path(cell("response_sample"))
    require(literal == success, "sample and provider success map disagree")
    expected = {"path": {"kind": "xml_qname_path", "segments": path}, "value_type": "string",
                "basis": "documented_code_map", "success_values": [success], "error_values": [error]}
    evidence.code_validator.validate(fact["provider_result_codes"] | {"source_refs": [{
        "artifact_path": "contracts/provider-result-code-guides/official-xml.v1.json",
        "sha256": sha(PROVENANCE.read_bytes()), "json_pointer": f"#/operations/{fact['index']}",
        "evidence_kind": "operation_document",
    }]})
    require(expected == fact["provider_result_codes"], "typed guide declaration differs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="local URL/SHA/date/path/status capture TSV")
    parser.add_argument("capture_root", type=Path)
    args = parser.parse_args()
    try:
        doc = strict_json(bounded(PROVENANCE, 64 * 1024))
        require(doc["review_status"] == "not_reviewed_for_runtime", "guide facts must not mint review")
        index = capture_index(args.capture_root, args.manifest)
        evidence = Evidence(ROOT)
        manifest, _ = evidence.read(MANIFEST, 32 * MiB)
        registrations = {o["operation_id"]: o for o in manifest["operations"]}
        seen = set()
        for i, fact in enumerate(doc["operations"]):
            op_id = fact["operation_id"]
            require(op_id not in seen and fact["index"] == i, "duplicate or reordered guide provenance")
            seen.add(op_id)
            validate(fact, registrations[op_id], evidence, index)
        print(f"verified {len(seen)} typed guide declarations; no runtime assertions or reviews created")
    except (ValueError, KeyError, IndexError, OSError, ElementTree.ParseError, ValidationError):
        parser.exit(1, "guide provider code provenance failed validation\n")


if __name__ == "__main__":
    main()
