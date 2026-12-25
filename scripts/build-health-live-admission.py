#!/usr/bin/env python3
"""Wrap an independently identified, immutable Health #141 export offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import release_admission_receipts as admission

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "StatPan/datapan-health"
MANIFEST = "manifest.json"
SOURCE = "data/data-go-kr.registry.json"
POLICY = "policy/release-receipt-admission.json"
PLAN = "reports/health-runtime-observation-plan.v1.json"
SELECTION = "policy/health-runtime-observation-selection.json"
SCHEMA = "schemas/datapan.release-receipt-admission.v1.schema.json"
PLAN_SCHEMA = "schemas/datapan.health-runtime-observation-plan.v1.schema.json"
REDACTION = dict.fromkeys((
    "secret_values_removed", "secret_hashes_removed", "authorization_headers_removed",
    "credential_bearing_urls_removed", "raw_provider_text_removed", "raw_provider_urls_removed",
    "response_bodies_removed", "response_rows_removed", "user_identity_removed",
), True)
SHARD_COUNT = 8
MEMBER_IDENTITY = ("dataset_id", "operation_name", "operation_id")
TIMEOUT_MS = 10_000
FRESHNESS = 600
HEALTH_LIMIT = 64 * 1024
STATIC_LIMIT = 1024 * 1024
TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", re.ASCII)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


@contextmanager
def regular_file(root: Path, relative: str):
    """Walk fixed contract paths by descriptor, rejecting aliasing and special files."""
    parts = relative.split("/")
    require(all(part not in {"", ".", ".."} for part in parts), "unsafe artifact path")
    flags = os.O_NOFOLLOW | os.O_RDONLY
    try:
        directory = os.open(root, flags | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            with os.fdopen(os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory), "rb") as handle:
                info = os.fstat(handle.fileno())
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                        f"{relative}: expected a regular single-link file")
                yield handle, info
        finally:
            os.close(directory)
    except OSError:
        raise ValueError(f"{relative}: cannot read a regular file inside the given root") from None


def read_bytes(root: Path, relative: str, limit: int = STATIC_LIMIT) -> bytes:
    with regular_file(root, relative) as (handle, info):
        require(info.st_size <= limit, f"{relative}: file exceeds size bound")
        raw = handle.read(limit + 1)
    require(len(raw) <= limit, f"{relative}: file exceeds size bound")
    return raw


def json_object(raw: bytes, label: str) -> dict:
    def unique_pairs(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), f"{label}: duplicate JSON key")
        return result

    def reject_constant(_value):
        raise ValueError(f"{label}: non-JSON numeric constant")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError(f"{label}: invalid UTF-8 JSON object") from None
    return admission.as_dict(value, label)


def exact_time(value: object, label: str) -> Decimal:
    # Health uses Go's RFC3339Nano. Do not truncate fractions at the 600s boundary.
    match = TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f"{label}: expected RFC3339 timestamp with at most nine fractional digits")
    whole, fraction, offset = match.groups()
    if offset != "Z" and (int(offset[1:3]) > 23 or int(offset[4:]) > 59):
        raise ValueError(f"{label}: invalid RFC3339 offset")
    parsed = admission.parse_time(whole + offset, label)
    return Decimal(int(parsed.timestamp())) + Decimal("0." + (fraction or "0"))


def validate_execution(value: object, label: str) -> dict:
    execution = admission.as_dict(value, label)
    require(execution.keys() == {"request_budget", "timeout_ceiling_ms", "safe_parameters"}
            and type(execution["request_budget"]) is int and execution["request_budget"] == 1
            and type(execution["timeout_ceiling_ms"]) is int and execution["timeout_ceiling_ms"] == TIMEOUT_MS,
            f"{label}: invalid execution bounds")
    parameters = admission.as_list(execution["safe_parameters"], f"{label} safe parameters")
    require(len(parameters) == 2, f"{label}: expected two safe parameters")
    for value in parameters:
        parameter = admission.as_dict(value, f"{label} safe parameter")
        require(parameter.keys() == {"name", "strategy", "minimum", "maximum"}
                and all(type(parameter[key]) is str for key in ("name", "strategy"))
                and all(type(parameter[key]) is int for key in ("minimum", "maximum")),
                f"{label}: invalid safe parameter")
    return execution


def candidate_bindings(root: Path) -> tuple[dict, dict, dict, list[str]]:
    manifest_bytes = read_bytes(root, MANIFEST)
    manifest = json_object(manifest_bytes, "candidate manifest")
    entries = admission.as_list(manifest.get("artifacts"), "manifest.artifacts")
    require(manifest.get("schema_version") == "datapan.release-manifest.v1"
            and manifest.get("source_registry") == SOURCE
            and type(manifest.get("artifact_count")) is int and manifest["artifact_count"] == len(entries),
            "invalid candidate manifest")
    artifacts = {}
    for item in entries:
        entry = admission.as_dict(item, "manifest artifact")
        path = entry.get("path")
        require(isinstance(path, str) and bool(path) and path not in artifacts, "invalid candidate manifest artifact path")
        artifacts[path] = entry

    source_entry = artifacts.get(SOURCE, {})
    with regular_file(root, SOURCE) as (handle, info):
        require(source_entry.get("kind") == "registry" and type(source_entry.get("bytes")) is int
                and info.st_size == source_entry["bytes"] > 0, "candidate source size or kind does not match manifest")
        require(not handle.read(160).startswith((b"version https://huggingface.co/datasets/StatPan/datapan-registry/spec/v1", b"version https://git-lfs.github.com/spec/v1")),
                "candidate source is an LFS pointer, not the payload")
        handle.seek(0)
        source_sha = hashlib.file_digest(handle, "sha256").hexdigest()
    require(source_entry.get("sha256") == source_sha, "candidate source digest does not match manifest")

    policy_bytes = read_bytes(root, POLICY)
    policy = json_object(policy_bytes, "candidate admission policy")
    require(policy.get("schema_version") == "datapan.release-receipt-admission-policy.v1"
            and policy.get("receipt_schema") == SCHEMA, "invalid candidate admission policy")
    plan_bytes = read_bytes(root, PLAN)
    plan_sha = digest(plan_bytes)
    plan_entry = artifacts.get(PLAN, {})
    require(plan_entry.get("sha256") == plan_sha and type(plan_entry.get("bytes")) is int
            and plan_entry["bytes"] == len(plan_bytes), "candidate plan bytes do not match manifest")
    plan = json_object(plan_bytes, "candidate plan")
    admission.validate_schema(plan, admission.load_json(ROOT / PLAN_SCHEMA), "candidate plan")
    projection = admission.health_plan_manifest_binding(manifest)
    require(plan["manifest_binding"]["sha256"] == projection
            and plan["source_registry"] == {"path": SOURCE, "sha256": source_sha},
            "candidate plan does not bind manifest and source")
    selection_bytes = read_bytes(root, SELECTION)
    selection = json_object(selection_bytes, "candidate selection policy")
    require(plan["selection_policy"]["sha256"] == digest(selection_bytes)
            and plan["selection_policy"]["selection_id"] == selection.get("selection_id")
            == "data-go-kr-gateway-eight-shard-v1", "candidate plan does not bind selection policy")

    selected_members = admission.as_list(selection.get("members"), "candidate selection policy members")
    require(len(selected_members) == SHARD_COUNT, "candidate selection policy must contain eight members")
    selected_execution = validate_execution(selection.get("execution"), "candidate selection policy execution")
    require(all(type(plan["summary"][key]) is int for key in ("shards", "members")),
            "candidate plan has invalid static shard summary")

    memberships = []
    operations = set()
    for index, (shard, selected) in enumerate(zip(plan["shards"], selected_members, strict=True)):
        member = shard["members"][0]
        membership = digest(json.dumps(shard["members"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
        require(type(shard["index"]) is int and shard["index"] == index
                and type(shard["operation_count"]) is int and shard["membership_digest"] == membership
                and member["operation_id"] not in operations, "candidate plan has invalid static shard membership")
        selected = admission.as_dict(selected, "candidate selection policy member")
        require(selected.keys() == set(MEMBER_IDENTITY)
                and all(type(selected[key]) is str and selected[key] == member[key] for key in MEMBER_IDENTITY),
                "candidate plan member does not match the ordered selection policy")
        require(validate_execution(member["execution"], "candidate plan member execution") == selected_execution,
                "candidate plan member execution does not match the selection policy")
        memberships.append(membership)
        operations.add(member["operation_id"])
    registry = {
        "manifest_path": (root / MANIFEST).as_posix(), "manifest_sha256": digest(manifest_bytes),
        "source_path": SOURCE, "source_sha256": source_sha,
        "policy_path": (root / POLICY).as_posix(), "policy_sha256": digest(policy_bytes),
    }
    execution_plan = {"path": PLAN, "sha256": plan_sha, "manifest_binding_sha256": projection}
    return registry, execution_plan, policy, memberships


def verify_run(aggregate: dict, *, revision: str, run_id: str, registry: dict,
               candidate_revision: str, admitted_at: Decimal) -> dict:
    require(aggregate.keys() == {"schema_version", "producer", "registry", "run", "shards", "aggregate", "redaction"}
            and aggregate["schema_version"] == "datapan.health-bounded-observation-run.v1",
            "unexpected Health live export shape")
    require(aggregate["producer"] == {"repository": REPOSITORY, "revision": revision},
            "Health producer does not match independently expected revision")
    require(aggregate["registry"] == {"source_revision": candidate_revision, **{
        key: registry[key] for key in ("source_sha256", "manifest_sha256", "policy_sha256")
    }}, "Health aggregate does not bind the trusted candidate")
    run = admission.as_dict(aggregate["run"], "Health run")
    bounds = {"shard_count": SHARD_COUNT, "batch_size": 1, "max_parallel": 1, "timeout_ms": TIMEOUT_MS}
    require(run.keys() == {"run_id", "started_at", "completed_at", *bounds} and run["run_id"] == run_id
            and all(type(run[k]) is int and run[k] == v for k, v in bounds.items()),
            "Health run identity or execution bounds do not match the dedicated producer")
    started = exact_time(run["started_at"], "Health run start")
    completed = exact_time(run["completed_at"], "Health run completion")
    require(0 <= completed - started <= SHARD_COUNT * TIMEOUT_MS // 1000,
            "Health run timestamps violate the bounded run duration")
    require(0 <= admitted_at - completed <= FRESHNESS, "Health run completion is stale or in the future")
    summary = admission.as_dict(aggregate["aggregate"], "Health aggregate summary")
    require(summary.keys() == {"terminal_state", "completeness", "timed_out"}
            and summary["terminal_state"] == "verified" and summary["completeness"] == "complete"
            and summary["timed_out"] is False, "Health run is not complete and verified")
    require_redaction(aggregate["redaction"])
    return run


def require_redaction(value: object) -> None:
    flags = admission.as_dict(value, "Health redaction")
    require(flags.keys() == REDACTION.keys() and all(flag is True for flag in flags.values()),
            "Health redaction declarations are missing or invalid")


def verify_shards(shards: list, *, root: Path, run: dict, registry: dict, policy: dict,
                  memberships: list[str], admitted_at: Decimal) -> None:
    required = {
        "index", "shard_digest", "scope", "manifest_sha256", "policy_sha256", "terminal_state", "completed",
        "receipt_available", "receipt_path", "receipt_sha256", "observed_at", "redaction",
    }
    started = exact_time(run["started_at"], "Health run start")
    completed = exact_time(run["completed_at"], "Health run completion")
    seen = set()
    require(len(shards) == SHARD_COUNT, "Health export must map all eight shards")
    for value in shards:
        shard = admission.as_dict(value, "Health shard mapping")
        require(required <= shard.keys() <= required | {"timed_out"}, "invalid Health shard mapping shape")
        index = shard["index"]
        require(type(index) is int and 0 <= index < SHARD_COUNT and index not in seen,
                "Health shard indexes must cover 0 through 7 exactly once")
        seen.add(index)
        path = f"shards/{index}/receipt.json"
        require(shard["receipt_path"] == path and shard["shard_digest"] == memberships[index]
                and shard["scope"] == admission.RUNTIME_SCOPE
                and all(shard[key] == registry[key] for key in ("manifest_sha256", "policy_sha256")),
                "Health shard path, membership, or Registry binding does not match")
        require(shard["receipt_available"] is True and shard["completed"] is True
                and shard.get("timed_out", False) is False and shard["terminal_state"] == "verified",
                "Health shard is not complete and verified")
        require_redaction(shard["redaction"])
        observed = exact_time(shard["observed_at"], "Health shard observation")
        require(started <= observed <= completed and 0 <= admitted_at - observed <= FRESHNESS,
                "Health shard observation is stale, future, or outside the run")
        raw = read_bytes(root, path, HEALTH_LIMIT)
        require(digest(raw) == shard["receipt_sha256"], "Health shard digest does not match raw bytes")
        # Health's exporter requires this exact Go JSON representation and LF.
        expected = {
            "schema_version": "datapan.health-bounded-observation-shard.v1", "shard_index": index,
            "terminal_state": shard["terminal_state"], "redaction": "complete",
        }
        canonical = (json.dumps(expected, separators=(",", ":")) + "\n").encode()
        require(raw == canonical, "Health shard bytes do not declare the mapped verified, redacted result")
        admission.scan_redaction(json_object(raw, "Health shard"), policy, "Health shard")


def build_envelope(*, candidate_root: Path, health_root: Path, candidate_revision: str,
                   producer_revision: str, run_id: str, aggregate_sha256: str, admission_time: str) -> dict:
    require(all(re.fullmatch(r"[0-9a-f]{40}", rev) for rev in (candidate_revision, producer_revision)),
            "expected Registry and Health revisions must be full lowercase commit IDs")
    require(re.fullmatch(r"health-run-gha-[1-9][0-9]{1,57}-1", run_id) is not None,
            "expected Health run ID must use the dedicated first-attempt workflow format")
    require(re.fullmatch(r"[0-9a-f]{64}", aggregate_sha256) is not None, "expected aggregate SHA-256 is required")
    admitted_at = exact_time(admission_time, "admission time")
    # Preserve the caller’s candidate path spelling: both pre-publication
    # envelopes must match the same --manifest and --policy arguments.
    path = f"runs/{run_id}.json"
    raw = read_bytes(health_root, path, HEALTH_LIMIT)
    require(digest(raw) == aggregate_sha256, "Health aggregate digest does not match independently expected digest")
    aggregate = json_object(raw, "Health aggregate")
    registry, execution_plan, policy, memberships = candidate_bindings(candidate_root)
    run = verify_run(aggregate, revision=producer_revision, run_id=run_id, registry=registry,
                     candidate_revision=candidate_revision, admitted_at=admitted_at)
    verify_shards(admission.as_list(aggregate["shards"], "Health shards"), root=health_root, run=run,
                  registry=registry, policy=policy, memberships=memberships, admitted_at=admitted_at)
    # Scan only after checking the entire untrusted shape, so policy diagnostics
    # cannot echo arbitrary property names from an artifact.
    admission.scan_redaction(aggregate, policy, "Health aggregate")
    contract = policy["producer_contracts"][admission.LIVE_KIND]
    state = aggregate["aggregate"]["terminal_state"]
    envelope = {
        "schema_version": admission.SCHEMA_VERSION,
        "receipt_kind": admission.LIVE_KIND,
        "generated_at": run["completed_at"],
        "producer": {**aggregate["producer"], "receipt_path": path, "aggregate_path": path,
                     "receipt_sha256": aggregate_sha256, "aggregate_sha256": aggregate_sha256},
        "registry": registry,
        "scope": {key: contract[key] for key in ("provider", "subject")},
        "outcome": state,
        "live_execution": {
            "run_id": run["run_id"], "shard_count": run["shard_count"], "batch_size": run["batch_size"],
            "max_parallelism": run["max_parallel"], "per_operation_timeout_seconds": run["timeout_ms"] // 1000,
            "terminal_state": state,
        },
        "execution_plan": execution_plan,
        "redaction": {
            "secret_values_present": not aggregate["redaction"]["secret_values_removed"],
            "secret_hashes_present": not aggregate["redaction"]["secret_hashes_removed"],
            "request_urls_present": not (aggregate["redaction"]["credential_bearing_urls_removed"]
                                         and aggregate["redaction"]["raw_provider_urls_removed"]),
            "response_bodies_present": not aggregate["redaction"]["response_bodies_removed"],
            "forbidden_fields_checked": policy["redaction"]["forbidden_field_names"],
        },
    }
    envelope["receipt_digest"] = admission.canonical_digest(envelope)
    admission.validate_receipt(
        envelope, schema=admission.load_json(ROOT / SCHEMA), policy=policy, policy_path=candidate_root / POLICY,
        manifest_path=candidate_root / MANIFEST, manifest_sha256=registry["manifest_sha256"],
        source_sha256=registry["source_sha256"], artifact_roots={REPOSITORY: health_root},
        admitted_at=admission.parse_time(admission_time, "admission time"), label="Health live envelope",
    )
    return envelope


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-root", required=True, type=Path)
    parser.add_argument("--health-root", required=True, type=Path)
    parser.add_argument("--candidate-revision", required=True)
    parser.add_argument("--producer-revision", required=True)
    parser.add_argument("--run-id", required=True, help="independently verified Health run ID including attempt")
    parser.add_argument("--aggregate-sha256", required=True, help="independently obtained Health export digest")
    parser.add_argument("--admission-time", required=True, help="caller-owned RFC3339 clock")
    try:
        envelope = build_envelope(**vars(parser.parse_args()))
    except ValueError as exc:
        print(f"FAIL Health live envelope: {exc}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, OverflowError, RecursionError, re.error):
        print("FAIL Health live envelope: unreadable input or invalid contract", file=sys.stderr)
        return 1
    print(json.dumps(envelope, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
