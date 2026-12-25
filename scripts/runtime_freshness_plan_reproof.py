#!/usr/bin/env python3
"""Offline reconstruction of the repeated-final-shard historical receipts."""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from copy import deepcopy
from functools import cache
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
from zipfile import BadZipFile, ZipFile

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
# Only import our trusted checkout; never add producer data to sys.path.
sys.path.insert(0, str(ROOT / "scripts"))
from runtime_evidence_projection import (  # noqa: E402
    bind_result_to_plan, make_contract_binding, operation_contract,
    operation_manifest_index, upstream_operation_key,
)

DIRECTORY = Path("contracts/runtime-freshness-plan-reproof")
SCHEMA = "datapan.runtime-freshness-plan-reproof.v1"
BASE = "33a0b76f"
FIRST, LAST = 44854364305, 48966251972
SHARDS, SIZE = 8, 100
TOTAL = SHARDS * SIZE
MAX_FILE = 4 * 1024 * 1024
QUEUE = "reports/runtime-freshness-queue.json"
REGISTRY = "data/data-go-kr.registry.json"
MANIFEST = "reports/data-go-kr/operation-manifest.json"
BATCH_SCHEMA = "schemas/datapan.runtime-freshness-batch.v1.schema.json"
REPORT_SCHEMA = "schemas/datapan.verification.v1.schema.json"
RECEIPT_SCHEMA = "schemas/datapan.runtime-freshness-run-receipt.v1.schema.json"
GENERATOR = "scripts/generate-runtime-freshness-batch.py"
PROJECTION = "scripts/runtime_evidence_projection.py"
CONSOLIDATOR = "scripts/consolidate-runtime-freshness-run.py"
MATERIALIZER = "scripts/materialize-canonical-registry.py"
WORKFLOW = ".github/workflows/runtime-freshness-verify.yml"
# Audited producer behavior: schedule -> GITHUB_RUN_NUMBER, 8x100, manifest
# materialization, consolidation reuses the final plan in the shard loop.
CODE_OBJECTS = {
    GENERATOR: {"681e6191c0b2ab941279f43b9e2c42cf7f146d13"},
    PROJECTION: {"1d3dff0e55851b2e53d6e09eb225f2dbc47eb6b9"},
    CONSOLIDATOR: {"d492612e2a31f09f1561556fffb74eff44491ce5"},
    MATERIALIZER: {"e7a041919cafe8d7f3b0bfffa49e52ba0bad59bf"},
    WORKFLOW: {"62f3663eefd8c9b986ab5e3853a95a2d03e2058e", "05155fc912f3607934dc64b279c989a4581abfe8"},
    BATCH_SCHEMA: {"0140440eb18512b453be74f95a4665d4d440a46c"},
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def hex_digest(value, length=64):
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def unique_keys(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON key")
    return result


def reject_constant(_value):
    raise ValueError("non-JSON constant")


def load(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys, parse_constant=reject_constant)


def encode(value, *, sort_keys=False):
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=sort_keys) + "\n").encode()


def digest_list(items):
    return sha(json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def file_ref(path, data):
    return {"path": path, "bytes": len(data), "sha256": sha(data)}


@cache
def schema(path):
    value = load((ROOT / path).read_bytes())
    if path == REPORT_SCHEMA:
        # Producer timing is diagnostic-only (#982), not part of stored evidence.
        # Validate the extra field in place without changing any source bytes.
        value["$defs"]["result"]["properties"]["duration_ms"] = {"type": "integer", "minimum": 0}
    return jsonschema.Draft202012Validator(value, format_checker=jsonschema.FormatChecker())


def schema_check(path, value):
    error = next(schema(path).iter_errors(value), None)
    require(error is None, f"schema mismatch: {path}")


def producer(pin):
    require(isinstance(pin, dict), "trusted producer pin is not an object")
    id_, seed, revision = (pin.get(key) for key in ("id", "run_number", "head_sha"))
    require(type(id_) is int and FIRST <= id_ <= LAST and pin.get("event") == "schedule"
            and type(pin.get("run_attempt")) is int and pin["run_attempt"] == 1
            and type(seed) is int and 147 <= seed <= 168 and hex_digest(revision, 40),
            "no eligible trusted producer pin")
    return {"run_id": str(id_), "run_number": seed, "attempt": 1, "head_sha": revision, "event": "schedule"}


def artifact_members(metadata, artifact_zip):
    match = re.fullmatch(rb"([1-9][0-9]*)\tsha256:([a-f0-9]{64})\n?", metadata)
    require(match is not None, "invalid trusted GitHub artifact metadata")
    id_, digest = (value.decode("ascii") for value in match.groups())
    require(0 < len(artifact_zip) <= MAX_FILE and sha(artifact_zip) == digest, "ZIP digest/size mismatch")
    try:
        with ZipFile(BytesIO(artifact_zip)) as archive:
            members = {member.filename: member for member in archive.infolist()}
            require(len(archive.infolist()) == 2 and set(members) == {"verification.json", "run-receipt.json"}
                    and all(0 < member.file_size <= MAX_FILE for member in members.values()), "unexpected ZIP members")
            report, receipt = (archive.read(members[name]) for name in ("verification.json", "run-receipt.json"))
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("invalid receipt ZIP") from exc
    return {"artifact_id": id_, "zip": file_ref("receipt.zip", artifact_zip),
            "report": file_ref("verification.json", report), "receipt": file_ref("run-receipt.json", receipt)}, report, receipt


@cache
def report_boundary():
    return runpy.run_path(str(ROOT / CONSOLIDATOR))["scan_boundary"]


def evidence(trusted_pin, artifact_metadata, artifact_zip):
    pin = producer(trusted_pin)
    artifact, report_bytes, receipt_bytes = artifact_members(artifact_metadata, artifact_zip)
    report, receipt = load(report_bytes), load(receipt_bytes)
    schema_check(REPORT_SCHEMA, report)
    report_boundary()(report, "historical verification")
    schema_check(RECEIPT_SCHEMA, receipt)
    run_id = pin["run_id"]
    require(receipt["run_id"] == run_id and receipt["combined_verification"] ==
            file_ref("consolidated/verification.json", report_bytes), "receipt/report lineage mismatch")
    rows = report["results"]
    require(report["provider"] == "data.go.kr" and not report["truncated"] and len(rows) == TOTAL,
            "report must contain the complete scheduled run")
    by_plan = defaultdict(dict)
    identities, mapped = set(), set()
    for row in rows:
        require("duration_ms" not in row or type(row["duration_ms"]) is int, "non-integer duration diagnostic")
        binding = row.get("contract_binding")
        require(isinstance(binding, dict), "report row is unbound")
        identity = f"data_go_kr:{row['dataset_id']}:{binding['operation_key']}"
        key = (row["dataset_id"], row["operation"])
        require(row.get("identity_key") == binding["identity_key"] == identity
                and binding["dataset_id"] == row["dataset_id"] and binding["source_id"] == "data_go_kr"
                and binding["run_id"] == run_id and identity not in identities and key not in mapped,
                "report binding/identity mismatch or duplicate")
        identities.add(identity)
        mapped.add(key)
        by_plan[binding["plan_sha256"]][identity] = row
    require(len(by_plan) == SHARDS and all(len(group) == SIZE for group in by_plan.values()), "wrong plan membership counts")
    status_counts = Counter(row["status"] for row in rows)
    statuses = {key: status_counts[key] for key in ("verified", "failed", "skipped", "unknown")}
    require(report["summary"] == {"total": TOTAL, **statuses} and receipt["summary"] == {
        "expected_shards": SHARDS, "shards": SHARDS, "planned_operations": TOTAL, "reported_results": TOTAL, **statuses,
    }, "receipt/report status totals mismatch")
    identity_set = {"count": TOTAL, "sha256": digest_list(sorted(identities))}
    require(receipt["identity_equality"]["planned"] == receipt["identity_equality"]["reported"] == identity_set,
            "receipt identity set mismatch")
    shards = receipt["shards"]
    require(len(shards) == SHARDS and all(shard["shard_index"] == i and shard["operation_count"] == SIZE
            and shard["verification"]["path"] == shard_path(run_id, i, "verification.json")
            and shard["batch_plan"] == shards[-1]["batch_plan"] for i, shard in enumerate(shards)),
            "not the historical repeated-final-plan receipt shape")
    return pin, artifact, report_bytes, receipt, by_plan


def shard_path(run_id, index, filename):
    return f"collected/runtime-freshness-{run_id}-shard-{index}/{filename}"


def row_binding_digest(rows):
    return digest_list([[row["identity_key"], row["dataset_id"], row["operation"], row["contract_binding"]]
                        for _, row in sorted(rows.items())])


def derived_receipt(receipt, plan_refs, by_plan):
    run_id = receipt["run_id"]
    require(isinstance(plan_refs, list) and len(plan_refs) == SHARDS, "expected eight regenerated plans")
    derived = deepcopy(receipt)
    require(plan_refs[-1] == receipt["shards"][-1]["batch_plan"], "regenerated final shard disagrees with raw receipt")
    seen = set()
    proofs = []
    for index, ref in enumerate(plan_refs):
        require(isinstance(ref, dict) and set(ref) == {"path", "bytes", "sha256"}
                and ref["path"] == shard_path(run_id, index, "batch-plan.json")
                and type(ref["bytes"]) is int and 0 < ref["bytes"] <= MAX_FILE
                and hex_digest(ref["sha256"]) and ref["sha256"] in by_plan and ref["sha256"] not in seen,
                "wrong regenerated plan reference")
        seen.add(ref["sha256"])
        # Keep output byte ordering independent of the proof JSON key order.
        ref = {key: ref[key] for key in ("path", "bytes", "sha256")}
        derived["shards"][index]["batch_plan"] = ref
        group = by_plan[ref["sha256"]]
        proofs.append({"shard_index": index, "operation_count": len(group), "batch_plan": ref,
                       "identity_sha256": digest_list(sorted(group)), "row_binding_sha256": row_binding_digest(group)})
    schema_check(RECEIPT_SCHEMA, derived)
    return encode(derived), proofs


def source_check(source):
    require(isinstance(source, dict) and set(source) == {"code", "inputs"}, "wrong replay source shape")
    code, inputs = source["code"], source["inputs"]
    require(isinstance(code, dict) and set(code) == set(CODE_OBJECTS)
            and all(isinstance(code[path], str) and code[path] in values for path, values in CODE_OBJECTS.items()),
            "unproven historical executable semantics")
    require(isinstance(inputs, dict) and set(inputs) == {QUEUE, REGISTRY, MANIFEST, "manifest.json"}, "wrong replay inputs")
    for record in inputs.values():
        require(isinstance(record, dict) and set(record) == {"git_blob", "bytes", "sha256"}
                and hex_digest(record["git_blob"], 40) and hex_digest(record["sha256"])
                and type(record["bytes"]) is int and record["bytes"] > 0, "invalid replay input identity")


def make_record(pin, artifact, receipt, source, plan_refs, by_plan):
    source_check(source)
    for group in by_plan.values():
        for row in group.values():
            binding = row["contract_binding"]
            require(binding["source_snapshot_sha256"] == source["inputs"][REGISTRY]["sha256"]
                    and binding["operation_manifest_sha256"] == source["inputs"][MANIFEST]["sha256"],
                    "row binding disagrees with pinned source inputs")
    derived, proofs = derived_receipt(receipt, plan_refs, by_plan)
    return {"schema_version": SCHEMA, "status": "re-proven", "producer": pin, "artifact": artifact,
            "source": source, "raw_repeated_batch_plan": receipt["shards"][-1]["batch_plan"],
            "shards": proofs, "derived_receipt": file_ref("run-receipt.reproved.json", derived)}, derived


def validate_reproof(record_bytes, *, trusted_record_sha256, trusted_pin, artifact_metadata, artifact_zip):
    """Accept only a reviewed, independently digest-pinned offline replay record.

    Returns verbatim report bytes and a separate derived receipt for strict
    validation only. Never use the derived receipt hash as raw provenance.
    """
    require(len(record_bytes) <= 32768 and hex_digest(trusted_record_sha256)
            and sha(record_bytes) == trusted_record_sha256, "unproven or tampered proof record")
    pin, artifact, report_bytes, receipt, by_plan = evidence(trusted_pin, artifact_metadata, artifact_zip)
    record = load(record_bytes)
    require(isinstance(record, dict) and isinstance(record.get("shards"), list)
            and len(record["shards"]) == SHARDS and all(isinstance(shard, dict) and "batch_plan" in shard
            for shard in record["shards"]) and "source" in record, "invalid proof record shape")
    expected, derived = make_record(pin, artifact, receipt, record["source"],
                                    [shard["batch_plan"] for shard in record["shards"]], by_plan)
    require(encode(expected, sort_keys=True) == record_bytes, "proof record does not reconcile to verified evidence")
    return report_bytes, derived


def git(*args):
    return subprocess.run(["git", "--no-replace-objects", "-C", str(ROOT), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def git_blob(revision, path):
    return git("rev-parse", "--verify", f"{revision}:{path}").decode("ascii").strip()


def projection_semantics(source):
    """Except one post-admission function and its sole import, require full AST equality."""
    module = ast.parse(source)
    excluded = ast.dump(ast.parse("import runtime_freshness_import_proof as fast_forward_proof").body[0])
    module.body = [node for node in module.body if not
                   (isinstance(node, ast.FunctionDef) and node.name == "immutable_import_binding_index")
                   and ast.dump(node) != excluded]
    return ast.dump(module)


@cache
def source_objects(revision):
    require(hex_digest(revision, 40) and git("cat-file", "-t", revision) == b"commit\n", "invalid pinned Git revision")
    code = {path: git_blob(revision, path) for path in CODE_OBJECTS}
    require(all(code[path] in allowed for path, allowed in CODE_OBJECTS.items()), "unproven producer code or workflow")
    objects = {path: git_blob(revision, path) for path in (QUEUE, REGISTRY, MANIFEST, "manifest.json")}
    return code, objects


@cache
def trusted_generator():
    require((ROOT / GENERATOR).read_bytes() == git("cat-file", "blob", next(iter(CODE_OBJECTS[GENERATOR]))),
            "trusted generator differs from the pinned producer generator")
    require(projection_semantics((ROOT / PROJECTION).read_bytes()) ==
            projection_semantics(git("cat-file", "blob", next(iter(CODE_OBJECTS[PROJECTION])))),
            "trusted contract functions differ from the historical producer projection")
    # Execute only the explicitly checked trusted checkout, never a producer blob or ZIP member.
    return runpy.run_path(str(ROOT / GENERATOR))


def read_inputs(objects, lfs_objects):
    inputs, values = {}, {}
    for path, blob in objects.items():
        raw = git("cat-file", "blob", blob)
        if path == REGISTRY:
            pointer = re.fullmatch(rb"version (?:https://huggingface\\.co/datasets/StatPan/datapan-registry/spec/v1|https://git-lfs\\.github\\.com/spec/v1)\noid sha256:([0-9a-f]{64})\nsize ([1-9][0-9]*)\n", raw)
            require(pointer is not None, "canonical registry is not a Git LFS pointer")
            oid, size = pointer[1].decode("ascii"), int(pointer[2])
            candidate = lfs_objects / oid[:2] / oid[2:4] / oid
            require(candidate.stat().st_size == size, "canonical LFS size mismatch")
            raw = candidate.read_bytes()
            require(len(raw) == size and sha(raw) == oid, "canonical LFS digest mismatch")
            digest = oid
        else:
            digest = sha(raw)
        inputs[path] = {"git_blob": blob, "bytes": len(raw), "sha256": digest}
        # LFS data is a verified immutable Git input, not a downloaded producer packet.
        values[path] = json.loads(raw)
    release = values["manifest.json"]
    candidates = [item for item in release["artifacts"] if item["path"] == REGISTRY]
    require(release["source_registry"] == REGISTRY and len(candidates) == 1 and all(
            candidates[0][key] == inputs[REGISTRY][key] for key in ("bytes", "sha256")),
            "canonical registry disagrees with producer release manifest")
    require(values[MANIFEST]["source_snapshot"]["sha256"] == inputs[REGISTRY]["sha256"],
            "operation manifest disagrees with canonical registry")
    return inputs, values


def prepare_plans(values, inputs, seeds):
    generator = trusted_generator()
    selected = {seed: [generator["select"](values[QUEUE], rotation_seed=seed, shard_index=index,
                                          shard_count=SHARDS, batch_size=SIZE) for index in range(SHARDS)]
                for seed in seeds}
    wanted = {row["identity_key"] for shards in selected.values() for rows, _ in shards for row in rows}
    manifest_index = operation_manifest_index(values[MANIFEST])
    contracts = defaultdict(list)
    for dataset in values[REGISTRY]:
        require(isinstance(dataset, dict) and isinstance(dataset.get("operations"), list), "invalid registry entry")
        dataset_id = str(dataset.get("id") or "")
        for index, operation in enumerate(dataset["operations"]):
            require(isinstance(operation, dict), "invalid registry operation")
            key = upstream_operation_key(operation) or ""
            name = operation.get("name")
            name = name if isinstance(name, str) else ""
            # Exact operation_contract identity formula. Filtering before hashing
            # skips only contracts that cannot participate in any selected plan.
            identity = f"data_go_kr:{dataset_id}:{key or name or index}"
            if identity not in wanted:
                continue
            source = operation.get("source")
            system = str(source.get("system") or "data.go.kr") if isinstance(source, dict) else "data.go.kr"
            matches = manifest_index.get((dataset_id, system, key), [])
            contract = operation_contract(dataset, operation, index, matches[0] if len(matches) == 1 else None)
            require(contract["identity_key"] == identity, "operation identity replay mismatch")
            contracts[identity].append((contract, len(matches) == 1))
    snapshot = {"source_sha256": inputs[REGISTRY]["sha256"], "operation_manifest_sha256": inputs[MANIFEST]["sha256"]}
    for seed, shards in selected.items():
        plans = []
        for rows, selection in shards:
            operations = []
            for row in rows:
                matches = contracts[row["identity_key"]]
                require(len(matches) == 1 and matches[0][1] and matches[0][0]["contract_complete"],
                        "missing, ambiguous or incomplete plan operation")
                item = {key: row.get(key) for key in ("identity_key", "dataset_id", "operation", "operation_seq", "classification", "priority")}
                item["contract_binding"] = make_contract_binding(matches[0][0], source_snapshot_sha256=snapshot["source_sha256"],
                                                                 operation_manifest_sha256=snapshot["operation_manifest_sha256"],
                                                                 identity_key=row["identity_key"])
                operations.append(item)
            plan = {"schema_version": "datapan.runtime-freshness-batch.v1", "generated_at": values[QUEUE]["generated_at"],
                    "queue": QUEUE, "registry": REGISTRY, "registry_snapshot": snapshot, "selection": selection,
                    "operations": operations}
            schema_check(BATCH_SCHEMA, plan)
            plans.append(plan)
        yield seed, plans


def prove_plans(run_id, plans, by_plan):
    require(len(plans) == SHARDS, "expected eight replayed shards")
    refs = []
    for index, plan in enumerate(plans):
        ref = file_ref(shard_path(run_id, index, "batch-plan.json"), encode(plan))
        rows = by_plan.get(ref["sha256"], {})
        require(len(rows) == SIZE and set(rows) == {op["identity_key"] for op in plan["operations"]},
                f"shard {index} plan digest or exact operation membership mismatch")
        for operation in plan["operations"]:
            row = rows[operation["identity_key"]]
            require((row["dataset_id"], row["operation"]) == (operation["dataset_id"], operation["operation"])
                    and row["contract_binding"] == bind_result_to_plan(operation["contract_binding"], run_id=run_id,
                                                                        plan_sha256=ref["sha256"]),
                    f"shard {index} exact operation binding mismatch")
        refs.append(ref)
    return refs


def read_packet(evidence_root, run_id):
    path = evidence_root / run_id
    with (path / "meta").open("rb") as stream:
        metadata = stream.read(513)
    with (path / "receipt.zip").open("rb") as stream:
        archive = stream.read(MAX_FILE + 1)
    return metadata, archive


def historical_pins(path):
    pins = load(path.read_bytes())
    require(isinstance(pins, list) and len(pins) == 28 and all(isinstance(p, dict) and type(p.get("id")) is int for p in pins),
            "expected 28 trusted GitHub success pins")
    admitted = {Path(line).stem for line in git("ls-tree", "-r", "--name-only", BASE, "reports/runtime-freshness-import-admissions").decode().splitlines()}
    selection = {str(pin["id"]): pin for pin in pins if str(pin["id"]) not in admitted}
    require(len({pin["id"] for pin in pins}) == 28 and len(selection) == 21 and
            min(map(int, selection)) == FIRST and max(map(int, selection)) == LAST, "wrong historical run set")
    for pin in selection.values():
        producer(pin)
    require(len({pin["run_number"] for pin in selection.values()}) == 21, "duplicate run number")
    return selection


def replay(args):
    groups = defaultdict(list)
    errors = 0
    for run_id, pin in historical_pins(args.pins).items():
        try:
            code, objects = source_objects(pin["head_sha"])
            groups[tuple(objects.items())].append((run_id, pin, code))
        except (ValueError, subprocess.CalledProcessError):
            print(f"{run_id}: 미검증 (pinned Git objects or code unavailable)", file=sys.stderr)
            errors += 1
    for objects, runs in groups.items():
        try:
            inputs, values = read_inputs(dict(objects), args.lfs_objects)
            plans_by_seed = dict(prepare_plans(values, inputs, [pin["run_number"] for _, pin, _ in runs]))
            del values
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
            for run_id, _, _ in runs:
                print(f"{run_id}: 미검증 (source/replay {type(exc).__name__})", file=sys.stderr)
            errors += len(runs)
            continue
        for run_id, pin, code in runs:
            try:
                metadata, zip_bytes = read_packet(args.evidence, run_id)
                identity, artifact, _, receipt, by_plan = evidence(pin, metadata, zip_bytes)
                refs = prove_plans(run_id, plans_by_seed[pin["run_number"]], by_plan)
                record, _ = make_record(identity, artifact, receipt, {"code": code, "inputs": inputs}, refs, by_plan)
                raw = encode(record, sort_keys=True)
                validate_reproof(raw, trusted_record_sha256=sha(raw), trusted_pin=pin,
                                 artifact_metadata=metadata, artifact_zip=zip_bytes)
                (args.output_dir / f"{run_id}.json").write_bytes(raw)
                print(f"{run_id}: re-proven ({TOTAL} exact rows, {SHARDS} plans)", flush=True)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"{run_id}: 미검증 ({type(exc).__name__})", file=sys.stderr)
                errors += 1
    print(f"{21 - errors}/21 re-proven; {errors}/21 미검증", flush=True)
    return bool(errors)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("replay", "validate"):
        process = sub.add_parser(command)
        process.add_argument("--pins", type=Path, required=True)
        process.add_argument("--evidence", type=Path, required=True)
        process.add_argument("--output-dir", type=Path, required=True, help="New directory; never overwrite evidence")
    sub.choices["replay"].add_argument("--lfs-objects", type=Path, required=True)
    sub.choices["validate"].add_argument("--record", type=Path, required=True)
    sub.choices["validate"].add_argument("--record-sha256", required=True)
    args = parser.parse_args()
    try:
        args.output_dir.mkdir()
        if args.command == "replay":
            return replay(args)
        run_id = args.record.stem
        pin = historical_pins(args.pins).get(run_id)
        require(pin is not None, "run is not in the unadmitted historical set")
        metadata, zip_bytes = read_packet(args.evidence, run_id)
        report, derived = validate_reproof(args.record.read_bytes(), trusted_record_sha256=args.record_sha256,
                                          trusted_pin=pin, artifact_metadata=metadata, artifact_zip=zip_bytes)
        (args.output_dir / "verification.json").write_bytes(report)
        (args.output_dir / "run-receipt.reproved.json").write_bytes(derived)
        print(f"{run_id}: validated re-proven receipt (not admitted)")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        print(f"미검증: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
