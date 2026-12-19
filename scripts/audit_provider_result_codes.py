#!/usr/bin/env python3
"""Join verified monthly failures to pinned operation documentation, offline.

Outputs diagnostic candidates, not health, a new review, or deployable assertions.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from functools import cache
import csv
import hashlib
import importlib.util
from io import BytesIO
from itertools import islice
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from runtime_evidence_projection import (  # noqa: E402
    _binding, digest, operation_contract, operation_manifest_index, upstream_operation_key,
)

CODES = frozenset("200 C00 0000 000 OK 1 2000 S-SRVC-001".split())  # triage filter only
DOC_DIR = "reports/operation-document-evidence/v2"
ASSERT_DIR = "reports/operation-response-assertions"
MANIFEST = "reports/data-go-kr/operation-manifest.json"
REGISTRY = "data/data-go-kr.registry.json"
FIELDS = ("upstream_api_id", "source_identity_sha256", "method_action_sha256",
          "parameter_contract_sha256", "contract_sha256")
MiB = 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def bounded(path, cap):
    with path.open("rb") as f:
        raw = f.read(cap + 1)
    require(len(raw) <= cap, "input exceeds byte limit")
    return raw


def strict_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "duplicate JSON key")
        return obj

    def reject_constant(_):
        raise ValueError("nonstandard JSON number")

    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject_constant)


@cache
def run_receipt_validator():
    path = ROOT / "schemas/datapan.runtime-freshness-run-receipt.v1.schema.json"
    return jsonschema.Draft202012Validator(strict_json(bounded(path, MiB)), format_checker=jsonschema.FormatChecker())


def read_run(directory):
    run_id = directory.name
    require(re.fullmatch(r"[1-9][0-9]{0,19}", run_id), "invalid monthly run directory")
    require(not any((directory / name).is_symlink() for name in ("meta", "receipt.zip")), "symlinked receipt input")
    metadata = bounded(directory / "meta", 256).decode("ascii").split()
    require(len(metadata) == 2 and re.fullmatch(r"[1-9][0-9]{0,19}", metadata[0]), "invalid artifact metadata")
    archive = bounded(directory / "receipt.zip", 4 * MiB)
    require(metadata[1] == "sha256:" + sha(archive), "monthly receipt ZIP digest mismatch")
    with ZipFile(BytesIO(archive)) as z:
        limits = {"run-receipt.json": 256 * 1024, "verification.json": 8 * MiB}
        members = z.infolist()
        require(sorted(m.filename for m in members) == sorted(limits), "unexpected or duplicate receipt ZIP member")
        require(all(m.file_size <= limits[m.filename] for m in members), "receipt ZIP member exceeds byte limit")
        receipt = strict_json(z.read("run-receipt.json"))
        raw = z.read("verification.json")
    run_receipt_validator().validate(receipt)
    require(receipt["run_id"] == run_id, "monthly receipt run ID mismatch")
    require(receipt["combined_verification"] == {"path": "consolidated/verification.json", "bytes": len(raw), "sha256": sha(raw)},
            "combined verification binding mismatch")
    verification = strict_json(raw)
    rows = verification["results"]
    require(verification.get("run_id", run_id) == run_id and isinstance(rows, list) and len(rows) <= 2000,
            "verification run ID or results shape mismatch")
    keys = []
    statuses = Counter()
    status_names = ("verified", "failed", "skipped", "unknown")
    for row in rows:
        status = row.get("status")
        statuses[status if status in status_names else "unknown"] += 1
        key = row["identity_key"]
        require(isinstance(key, str) and 0 < len(key) <= 512, "invalid verification identity")
        keys.append(key)
        if row.get("contract_binding") is not None:
            binding = _binding(row)
            require(binding is not None and binding["identity_key"] == key and binding["run_id"] == run_id
                    and row["dataset_id"] == binding["dataset_id"],
                    "result contract run ID or identity mismatch")
    exact = {"count": len(keys), "sha256": digest(sorted(keys))}
    equality = receipt["identity_equality"]
    require(len(keys) == len(set(keys)) and equality["equal"] is True and equality["planned"] == equality["reported"] == exact,
            "receipt operation identity set mismatch")
    shards = receipt["shards"]
    summary = receipt["summary"]
    require(summary["expected_shards"] == summary["shards"] == len(shards)
            and {shard["shard_index"] for shard in shards} == set(range(len(shards)))
            and summary["planned_operations"] == summary["reported_results"] == len(rows)
            and len(rows) == sum(shard["operation_count"] for shard in shards), "receipt shard or result counts mismatch")
    verification_summary = verification["summary"]
    require(type(verification_summary["total"]) is int and verification_summary["total"] == len(rows)
            and all(type(verification_summary[name]) is int and statuses[name] == summary[name] == verification_summary[name]
                    for name in status_names), "receipt status counts mismatch")
    # A listed digest is only a receipt association, not proof of a row's
    # membership in the plan. Some historical receipts repeat the last plan.
    plan_digests = {shard["batch_plan"]["sha256"] for shard in shards}
    return {"run_id": run_id, "artifact_id": metadata[0], "sha256": metadata[1]}, rows, plan_digests


class Evidence:
    """Read only exact paths registered in the checkout's local release manifest."""

    def __init__(self, root):
        self.root = root
        entries = strict_json(bounded(root / "manifest.json", 4 * MiB))["artifacts"]
        self.entries = {entry["path"]: entry for entry in entries}
        require(len(self.entries) == len(entries), "duplicate release manifest path")
        self.document_validator = self.validator("operation-document-evidence.v2")
        self.capture_validator = self.validator("operation-document-capture-receipt.v2")
        self.assertion_validator = self.validator("operation-response-assertion.v2")
        self.code_validator = self.assertion_validator.evolve(schema={
            "$defs": self.assertion_validator.schema["$defs"], "$ref": "#/$defs/provider_result_codes",
        })

    def validator(self, name):
        schema = strict_json(bounded(self.root / "schemas" / f"datapan.{name}.schema.json", MiB))
        return jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())

    def read(self, name, cap=MiB):
        entry = self.entries[name]
        path = self.root / name
        require(path.resolve().is_relative_to(self.root.resolve()), "artifact path escapes checkout")
        raw = bounded(path, cap)
        ref = {"path": name, "bytes": len(raw), "sha256": sha(raw)}
        require(all(ref[k] == entry[k] for k in ref), "pinned Registry artifact mismatch")
        return strict_json(raw), ref

    def document(self, registration, key, operation):
        dataset, seq = key.split(":")[1:]
        name = f"{dataset}-{seq}.json"
        path = f"{DOC_DIR}/{name}"
        if path not in self.entries:
            return None
        document, ref = self.read(path)
        self.document_validator.validate(document)
        identity = document["identity"]
        prov = registration["provenance"]
        expected = dict(source_id="data_go_kr", provider=prov["provider"], source_system=prov["source_system"],
                        protocol=registration["protocol"], dataset_id=dataset, upstream_operation_key=seq,
                        operation_name=operation, operation_id=registration["operation_id"])
        require(all(identity.get(k) == v for k, v in expected.items()), "document operation binding mismatch")
        endpoint = urlsplit(registration["transport"]["endpoint"])
        for field, value in (("host", endpoint.hostname), ("path", endpoint.path)):
            fact = document["transport"][field]
            require(fact["status"] != "documented" or fact["value"] == value, "document endpoint mismatch")
        capture, _ = self.read(f"{DOC_DIR}/receipts/{name}")
        self.capture_validator.validate(capture)
        require(capture["status"] == "acquired" and capture["operation_id"] == identity["operation_id"]
                and capture["evidence_sha256"] == ref["sha256"], "document capture receipt mismatch")
        digests = {(d["sha256"], d["bytes"]) for d in capture["documents"] if d["present"]}
        bindings = document["source_bindings"]
        require(len({b["source_id"] for b in bindings}) == len(bindings)
                and all((b["sha256"], b["bytes"]) in digests for b in bindings), "unbound document source capture")
        return document, ref

    def reviewed(self, document, ref):
        identity = document["identity"]
        name = f"{ASSERT_DIR}/{identity['operation_id']}.json"
        if name not in self.entries:
            return None
        artifact, assertion_ref = self.read(name)
        self.assertion_validator.validate(artifact)
        require(artifact["document_evidence"] == ref, "reviewed assertion document pin mismatch")
        spec = importlib.util.spec_from_file_location("observation_plan_provider_code_check", ROOT / "scripts/generate-operation-observation-plan.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            module.validate_response_assertion_identity_binding(artifact, identity, identity)
            module._validate_assertion_v2_fact_binding(artifact, document, ref)
        except module.PlanError as exc:
            raise ValueError("reviewed assertion does not bind its document facts") from exc
        return artifact, assertion_ref


def code_literal(value, kind):
    # Receipt strings are a lossy wire representation: use literal equality,
    # never coerce strings like '000' into a different documented number.
    require(type(value) in {"string": (str,), "integer": (int,), "number": (int, float),
                            "boolean": (bool,)}[kind], "documented result code has wrong scalar type")
    return value if kind == "string" else json.dumps(value, allow_nan=False)


def facts(evidence, document, ref, codes):
    if document["parse_status"] not in {"parsed_complete", "parsed_with_unknowns"}:
        return [], [], True
    candidates, errors, ambiguous = [], [], False
    bindings = {b["source_id"] for b in document["source_bindings"]}
    for branch_kind in ("success_branches", "documented_http_error_branches"):
        for index, branch in enumerate(document["response_contract"][branch_kind]):
            if branch["http_status_code"] != 200:
                continue
            payload = branch["payload"]
            ambiguous |= payload["status"] == "conflict"
            fact = branch["provider_result_codes"]
            basis = {("documented", "explicit_documentation"): "documented_code_map",
                     ("example_only", "official_success_example"): "official_success_example"}.get(
                         (fact["status"], fact["evidence_strength"]))
            if not basis or fact["path"] is None or fact["value_type"] is None:
                continue
            path_kind = {"json": "json_pointer", "xml": "xml_qname_path"}.get(payload["kind"])
            if payload["status"] != "documented" or fact["path"]["kind"] != path_kind:
                continue
            require(any(field["path"] == fact["path"] and field["value_type"] == fact["value_type"]
                        and field["status"] in {"documented", "required"}
                        for field in branch["documented_fields"]), "unbound provider code path or type")
            pointer = f"#/response_contract/{branch_kind}/{index}/provider_result_codes"
            field_ref = {"artifact_path": ref["path"], "sha256": ref["sha256"], "json_pointer": pointer,
                         "evidence_kind": "operation_document"}
            predicate = dict(path=fact["path"], value_type=fact["value_type"], basis=basis, source_refs=[field_ref])
            for field, status in (("success_values", fact["status"]), ("error_values", "documented")):
                values = fact[field]
                if not values["values"]:
                    continue
                require(values["status"] == status and values["source_refs"] and fact["source_refs"], "unproven code values")
                require(all(r["locator"]["source_id"] in bindings for r in fact["source_refs"] + values["source_refs"]),
                        "unbound provider code locator")
                predicate[field] = values["values"]
            require(basis != "official_success_example" or "error_values" not in predicate, "success example cannot provide errors")
            evidence.code_validator.validate(predicate)
            kind = predicate["value_type"]
            if "error_values" in predicate:
                error_values = predicate.pop("error_values")
                errors.append({"matching_literals": sorted({code_literal(v, kind) for v in error_values} & codes),
                               "provider_result_codes": {k: v for k, v in predicate.items() if k != "success_values"}
                               | {"error_values": error_values}})
            successes = {code_literal(value, kind) for value in predicate.get("success_values", [])} & codes
            if successes and branch_kind == "success_branches":
                candidates.append({"matching_literals": sorted(successes), "provider_result_codes": predicate})
    return candidates, errors, ambiguous


def catalogue_hint(operation, index, registry_ref):
    """Exact flat official labels can prove semantics, not typed XML paths."""
    raw = operation["source"]["raw"]
    if raw.get("data_format") != "XML":
        return None
    labels = raw.get("response_param_nm")
    names = raw.get("response_param_nm_en")
    if not isinstance(labels, str) or not isinstance(names, str):
        return None
    names, labels = names.split(","), next(csv.reader([labels]))
    if len(names) != len(labels) or names.count("resultCode") != 1:
        return None
    label = labels[names.index("resultCode")]
    if label != "조회성공 1, 실패 0":
        return None
    return {"source_artifact": registry_ref, "pointer": f"#/{index[0]}/operations/{index[1]}/source/raw",
            "field": "resultCode", "published_label": label,
            "missing": ["exact_xml_qname_path", "scalar_type", "branch_document_and_review"]}


def observations(runs):
    selected, verified, receipts = defaultdict(list), defaultdict(list), []
    directories = sorted(islice(runs.iterdir(), 63))
    require(0 < len(directories) <= 62 and all(p.is_dir() and not p.is_symlink() for p in directories),
            "monthly input must contain only 1–62 run directories")
    for directory in directories:
        receipt, rows, plan_digests = read_run(directory)
        receipts.append(receipt)
        for row in rows:
            key, operation = row["identity_key"], row["operation"]
            require(isinstance(operation, str) and 0 < len(operation) <= 512, "invalid verification operation")
            provider_status = row.get("provider_status") or {}
            code = provider_status.get("code")
            binding = row.get("contract_binding")
            if row["status"] == "failed" and type(row.get("http_status")) is int and row["http_status"] == 200 and isinstance(code, str) and code in CODES:
                known_envelope = provider_status.get("ok") is False and provider_status.get("source") == "resultCode/resultMsg"
                listed_plan = binding is not None and binding["plan_sha256"] in plan_digests
                selected[key, operation].append((receipt["run_id"], code, binding, known_envelope, listed_plan))
            if row["status"] == "verified" and binding and binding["plan_sha256"] in plan_digests:
                verified[key, operation].append((receipt["run_id"], binding["contract_sha256"]))
    require(len({r["artifact_id"] for r in receipts}) == len(receipts), "monthly artifact ID reused across runs")
    return receipts, selected, verified


def current_registrations(evidence, keys):
    registry, registry_ref = evidence.read(REGISTRY, 160 * MiB)
    manifest, _ = evidence.read(MANIFEST, 32 * MiB)
    snapshot = manifest["source_snapshot"]
    require(all(snapshot[k] == registry_ref[k] for k in ("path", "sha256", "bytes")), "operation manifest snapshot mismatch")
    manifest_index = operation_manifest_index(manifest)
    registrations = defaultdict(list)
    dataset_ids = {key.split(":")[1] for key in keys if re.fullmatch(r"data_go_kr:[0-9]+:[A-Za-z0-9._-]+", key)}
    for dataset_index, dataset in enumerate(registry):
        dataset_id = dataset["id"]
        if dataset_id not in dataset_ids:
            continue
        for index, operation in enumerate(dataset.get("operations", [])):
            seq = upstream_operation_key(operation)
            key = f"data_go_kr:{dataset_id}:{seq}"
            if key not in keys:
                continue
            source_system = operation["source"]["system"]
            matches = manifest_index.get((dataset_id, source_system, seq), [])
            for registration in matches:
                contract = operation_contract(dataset, operation, index, registration)
                registrations[key].append((registration, contract, catalogue_hint(operation, (dataset_index, index), registry_ref)))
    return registrations


def is_result_code_path(path):
    if path["kind"] == "json_pointer":
        return path["value"].rsplit("/", 1)[-1] == "resultCode"
    return path["kind"] == "xml_qname_path" and path["segments"][-1]["local_name"] == "resultCode"


def classify(evidence, key, operation, failures, registrations):
    codes = {code for _, code, _, envelope, _ in failures if envelope}
    row = {"identity_key": key, "operation": operation, "code_counts": dict(Counter(code for _, code, _, _, _ in failures)),
           "failed_run_ids": sorted({run_id for run_id, _, _, _, _ in failures}),
           "unlisted_plan_failure_rows": sum(not listed for _, _, _, _, listed in failures),
           "unrecognized_envelope_failure_rows": sum(not envelope for _, _, _, envelope, _ in failures)}
    matches = registrations[key]
    if len(matches) != 1:
        return row | {"disposition": "conflict" if matches else "unknown",
                      "blocking_reason": "ambiguous_registration" if matches else "missing_registration"}
    registration, contract, hint = matches[0]
    row["operation_id"] = registration["operation_id"]
    if operation != contract["operation"] or any(
        binding and (binding["source_id"] != "data_go_kr"
                     or f"data_go_kr:{binding['dataset_id']}:{binding['operation_key']}" != key
                     or any(binding[k] != contract[k] for k in FIELDS))
        for _, _, binding, _, _ in failures
    ):
        return row | {"disposition": "conflict", "blocking_reason": "runtime_registration_binding_mismatch"}
    if not codes:
        return row | {"disposition": "unknown", "blocking_reason": "unrecognized_failure_envelope"}
    if not contract["contract_complete"] or any(not binding for _, _, binding, _, _ in failures):
        return row | {"disposition": "unknown", "blocking_reason": "missing_complete_runtime_contract_binding"}
    if hint is not None and "1" in codes:
        row["catalogue_hint"] = hint
    exact = evidence.document(registration, key, operation)
    if exact is None:
        return row | {"disposition": "unknown", "blocking_reason": "missing_exact_operation_document"}
    document, ref = exact
    row["document_evidence"] = ref
    candidates, errors, ambiguous = facts(evidence, document, ref, codes)
    # The receipt's source tag identifies a named field family, not its exact
    # response path or scalar type. Keep fact discovery independent of runtime classification.
    candidates = [item for item in candidates if is_result_code_path(item["provider_result_codes"]["path"])]
    errors = [item for item in errors if is_result_code_path(item["provider_result_codes"]["path"])]
    if errors:
        row["documented_error_facts"] = errors
    covered = {code for candidate in candidates for code in candidate["matching_literals"]}
    if ambiguous:
        return row | {"disposition": "conflict", "blocking_reason": "ambiguous_document_or_response_media_type"}
    if any(e["matching_literals"] for e in errors) or any(sum(code in c["matching_literals"] for c in candidates) > 1 for code in covered):
        return row | {"disposition": "conflict", "blocking_reason": "ambiguous_or_contradictory_source_code_fact"}
    if not covered:
        return row | {"disposition": "unknown", "blocking_reason": "no_matching_typed_success_declaration"}
    row["documentary_candidates"] = candidates
    row["undocumented_observed_literals"] = sorted(codes - covered)
    existing = evidence.reviewed(document, ref)
    if existing is not None:
        assertion, assertion_ref = existing
        reviewed_matches = [candidate for candidate in candidates if any(
            branch["classification"] == "success"
            and branch.get("provider_result_codes")
            and all(branch["provider_result_codes"].get(k) == v
                    for k, v in candidate["provider_result_codes"].items() if k != "source_refs")
            and candidate["provider_result_codes"]["source_refs"][0] in branch["provider_result_code_evidence_refs"]
            for branch in assertion["assertion"].get("branches", [])
        )]
        if reviewed_matches:
            row["existing_review"] = {"assertion": assertion_ref, "review": assertion["review"],
                                      "matching_literals": sorted({code for c in reviewed_matches for code in c["matching_literals"]})}
    return row | {"disposition": "unknown", "blocking_reason": "observed_envelope_exact_path_and_type_unproven"}


def audit(root, runs):
    receipts, selected, verified = observations(runs)
    evidence = Evidence(root)
    registrations = current_registrations(evidence, {identity for identity, _ in selected}) if selected else defaultdict(list)
    rows = []
    for (key, operation), failures in sorted(selected.items()):
        row = classify(evidence, key, operation, failures, registrations)
        row["later_verified_run_ids"] = sorted({
            run for run, contract_sha in verified[key, operation]
            if any(binding and binding["contract_sha256"] == contract_sha and int(run) > int(failed_run)
                   for failed_run, _, binding, _, listed in failures if listed)
        })
        rows.append(row)
    counts = Counter(row["disposition"] for row in rows)
    return {"verified_receipts": receipts, "summary": {
        "failure_rows": sum(map(len, selected.values())), "distinct_operation_identities": len(rows),
        "unlisted_plan_failure_rows": sum(row["unlisted_plan_failure_rows"] for row in rows),
        "unrecognized_envelope_failure_rows": sum(row["unrecognized_envelope_failure_rows"] for row in rows),
        "documentary_candidate_operations": sum("documentary_candidates" in row for row in rows),
        "recoverable": counts["recoverable"], "unknown": counts["unknown"], "conflict": counts["conflict"],
        "catalogue_hint_only": sum("catalogue_hint" in row and row["disposition"] == "unknown" for row in rows),
        "existing_reviewed_positive": sum("existing_review" in row for row in rows),
        "repeated_failure_operations": sum(len(row["failed_run_ids"]) > 1 for row in rows),
        "later_verified_operations": sum(bool(row["later_verified_run_ids"]) for row in rows),
    }, "operations": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, help="local directory containing numeric run directories with meta and receipt.zip")
    parser.add_argument("--check", type=Path, help="compare against a previously generated audit JSON without writing")
    args = parser.parse_args()
    try:
        data = audit(ROOT, args.runs)
        if args.check is not None:
            require(strict_json(bounded(args.check, 16 * MiB)) == data, "existing audit differs from verified inputs")
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, RecursionError, BadZipFile, jsonschema.ValidationError) as exc:
        # Do not print input content (e.g. the payload embedded in schema errors).
        parser.exit(1, f"provider result-code audit failed: {exc if type(exc) is ValueError else type(exc).__name__}\n")


if __name__ == "__main__":
    main()
