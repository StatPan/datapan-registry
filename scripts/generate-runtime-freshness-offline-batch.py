#!/usr/bin/env python3
"""Generate or independently check a local dataset-first freshness preview. Never calls a provider."""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
from collections import Counter

import jsonschema

from runtime_evidence_projection import digest, upstream_operation_key
from runtime_freshness_offline_selector import (
    build_dataset_first_ring,
    load_offline_snapshot,
    select_dataset_first_offline,
)


ROOT = pathlib.Path(__file__).resolve().parents[1]
PLAN_SCHEMA = ROOT / "schemas/datapan.runtime-freshness-batch.v1.schema.json"
PROJECTION_FIELDS = ("identity_key", "dataset_id", "operation", "operation_seq", "classification", "priority", "contract_binding")


def render(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build(queue_path, registry_path, manifest_path, *, rotation_seed, shard_index, shard_count, batch_size):
    inputs = load_offline_snapshot(queue_path, registry_path, manifest_path)
    ring = build_dataset_first_ring(inputs)
    # #980 maps reports by (dataset_id, operation), not immutable operation ID.
    # Ambiguity anywhere in the shared cohort must not vary between shard workers.
    mappings = Counter((row["dataset_id"], row["operation"]) for row in ring)
    if any(count > 1 for count in mappings.values()):
        raise ValueError("ambiguous (dataset_id, operation) in offline cohort")
    selected = select_dataset_first_offline(
        ring, rotation_seed=rotation_seed, shard_index=shard_index,
        shard_count=shard_count, batch_size=batch_size,
    )
    wanted = {(row["dataset_id"], row["operation_seq"]) for row in selected}
    selected_registry = []
    for dataset in inputs.registry:
        operations = [op for op in dataset["operations"] if (str(dataset["id"]), upstream_operation_key(op)) in wanted]
        if operations:
            selected_registry.append({**dataset, "operations": operations})
    if sum(len(dataset["operations"]) for dataset in selected_registry) != len(wanted) or len(wanted) != batch_size:
        raise ValueError("offline registry coverage does not exactly match the shard plan")

    offset = ((rotation_seed * shard_count + shard_index) * batch_size) % len(ring)
    selection = {
        "rotation_seed": rotation_seed, "shard_index": shard_index, "shard_count": shard_count,
        "batch_size": batch_size, "eligible_operations": len(ring), "offset": offset,
        "selected_operations": len(selected), "wrapped": offset + batch_size > len(ring),
    }
    plan = {
        "schema_version": "datapan.runtime-freshness-batch.v1",
        "generated_at": inputs.queue["generated_at"],
        "queue": queue_path.as_posix(), "registry": registry_path.as_posix(),
        "registry_snapshot": {"source_sha256": inputs.registry_sha256, "operation_manifest_sha256": inputs.manifest_sha256},
        "selection": selection,
        "operations": [{key: row[key] for key in PROJECTION_FIELDS} for row in selected],
    }
    validator = jsonschema.Draft202012Validator(json.loads(PLAN_SCHEMA.read_bytes()), format_checker=jsonschema.FormatChecker())
    validator.validate(plan)
    registry_bytes, plan_bytes = render(selected_registry), render(plan)
    receipt = {
        "schema_version": "datapan.runtime-freshness-offline-selector-receipt.v1",
        "selector": "dataset-first-callable.v1",
        "execution_authorized": False,
        "offset_basis": "ordered_eligible_cohort",
        "cohort_sha256": digest([row["identity_key"] for row in ring]),
        "inputs": {
            "queue_sha256": inputs.queue_sha256, "registry_sha256": inputs.registry_sha256,
            "operation_manifest_sha256": inputs.manifest_sha256,
        },
        "selection": selection,
        "outputs": {
            "batch_plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
            "batch_registry_sha256": hashlib.sha256(registry_bytes).hexdigest(),
        },
    }
    return {"registry.json": registry_bytes, "batch-plan.json": plan_bytes, "selector-receipt.json": render(receipt)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("generate", "check"), help="check replays inputs and validates all outputs without writing")
    parser.add_argument("--queue", required=True, type=pathlib.Path)
    parser.add_argument("--registry", required=True, type=pathlib.Path)
    parser.add_argument("--operation-manifest", required=True, type=pathlib.Path)
    parser.add_argument("--output-dir", required=True, type=pathlib.Path)
    parser.add_argument("--rotation-seed", required=True, type=int)
    parser.add_argument("--shard-index", required=True, type=int)
    parser.add_argument("--shard-count", required=True, type=int)
    parser.add_argument("--batch-size", required=True, type=int)
    args = parser.parse_args()
    try:
        artifacts = build(
            args.queue, args.registry, args.operation_manifest, rotation_seed=args.rotation_seed,
            shard_index=args.shard_index, shard_count=args.shard_count, batch_size=args.batch_size,
        )
        if args.mode == "check":
            for name in ("selector-receipt.json", "batch-plan.json", "registry.json"):
                path = args.output_dir / name
                if not path.is_file() or path.read_bytes() != artifacts[name]:
                    raise ValueError(f"missing or changed offline artifact: {name}")
        else:
            # Never overwrite inputs, symlinks or previous preview artifacts.
            args.output_dir.mkdir(parents=True, exist_ok=False)
            for name, content in artifacts.items():
                (args.output_dir / name).write_bytes(content)
        print(json.dumps({"mode": args.mode, "selected_operations": args.batch_size, "execution_authorized": False}))
        return 0
    except (OSError, ValueError, TypeError, KeyError, jsonschema.ValidationError) as exc:
        print(f"FAIL offline runtime freshness batch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
