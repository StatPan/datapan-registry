#!/usr/bin/env python3
"""Reconcile coverage.json evidence_operation_percent against the current registry.

Append-only verification logs can contain repeated rows for the same operation
as well as historical operations that have since been removed from the registry.
This script computes `evidence.evidence_operation_percent` from the unique
intersection of `(dataset_id, operation)` pairs present in both the current
registry snapshot and `latest-verification.json`, capped at `100.0`, while
preserving all raw counts verbatim.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import pathlib
import sys
import tempfile
from typing import Any

import jsonschema


DEFAULT_COVERAGE = pathlib.Path("reports/coverage.json")
DEFAULT_REGISTRY = pathlib.Path("data/data-go-kr.registry.json")
DEFAULT_VERIFICATION = pathlib.Path("reports/latest-verification.json")
DEFAULT_SCHEMA = pathlib.Path("schemas/datapan.coverage.v1.schema.json")
POINTER_PREFIXES = (b"version https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1", b"version https://git-lfs.github.com/spec/v1")


def load_json_object(path: pathlib.Path, *, label: str) -> dict[str, Any]:
    raw = path.read_bytes()
    if raw.startswith(POINTER_PREFIXES):
        raise ValueError(f"{label} is an unmaterialized Git LFS pointer: {path}")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object: {path}")
    return data


def load_registry_operations(path: pathlib.Path) -> set[tuple[str, str]]:
    raw = path.read_bytes()
    if raw.startswith(POINTER_PREFIXES):
        raise ValueError(f"registry is an unmaterialized Git LFS pointer: {path}")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"registry must be a JSON array: {path}")
    ops: set[tuple[str, str]] = set()
    for dataset in data:
        if not isinstance(dataset, dict):
            continue
        dataset_id = dataset.get("id")
        if dataset_id is None or dataset_id == "":
            continue
        dataset_id_str = str(dataset_id)
        operations = dataset.get("operations")
        if not isinstance(operations, list):
            continue
        for operation in operations:
            if not isinstance(operation, dict):
                continue
            name = operation.get("name")
            if isinstance(name, str) and name:
                ops.add((dataset_id_str, name))
    return ops


def load_evidenced_operations(verification: dict[str, Any]) -> set[tuple[str, str]]:
    results = verification.get("results")
    if not isinstance(results, list):
        raise ValueError("verification results must be a JSON array")
    ops: set[tuple[str, str]] = set()
    for row in results:
        if not isinstance(row, dict):
            continue
        dataset_id = row.get("dataset_id")
        operation = row.get("operation")
        if dataset_id is None or dataset_id == "" or not isinstance(operation, str) or not operation:
            continue
        ops.add((str(dataset_id), operation))
    return ops


def compute_evidence_percent(matched_ops: int, total_operations: int) -> float:
    if total_operations <= 0:
        return 0.0
    pct = min(100.0, round((matched_ops / total_operations) * 100.0, 1))
    return 0.0 if pct == 0 else pct


def reconcile(
    coverage: dict[str, Any],
    registry_ops: set[tuple[str, str]],
    evidenced_ops: set[tuple[str, str]],
    schema: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    updated = copy.deepcopy(coverage)
    summary = updated.get("summary")
    evidence = updated.get("evidence")
    goals = updated.get("goals")
    if not isinstance(summary, dict) or not isinstance(evidence, dict) or not isinstance(goals, dict):
        raise ValueError("coverage report must contain summary, evidence, and goals objects")

    operations = summary.get("operations")
    if isinstance(operations, bool) or not isinstance(operations, int) or operations < 0:
        raise ValueError("coverage summary.operations must be a non-negative integer")

    target = goals.get("evidence_operation_percent_target")
    if isinstance(target, bool) or not isinstance(target, (int, float)):
        raise ValueError("coverage goals.evidence_operation_percent_target must be numeric")

    matched = len(registry_ops & evidenced_ops)
    pct = compute_evidence_percent(matched, operations)
    previous_pct = evidence.get("evidence_operation_percent")

    evidence["evidence_operation_percent"] = pct
    goals["evidence_operation_percent_met"] = pct >= target

    jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(updated)

    metrics = {
        "operations": operations,
        "registry_unique_operations": len(registry_ops),
        "verification_unique_operations": len(evidenced_ops),
        "matched_operations": matched,
        "previous_evidence_operation_percent": previous_pct,
        "evidence_operation_percent": pct,
        "evidence_operation_percent_met": goals["evidence_operation_percent_met"],
    }
    return updated, metrics


def render(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def atomic_write(path: pathlib.Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coverage", type=pathlib.Path, default=DEFAULT_COVERAGE)
    parser.add_argument("--registry", type=pathlib.Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--verification", type=pathlib.Path, default=DEFAULT_VERIFICATION)
    parser.add_argument("--schema", type=pathlib.Path, default=DEFAULT_SCHEMA)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()

    try:
        coverage = load_json_object(args.coverage, label="coverage")
        registry_ops = load_registry_operations(args.registry)
        verification = load_json_object(args.verification, label="verification")
        evidenced_ops = load_evidenced_operations(verification)
        schema = load_json_object(args.schema, label="schema")

        updated, metrics = reconcile(coverage, registry_ops, evidenced_ops, schema)
        expected_bytes = render(updated)
        if args.check:
            actual_bytes = args.coverage.read_bytes()
            if actual_bytes != expected_bytes:
                raise ValueError(
                    f"{args.coverage} is out of date "
                    f"(current={metrics['previous_evidence_operation_percent']}, "
                    f"expected={metrics['evidence_operation_percent']}, "
                    f"matched={metrics['matched_operations']}/{metrics['operations']})"
                )
            print(json.dumps({"status": "ok", **metrics}, ensure_ascii=False, sort_keys=True))
            return 0

        atomic_write(args.coverage, expected_bytes)
        print(json.dumps({"status": "written", **metrics}, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL reconcile coverage evidence percent: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
