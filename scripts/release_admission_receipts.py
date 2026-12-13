"""Offline validation helpers for immutable Registry release-admission receipts."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import pathlib
import re
import stat
from collections import Counter
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import jsonschema

SCHEMA_VERSION = "datapan.release-receipt-admission.v1"
CATALOG_KIND = "catalog_observation"
DATA_RECEIPT_SCHEMA_VERSION = "datapan.catalog-observation-receipt.v1"
DATA_SUCCESS_OUTCOMES = ("no_change", "material_change")
DATA_MAX_AGE_SECONDS = 86_400
DATA_PROVIDER = "data_go_kr"
DATA_INPUT_FIELDS = {
    "previous_normalized_candidate_sha256", "current_normalized_candidate_sha256",
}
DATA_FINGERPRINT_FIELDS = (
    "title", "list_title", "organization_name", "department_name", "operation_name",
    "operation_url", "endpoint_url", "api_type", "data_format", "is_charged",
    "is_deleted", "register_status", "source_created_at", "source_updated_at",
)
DATA_DIFF_KINDS = ("new", "changed", "deleted", "unchanged")
DATA_SUMMARY_LIMIT = 100
SHA256 = re.compile(r"[a-f0-9]{64}")
RUNTIME_KIND = "runtime_freshness_shard"
LIVE_KIND = "health_live_observation"
LIVE_MAX_AGE_SECONDS = 600
RUNTIME_SCOPE = {"provider": "data_go_kr", "subject": "runtime_freshness_rotating_shard"}
HEALTH_REDACTION_FIELDS = {
    "secret_values_removed", "secret_hashes_removed", "authorization_headers_removed",
    "credential_bearing_urls_removed", "raw_provider_text_removed", "raw_provider_urls_removed",
    "response_bodies_removed", "response_rows_removed", "user_identity_removed",
}
HEALTH_PLAN_VERSION_DECISION = "reports/release-version-decision.json"


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON field")
    return value


def finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("nonfinite JSON number")
    return value


def parse_json(raw: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=unique_json_object,
            parse_float=finite_float, parse_constant=finite_float,
        )
    except (ValueError, RecursionError):
        raise ValueError(f"{label}: expected unambiguous UTF-8 JSON with finite numbers") from None
    return as_dict(value, label)


def load_json(path: pathlib.Path) -> dict[str, Any]:
    return parse_json(read_single_link_file(path.resolve(), path.as_posix()), path.as_posix())


def as_dict(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def as_list(value: object, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    return value


def file_digest(path: pathlib.Path) -> str:
    return hashlib.sha256(read_single_link_file(path.resolve(), "digest input")).hexdigest()


def read_single_link_file(path: pathlib.Path, label: str) -> bytes:
    # Check the descriptor actually read, not just the result of path resolution.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{label}: expected a regular file without hard links")
        return handle.read()


def rooted_file(root: pathlib.Path, raw_path: object, label: str) -> pathlib.Path:
    if not isinstance(raw_path, str):
        raise ValueError(f"{label} must be a string path")
    relative = PurePosixPath(raw_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"{label} escapes its root")
    resolved_root = root.resolve()
    candidate = (resolved_root / pathlib.Path(*relative.parts)).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"{label} escapes its root") from exc
    if not candidate.is_file():
        raise ValueError(f"{label} must be a regular file inside its root")
    return candidate


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")


def canonical_digest(receipt: dict[str, Any], digest_field: str = "receipt_digest") -> str:
    unsigned = {key: value for key, value in receipt.items() if key != digest_field}
    return hashlib.sha256(canonical_json(unsigned)).hexdigest()


def health_plan_manifest_binding(manifest: dict[str, Any]) -> str:
    """Canonical Health-plan binding shared by its generator and admission gate.

    The plan excludes its own mutable digest entry and the release-version
    decision, which is intentionally generated after the plan.  All other
    manifest facts remain part of the immutable execution-policy binding.
    """
    projection = copy.deepcopy(manifest)
    artifacts = as_list(projection.get("artifacts"), "manifest.artifacts")
    projection["artifacts"] = [item for item in artifacts if item.get("path") != HEALTH_PLAN_VERSION_DECISION]
    projection["artifact_count"] = len(projection["artifacts"])
    bound = [item for item in projection["artifacts"] if item.get("path") == "reports/health-runtime-observation-plan.v1.json"]
    if len(bound) != 1 or bound[0].get("kind") != "verification_plan" or bound[0].get("schema") != "https://schemas.datapan.dev/datapan.health-runtime-observation-plan.v1.schema.json":
        raise ValueError("Health execution plan manifest identity does not match")
    bound[0].pop("bytes", None)
    bound[0].pop("sha256", None)
    return hashlib.sha256(json.dumps(projection, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def parse_time(value: object, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} is not an RFC3339 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    return parsed.astimezone(timezone.utc)


FORMAT_CHECKER = jsonschema.FormatChecker()


@FORMAT_CHECKER.checks("date-time")
def is_rfc3339_datetime(value: object) -> bool:
    try:
        parse_time(value, "date-time")
    except ValueError:
        return False
    return True


def validate_schema(receipt: dict[str, Any], schema: dict[str, Any], label: str) -> None:
    errors = sorted(
        jsonschema.Draft202012Validator(schema, format_checker=FORMAT_CHECKER).iter_errors(receipt),
        key=lambda item: list(item.path),
    )
    if errors:
        # Never render an invalid value or unknown property name: receipts are an
        # untrusted boundary and diagnostics must not echo a secret or identity.
        rendered = "; ".join(
            f"{'.'.join(map(str, error.path)) or '<root>'}: schema validation {error.validator}"
            for error in errors
        )
        raise ValueError(f"{label}: {rendered}")


def scan_redaction(value: object, policy: dict[str, Any], label: str) -> None:
    redaction = as_dict(policy.get("redaction"), "policy.redaction")
    forbidden_keys = set(as_list(redaction.get("forbidden_field_names"), "policy.redaction.forbidden_field_names"))
    patterns = [re.compile(pattern, re.IGNORECASE) for pattern in as_list(redaction.get("forbidden_value_patterns"), "policy.redaction.forbidden_value_patterns")]
    if isinstance(value, dict):
        for key, child in value.items():
            if key in forbidden_keys:
                raise ValueError(f"{label}: forbidden secret-bearing field {key!r}")
            scan_redaction(child, policy, f"{label}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            scan_redaction(child, policy, f"{label}[{index}]")
    elif isinstance(value, str):
        for pattern in patterns:
            if pattern.search(value):
                raise ValueError(f"{label}: value matches forbidden secret pattern {pattern.pattern!r}")


def validate_manifest(manifest_path: pathlib.Path, *, check_artifacts: bool) -> tuple[dict[str, Any], str, str]:
    manifest = load_json(manifest_path)
    if manifest.get("schema_version") != "datapan.release-manifest.v1":
        raise ValueError("manifest.schema_version must be datapan.release-manifest.v1")
    source = manifest.get("source_registry")
    if not isinstance(source, str) or not source:
        raise ValueError("manifest.source_registry must be a non-empty path")
    artifacts = as_list(manifest.get("artifacts"), "manifest.artifacts")
    if manifest.get("artifact_count") != len(artifacts):
        raise ValueError("manifest.artifact_count must equal manifest.artifacts length")
    paths: set[str] = set()
    root = manifest_path.parent
    for index, raw_artifact in enumerate(artifacts):
        artifact = as_dict(raw_artifact, f"manifest.artifacts[{index}]")
        path = artifact.get("path")
        if not isinstance(path, str) or not path or path in paths:
            raise ValueError(f"manifest.artifacts[{index}].path must be unique and non-empty")
        paths.add(path)
        if check_artifacts:
            artifact_path = rooted_file(root, path, f"manifest.artifacts[{index}].path")
            if artifact.get("sha256") != file_digest(artifact_path):
                raise ValueError(f"manifest artifact digest mismatch: {path}")
    source_path = rooted_file(root, source, "manifest.source_registry")
    return manifest, file_digest(manifest_path), file_digest(source_path)


def producer_artifact_path(
    producer: dict[str, Any], artifact_roots: dict[str, pathlib.Path], field: str, label: str
) -> pathlib.Path:
    repository = producer.get("repository")
    root = artifact_roots.get(repository)
    if root is None:
        raise ValueError(f"{label}: producer artifact root is required for the authorized producer")
    raw_path = producer.get(field)
    if not isinstance(raw_path, str):
        raise ValueError(f"{label}: producer receipt path must be a string")
    relative = PurePosixPath(raw_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"{label}: producer artifact path escapes its artifact root")
    resolved_root = root.resolve()
    candidate = (resolved_root / pathlib.Path(*relative.parts)).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"{label}: producer artifact path escapes its artifact root") from exc
    if not candidate.is_file():
        raise ValueError(f"{label}: producer artifact is missing")
    return candidate


def validate_health_aggregate(
    producer: dict[str, Any],
    execution: dict[str, Any],
    scope: dict[str, Any],
    registry: dict[str, Any],
    redaction: dict[str, Any],
    artifact_roots: dict[str, pathlib.Path],
    label: str,
) -> dict[str, Any]:
    aggregate_path = producer_artifact_path(producer, artifact_roots, "aggregate_path", label)
    aggregate_bytes = read_single_link_file(aggregate_path, f"{label}: producer aggregate")
    if producer.get("aggregate_sha256") != hashlib.sha256(aggregate_bytes).hexdigest():
        raise ValueError(f"{label}: producer aggregate digest does not match artifact bytes")
    aggregate = parse_json(aggregate_bytes, f"{label}: producer aggregate")
    if aggregate.get("schema_version") != "datapan.health-bounded-observation-run.v1":
        raise ValueError(f"{label}: producer aggregate schema is not the bounded Health run contract")
    aggregate_producer = as_dict(aggregate.get("producer"), f"{label}.producer_aggregate.producer")
    if aggregate_producer.get("repository") != producer.get("repository") or aggregate_producer.get("revision") != producer.get("revision"):
        raise ValueError(f"{label}: producer aggregate immutable producer binding does not match")
    aggregate_registry = as_dict(aggregate.get("registry"), f"{label}.producer_aggregate.registry")
    for field in ("manifest_sha256", "source_sha256", "policy_sha256"):
        if aggregate_registry.get(field) != registry.get(field):
            raise ValueError(f"{label}: producer aggregate Registry policy binding does not match")
    run = as_dict(aggregate.get("run"), f"{label}.producer_aggregate.run")
    if run.get("run_id") != execution.get("run_id") or run.get("shard_count") != 8:
        raise ValueError(f"{label}: producer aggregate run binding does not match")
    if run.get("batch_size") != execution.get("batch_size") or run.get("max_parallel") != execution.get("max_parallelism") or run.get("timeout_ms") != execution.get("per_operation_timeout_seconds") * 1000:
        raise ValueError(f"{label}: producer aggregate bounded execution values do not match")
    aggregate_summary = as_dict(aggregate.get("aggregate"), f"{label}.producer_aggregate.aggregate")
    if (
        aggregate_summary.get("completeness") != "complete"
        or aggregate_summary.get("timed_out") is not False
        or aggregate_summary.get("terminal_state") != execution.get("terminal_state")
    ):
        raise ValueError(f"{label}: producer aggregate does not assert complete eight-shard coverage")
    shards = as_list(aggregate.get("shards"), f"{label}.producer_aggregate.shards")
    aggregate_indexes = [
        as_dict(item, f"{label}.producer_aggregate.shards[]").get("index")
        for item in shards
        if isinstance(item, dict)
    ]
    if sorted(aggregate_indexes) != list(range(8)):
        raise ValueError(f"{label}: producer aggregate does not enumerate shard indexes 0 through 7")
    for aggregate_shard in shards:
        item = as_dict(aggregate_shard, f"{label}.producer_aggregate.shards[]")
        if item.get("receipt_available") is not True or item.get("completed") is not True:
            raise ValueError(f"{label}: producer aggregate includes an unavailable or incomplete shard")
        if (
            item.get("manifest_sha256") != registry.get("manifest_sha256")
            or item.get("policy_sha256") != registry.get("policy_sha256")
            or item.get("scope") != scope
        ):
            raise ValueError(f"{label}: producer aggregate shard Registry policy binding does not match")
    matches = [
        as_dict(item, f"{label}.producer_aggregate.shards[]")
        for item in shards
        if isinstance(item, dict) and item.get("index") == execution.get("shard_index")
    ]
    if execution.get("shard_index") is not None:
        if len(matches) != 1:
            raise ValueError(f"{label}: producer aggregate must contain exactly one matching shard")
        shard = matches[0]
        expected = {
            "receipt_path": producer.get("receipt_path"),
            "receipt_sha256": producer.get("receipt_sha256"),
            "shard_digest": execution.get("shard_digest"),
            "scope": scope,
            "terminal_state": execution.get("terminal_state"),
        }
        for key, expected_value in expected.items():
            if shard.get(key) != expected_value:
                raise ValueError(f"{label}: producer aggregate shard mapping does not match outer admission envelope")
        if shard.get("receipt_available") is not True or shard.get("completed") is not True:
            raise ValueError(f"{label}: producer aggregate shard is not an available completed receipt")
    elif producer.get("receipt_path") != producer.get("aggregate_path") or producer.get("receipt_sha256") != producer.get("aggregate_sha256"):
        raise ValueError(f"{label}: live Health receipt must be the complete aggregate artifact")
    aggregate_redaction = as_dict(aggregate.get("redaction"), f"{label}.producer_aggregate.redaction")
    if (
        aggregate_redaction.keys() != HEALTH_REDACTION_FIELDS
        or any(value is not True for value in aggregate_redaction.values())
        or any(item.get("redaction") != aggregate_redaction for item in shards)
    ):
        raise ValueError(f"{label}: producer aggregate redaction assertions do not prove a fully redacted shard")
    if redaction.get("secret_values_present") is not False or redaction.get("secret_hashes_present") is not False or redaction.get("request_urls_present") is not False or redaction.get("response_bodies_present") is not False:
        raise ValueError(f"{label}: outer redaction mapping is not safe")
    return aggregate


def validate_live_health_freshness(
    aggregate: dict[str, Any], *, generated_at: datetime, admitted_at: datetime, max_age_seconds: int, label: str
) -> None:
    """Bind live-release freshness to Health's own aggregate and shard clocks.

    The outer envelope is intentionally not a freshness proxy: it is produced
    after the Health run and can otherwise rewrap stale evidence. Every shard
    is complete at this boundary, so every observed timestamp is mandatory.
    """
    run = as_dict(aggregate.get("run"), f"{label}.producer_aggregate.run")
    started_at = parse_time(run.get("started_at"), f"{label}.producer_aggregate.run.started_at")
    completed_at = parse_time(run.get("completed_at"), f"{label}.producer_aggregate.run.completed_at")
    if started_at > completed_at:
        raise ValueError(f"{label}: producer aggregate run timestamps are out of order")
    if completed_at > generated_at or completed_at > admitted_at:
        raise ValueError(f"{label}: producer aggregate completion is in the future")
    if (admitted_at - completed_at).total_seconds() > max_age_seconds:
        raise ValueError(f"{label}: producer aggregate completion is stale")
    for item in as_list(aggregate.get("shards"), f"{label}.producer_aggregate.shards"):
        shard = as_dict(item, f"{label}.producer_aggregate.shards[]")
        observed_at = parse_time(shard.get("observed_at"), f"{label}.producer_aggregate.shard.observed_at")
        if observed_at < started_at or observed_at > completed_at or observed_at > generated_at or observed_at > admitted_at:
            raise ValueError(f"{label}: producer aggregate shard observation is in the future or outside the run")
        if (admitted_at - observed_at).total_seconds() > max_age_seconds:
            raise ValueError(f"{label}: producer aggregate shard observation is stale")


def validate_execution_plan(execution_plan: dict[str, Any], manifest_path: pathlib.Path, label: str) -> None:
    expected_path = "reports/health-runtime-observation-plan.v1.json"
    if execution_plan.get("path") != expected_path:
        raise ValueError(f"{label}: Health execution plan path is not authorized")
    plan_path = rooted_file(manifest_path.parent, expected_path, f"{label}.execution_plan.path")
    if execution_plan.get("sha256") != file_digest(plan_path):
        raise ValueError(f"{label}: Health execution plan digest does not match")
    manifest = load_json(manifest_path)
    entries = [item for item in as_list(manifest.get("artifacts"), "manifest.artifacts") if isinstance(item, dict) and item.get("path") == expected_path]
    if len(entries) != 1 or entries[0].get("sha256") != execution_plan.get("sha256"):
        raise ValueError(f"{label}: Health execution plan is not manifest-bound")
    # Keep this projection exactly aligned with the static-plan generator.
    plan = load_json(plan_path)
    digest = health_plan_manifest_binding(manifest)
    if execution_plan.get("manifest_binding_sha256") != digest or plan.get("manifest_binding", {}).get("sha256") != digest:
        raise ValueError(f"{label}: Health execution plan manifest binding does not match")


def validate_receipt(receipt: dict[str, Any], *, schema: dict[str, Any], policy: dict[str, Any], policy_path: pathlib.Path, manifest_path: pathlib.Path, manifest_sha256: str, source_sha256: str, artifact_roots: dict[str, pathlib.Path], admitted_at: datetime, label: str, pre_publication: bool = False) -> None:
    validate_schema(receipt, schema, label)
    scan_redaction(receipt, policy, label)
    if receipt.get("receipt_digest") != canonical_digest(receipt):
        raise ValueError(f"{label}: receipt_digest does not match canonical receipt bytes")
    producer_contracts = as_dict(policy.get("producer_contracts"), "policy.producer_contracts")
    kind = receipt.get("receipt_kind")
    contract = as_dict(producer_contracts.get(kind), f"policy.producer_contracts.{kind}")
    producer = as_dict(receipt.get("producer"), f"{label}.producer")
    if producer.get("repository") != contract.get("repository"):
        raise ValueError(f"{label}: producer.repository is not authorized for {kind}")
    scope = as_dict(receipt.get("scope"), f"{label}.scope")
    if scope.get("subject") != contract.get("subject"):
        raise ValueError(f"{label}: scope.subject is not authorized for {kind}")
    expected_provider = DATA_PROVIDER if pre_publication and kind == CATALOG_KIND else contract.get("provider")
    if expected_provider is not None and scope.get("provider") != expected_provider:
        raise ValueError(f"{label}: scope.provider is not authorized for {kind}")
    if receipt.get("outcome") not in as_list(contract.get("outcomes"), f"policy.producer_contracts.{kind}.outcomes"):
        raise ValueError(f"{label}: outcome is not valid for {kind}")
    generated_at = parse_time(receipt.get("generated_at"), f"{label}.generated_at")
    if generated_at > admitted_at:
        raise ValueError(f"{label}: generated_at is in the future of admission time")
    max_age_seconds = contract.get("max_age_seconds")
    if not isinstance(max_age_seconds, int) or max_age_seconds <= 0:
        raise ValueError(f"policy.producer_contracts.{kind}.max_age_seconds must be a positive integer")
    if (admitted_at - generated_at).total_seconds() > max_age_seconds:
        raise ValueError(f"{label}: receipt is stale at admission time")
    artifact_path = producer_artifact_path(producer, artifact_roots, "receipt_path", label)
    artifact_bytes = read_single_link_file(artifact_path, f"{label}: producer receipt")
    if producer.get("receipt_sha256") != hashlib.sha256(artifact_bytes).hexdigest():
        raise ValueError(f"{label}: producer receipt digest does not match artifact bytes")
    registry = as_dict(receipt.get("registry"), f"{label}.registry")
    if registry.get("manifest_path") != manifest_path.as_posix() or registry.get("manifest_sha256") != manifest_sha256:
        raise ValueError(f"{label}: registry manifest binding does not match the admitted manifest")
    manifest = load_json(manifest_path)
    if registry.get("source_path") != manifest.get("source_registry"):
        raise ValueError(f"{label}: registry source path does not match the admitted manifest")
    if registry.get("source_sha256") != source_sha256:
        raise ValueError(f"{label}: registry source digest does not match the admitted manifest source")
    if registry.get("policy_path") != policy_path.as_posix() or registry.get("policy_sha256") != file_digest(policy_path):
        raise ValueError(f"{label}: registry admission policy binding does not match")
    if kind in {RUNTIME_KIND, LIVE_KIND}:
        field = "execution" if kind == RUNTIME_KIND else "live_execution"
        execution = as_dict(receipt.get(field), f"{label}.{field}")
        validate_execution_plan(as_dict(receipt.get("execution_plan"), f"{label}.execution_plan"), manifest_path, label)
        for field, policy_field in (("shard_count", "shard_count"), ("batch_size", "batch_size_max"), ("max_parallelism", "max_parallelism_max"), ("per_operation_timeout_seconds", "per_operation_timeout_seconds_max")):
            if field == "shard_count":
                if execution.get(field) != contract.get(policy_field):
                    raise ValueError(f"{label}: execution.{field} must match policy")
            elif not isinstance(execution.get(field), int) or execution[field] > contract.get(policy_field):
                raise ValueError(f"{label}: execution.{field} exceeds policy")
        if execution.get("terminal_state") != receipt.get("outcome"):
            raise ValueError(f"{label}: execution.terminal_state must equal outcome")
        aggregate_scope = scope if kind == RUNTIME_KIND else RUNTIME_SCOPE
        aggregate = validate_health_aggregate(
            producer,
            execution,
            aggregate_scope,
            registry,
            as_dict(receipt.get("redaction"), f"{label}.redaction"),
            artifact_roots,
            label,
        )
        if kind == LIVE_KIND:
            if pre_publication and receipt["outcome"] == "verified" and any(
                shard.get("terminal_state") != "verified" for shard in aggregate["shards"]
            ):
                raise ValueError(f"{label}: verified Health live outcome requires verified shards")
            validate_live_health_freshness(
                aggregate,
                generated_at=generated_at,
                admitted_at=admitted_at,
                max_age_seconds=min(max_age_seconds, LIVE_MAX_AGE_SECONDS) if pre_publication else max_age_seconds,
                label=label,
            )


def validate_required_live_release(receipts: list[dict[str, Any]]) -> dict[str, Any]:
    live = [receipt for receipt in receipts if receipt.get("receipt_kind") == LIVE_KIND]
    if len(live) != 1:
        raise ValueError("pre-publication admission requires exactly one health_live_observation receipt")
    return live[0]


def scan_data_safety(value: object, policy: dict[str, Any], *, private_artifact: bool) -> None:
    """Private normalized metadata may retain URLs, but never credentials or raw evidence."""
    rules = policy["redaction"]
    forbidden_names = {
        re.sub(r"[\s_-]", "", name.lower()) for name in rules["forbidden_field_names"]
    } | {"authorization", "credential", "token", "accesstoken", "refreshtoken", "clientsecret",
         "rawmetadata", "rawprovidertext", "rawproviderurls", "password"}
    patterns = [re.compile(pattern, re.IGNORECASE) for pattern in rules["forbidden_value_patterns"]
                if not (private_artifact and pattern == r"https?://")]
    assignment = re.compile(
        r"\b(?:api[\s_-]*key|service[\s_-]*key|authorization|credential|secret|token|"
        r"client[\s_-]*secret|(?:access|refresh)[\s_-]*token|password)\s*=|\bbearer\s+",
        re.IGNORECASE,
    )

    def unsafe_name(name: str) -> bool:
        return re.sub(r"[\s_-]", "", name.lower()) in forbidden_names

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                if unsafe_name(key):
                    raise ValueError("sensitive Data field")
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
        elif isinstance(node, str):
            # Inspect encoded names as well as plain credentials and userinfo.
            for _ in range(8):
                if assignment.search(node) or any(pattern.search(node) for pattern in patterns):
                    raise ValueError("sensitive Data value")
                for match in re.finditer(r"https?://[^\s<>]+", node, re.IGNORECASE):
                    url = urlsplit(match.group())
                    if url.username is not None or any(
                        unsafe_name(key) for key, _ in parse_qsl(url.query, keep_blank_values=True)
                    ):
                        raise ValueError("sensitive Data URL")
                decoded = unquote(node)
                if decoded == node:
                    return
                node = decoded
            raise ValueError("excessive encoding in Data value")

    walk(value)


def exact_data_object(value: object, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError(f"{label} has invalid fields")
    return value


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def data_counts(value: object, fields: set[str], label: str) -> dict[str, int]:
    counts = exact_data_object(value, fields, label)
    if any(type(count) is not int or count < 0 for count in counts.values()):
        raise ValueError(f"{label} must contain nonnegative integer counts")
    return counts


def data_diff_change(value: object, label: str) -> dict[str, Any]:
    change = exact_data_object(value, {
        "key", "change_type", "previous_fingerprint", "current_fingerprint", "changed_fields",
    }, label)
    fields = change["changed_fields"]
    if (
        not isinstance(change["key"], str) or not change["key"]
        or change["change_type"] not in DATA_DIFF_KINDS
        or not isinstance(fields, list)
        or any(not isinstance(field, str) or not field for field in fields)
        or any(change[field] is not None and not is_sha256(change[field])
               for field in ("previous_fingerprint", "current_fingerprint"))
    ):
        raise ValueError(f"{label} has invalid change metadata")
    return change


def data_artifact_bindings(evidence: dict[str, Any]) -> tuple[dict[str, int], dict[str, str], dict[str, Any], dict[str, Any]]:
    counts = data_counts(evidence["counts"], {"previous_records", "current_records", "changes"},
                         "Data observation counts")
    inputs = exact_data_object(evidence["catalog_inputs"], DATA_INPUT_FIELDS, "Data catalog inputs")
    candidate = exact_data_object(evidence["candidate"], {"sha256", "record_count"}, "Data candidate binding")
    diff = exact_data_object(evidence["full_diff"], {"sha256", "change_count", "summary"}, "Data full_diff binding")
    if not all(is_sha256(value) for value in (*inputs.values(), candidate["sha256"], diff["sha256"])):
        raise ValueError("Data catalog inputs and artifact bindings require SHA-256 digests")
    if inputs["current_normalized_candidate_sha256"] != candidate["sha256"]:
        raise ValueError("Data current normalized input does not match candidate digest")
    for label, value, expected in (
        ("candidate", candidate["record_count"], counts["current_records"]),
        ("full_diff", diff["change_count"], counts["changes"]),
    ):
        if type(value) is not int or value != expected:
            raise ValueError(f"Data {label} count does not match observation counts")
    if (diff["change_count"] > 0) != (evidence["outcome"] == "material_change"):
        raise ValueError("Data full_diff count does not match the collection outcome")
    summary = exact_data_object(diff["summary"], {"counts", "changes"}, "Data full_diff summary")
    summary_counts = data_counts(summary["counts"], set(DATA_DIFF_KINDS), "Data full_diff summary counts")
    changes = as_list(summary["changes"], "Data full_diff summary changes")
    if sum(summary_counts.values()) != diff["change_count"] or len(changes) != min(diff["change_count"], DATA_SUMMARY_LIMIT):
        raise ValueError("Data full_diff summary does not match change count")
    for change in changes:
        data_diff_change(change, "Data full_diff summary change")
    return counts, inputs, candidate, diff


def validate_data_observation(
    catalog: dict[str, Any], *, policy: dict[str, Any], artifact_roots: dict[str, pathlib.Path],
    admitted_at: datetime, candidate_path: str | None, full_diff_path: str | None,
) -> None:
    producer = catalog["producer"]
    try:
        receipt_path = producer_artifact_path(producer, artifact_roots, "receipt_path", "Data observation")
        receipt_bytes = read_single_link_file(receipt_path, "Data observation receipt")
        if receipt_path.suffix != ".json":
            raise ValueError("non-JSON Data receipt path")
    except (OSError, RuntimeError, ValueError):
        raise ValueError("strict admission requires readable Data observation receipt bytes inside the producer root") from None
    if hashlib.sha256(receipt_bytes).hexdigest() != producer["receipt_sha256"]:
        raise ValueError("Data observation receipt digest does not match artifact bytes")
    try:
        evidence = parse_json(receipt_bytes, "Data observation receipt")
        scan_data_safety(evidence, policy, private_artifact=False)
    except (ValueError, RecursionError):
        raise ValueError("Data observation receipt must be unambiguous, redacted UTF-8 JSON") from None
    if not isinstance(evidence, dict) or evidence.get("schema_version") != DATA_RECEIPT_SCHEMA_VERSION:
        raise ValueError("strict admission requires the Data observed catalog receipt schema")
    exact_data_object(evidence, {
        "schema_version", "provenance", "collector", "observation_time", "registry_baseline",
        "outcome", "collection", "counts", "redaction", "catalog_inputs", "candidate", "full_diff",
        "receipt_sha256",
    }, "Data observation receipt")
    provenance = evidence.get("provenance")
    if (
        not isinstance(provenance, dict)
        or set(provenance) != {"kind", "observed_provider_evidence"}
        or provenance.get("kind") != "observed_provider"
        or provenance.get("observed_provider_evidence") is not True
    ):
        raise ValueError("strict admission requires observed Data evidence, not synthetic fixtures")
    if evidence.get("outcome") != catalog["outcome"] or evidence.get("collection") != {"state": "complete"}:
        raise ValueError("Data observation outcome does not match a successful collection")
    if evidence.get("collector") != {"revision": producer["revision"]}:
        raise ValueError("Data observation producer revision does not match admission")
    if evidence.get("registry_baseline") != {
        "reference": "manifest.json",
        "sha256": catalog["registry"]["manifest_sha256"],
        "binding_kind": "registry_candidate_manifest",
    }:
        raise ValueError("Data observation Registry baseline does not match the admitted manifest")
    try:
        digest = canonical_digest(evidence, "receipt_sha256")
    except (ValueError, RecursionError):
        raise ValueError("Data observation receipt cannot be canonically encoded") from None
    if evidence.get("receipt_sha256") != digest:
        raise ValueError("Data observation canonical receipt digest does not match")
    try:
        observed_at = parse_time(evidence.get("observation_time"), "Data observation_time")
    except (ValueError, OverflowError):
        raise ValueError("Data observation_time must be a valid zoned timestamp") from None
    if observed_at > admitted_at:
        raise ValueError("Data observation_time is in the future of admission time")
    if (admitted_at - observed_at).total_seconds() > DATA_MAX_AGE_SECONDS:
        raise ValueError("Data observation_time is stale at admission time")
    # Data emits generated_at as the observation normalized to whole UTC seconds.
    if observed_at.replace(microsecond=0) != parse_time(catalog["generated_at"], "Data generated_at"):
        raise ValueError("Data observation_time does not match the admission envelope")
    redaction = as_dict(evidence.get("redaction"), "Data observation redaction")
    if (
        set(redaction) != {"credential_values_present", "credential_bearing_urls_present", "raw_response_bodies_present"}
        or any(value is not False for value in redaction.values())
    ):
        raise ValueError("Data observation redaction assertions are not safe")

    validate_data_artifacts(
        evidence, policy=policy, root=artifact_roots[producer["repository"]], receipt_path=receipt_path,
        candidate_path=candidate_path, full_diff_path=full_diff_path,
    )


def load_data_artifact(
    path: pathlib.Path, digest: str, policy: dict[str, Any], label: str,
) -> dict[str, Any]:
    raw = read_single_link_file(path, label)
    # Data hashes the compact JSON; its disk writer appends one LF. No other
    # representation of the same values is admissible.
    body = raw.removesuffix(b"\n")
    if hashlib.sha256(body).hexdigest() != digest:
        raise ValueError(f"{label} digest does not match artifact bytes")
    try:
        artifact = parse_json(body, label)
        if canonical_json(artifact) != body:
            raise ValueError("noncanonical JSON")
        scan_data_safety(artifact, policy, private_artifact=True)
    except (ValueError, RecursionError):
        raise ValueError(f"{label} must be safe, canonical UTF-8 JSON") from None
    return artifact


def data_candidate_records(candidate: dict[str, Any], count: int) -> dict[str, str]:
    exact_data_object(candidate, {"schema_version", "provenance", "records"}, "Data candidate")
    # The private normalized artifact v1 has this marker. It is not the
    # provenance assertion of the observed release receipt.
    if candidate["schema_version"] != "datapan.catalog-candidate.v1" or candidate["provenance"] != "fixture":
        raise ValueError("Data candidate has invalid schema or provenance")
    records = as_list(candidate["records"], "Data candidate records")
    if len(records) != count:
        raise ValueError("Data candidate record count does not match receipt")
    fingerprints: dict[str, str] = {}
    for value in records:
        record = exact_data_object(value, {
            "key", "provider", "list_id", "operation_id", "catalog_fingerprint", *DATA_FINGERPRINT_FIELDS,
        }, "Data candidate record")
        payload = {field: record[field] for field in DATA_FINGERPRINT_FIELDS}
        if (
            record["provider"] != DATA_PROVIDER
            or not isinstance(record["list_id"], str) or not record["list_id"]
            or any(v is not None and not isinstance(v, str) for v in (*payload.values(), record["operation_id"]))
        ):
            raise ValueError("Data candidate record has invalid identity or metadata")
        operation = record["operation_id"] or record["operation_url"] or record["endpoint_url"] or ""
        key = f"{record['provider']}:{record['list_id']}:{operation}"
        fingerprint = hashlib.sha256(canonical_json(payload)).hexdigest()
        if record["key"] != key or key in fingerprints or record["catalog_fingerprint"] != fingerprint:
            raise ValueError("Data candidate record identity or fingerprint does not match")
        fingerprints[key] = fingerprint
    if list(fingerprints) != sorted(fingerprints):
        raise ValueError("Data candidate records are out of order")
    return fingerprints


def validate_data_diff(
    diff: dict[str, Any], inputs: dict[str, str], counts: dict[str, int],
    summary: dict[str, Any], fingerprints: dict[str, str],
) -> None:
    exact_data_object(diff, {"schema_version", "changes", *DATA_INPUT_FIELDS}, "Data full_diff")
    if diff["schema_version"] != "datapan.catalog-full-diff.v1" or any(diff[key] != value for key, value in inputs.items()):
        raise ValueError("Data full_diff schema or catalog inputs do not match")
    changes = as_list(diff["changes"], "Data full_diff changes")
    if len(changes) != counts["changes"] or changes[:DATA_SUMMARY_LIMIT] != summary["changes"]:
        raise ValueError("Data full_diff changes do not match receipt count or summary")
    keys: list[str] = []
    kinds: Counter[str] = Counter()
    for value in changes:
        change = data_diff_change(value, "Data full_diff change")
        key, kind = change["key"], change["change_type"]
        previous, current = change["previous_fingerprint"], change["current_fingerprint"]
        fields = change["changed_fields"]
        if kind == "new":
            valid = previous is None and key in fingerprints and not fields
        elif kind == "changed":
            valid = (previous is not None and key in fingerprints and previous != current and bool(fields)
                     and fields == [field for field in DATA_FINGERPRINT_FIELDS if field in fields])
        elif kind == "deleted":
            valid = previous is not None and key not in fingerprints and not fields
        else:
            valid = False  # Data's full-diff writer emits material changes only.
        provider, _, identity = key.partition(":")
        list_id, separator, _ = identity.partition(":")
        if provider != DATA_PROVIDER or not list_id or not separator or not valid or current != fingerprints.get(key):
            raise ValueError("Data full_diff change does not match catalog record semantics")
        keys.append(key)
        kinds[kind] += 1
    if keys != sorted(set(keys)):
        raise ValueError("Data full_diff change keys must be unique and sorted")
    if any(kinds[kind] != summary["counts"][kind] for kind in DATA_DIFF_KINDS):
        raise ValueError("Data full_diff change types do not match summary counts")
    if counts["previous_records"] + kinds["new"] - kinds["deleted"] != counts["current_records"]:
        raise ValueError("Data full_diff changes do not reconcile previous and current record counts")
    same_inputs = inputs["previous_normalized_candidate_sha256"] == inputs["current_normalized_candidate_sha256"]
    if changes and same_inputs:
        raise ValueError("Data full_diff changes do not match normalized candidate digests")
    # Two empty snapshots have identical canonical bytes. Nonempty snapshots
    # can differ in metadata outside the fingerprint even without a diff.
    if counts["previous_records"] == counts["current_records"] == 0 and not same_inputs:
        raise ValueError("Data empty normalized candidates must have the same digest")


def validate_data_artifacts(
    evidence: dict[str, Any], *, policy: dict[str, Any], root: pathlib.Path, receipt_path: pathlib.Path,
    candidate_path: str | None, full_diff_path: str | None,
) -> None:
    if not candidate_path or not full_diff_path:
        raise ValueError("strict admission requires Data candidate and full-diff artifact paths")
    counts, inputs, candidate, diff = data_artifact_bindings(evidence)
    resolved_paths = {receipt_path}
    artifacts = {}
    for field, relative, metadata in (("candidate", candidate_path, candidate), ("full_diff", full_diff_path, diff)):
        label = f"Data {field}"
        try:
            path = rooted_file(root, relative, label)
            if path.suffix != ".json":
                raise ValueError("non-JSON path")
        except (OSError, RuntimeError, ValueError):
            raise ValueError(f"{label} artifact must be a readable JSON file inside the producer root") from None
        if path in resolved_paths:
            raise ValueError("Data receipt, candidate and full-diff must be distinct files")
        resolved_paths.add(path)
        try:
            artifacts[field] = load_data_artifact(path, metadata["sha256"], policy, label)
        except OSError:
            raise ValueError(f"{label} artifact must be readable inside the producer root") from None
    fingerprints = data_candidate_records(artifacts["candidate"], candidate["record_count"])
    validate_data_diff(artifacts["full_diff"], inputs, counts, diff["summary"], fingerprints)


def validate_required_pre_publication(
    receipts: list[dict[str, Any]], *, schema: dict[str, Any], policy_path: pathlib.Path,
    manifest_path: pathlib.Path, artifact_roots: dict[str, pathlib.Path], admitted_at: datetime, candidate_path: str | None, full_diff_path: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the native manifest, envelopes and successful producer evidence.

    Rotating Health shards and post-publication CLI receipts are ineligible.
    Standalone validation can still inspect unsuccessful or historical receipts.
    """
    allowed_kinds = {CATALOG_KIND, LIVE_KIND}
    kinds = [receipt.get("receipt_kind") for receipt in receipts]
    if len(receipts) != 2 or set(kinds) != allowed_kinds:
        raise ValueError(
            "pre-publication admission requires exactly one catalog_observation and one health_live_observation receipt"
        )
    by_kind = {receipt["receipt_kind"]: receipt for receipt in receipts}
    catalog, live = by_kind[CATALOG_KIND], by_kind[LIVE_KIND]
    if catalog.get("outcome") not in DATA_SUCCESS_OUTCOMES:
        raise ValueError("pre-publication admission requires a successful Data collection outcome")
    if live.get("outcome") != "verified":
        raise ValueError("pre-publication admission requires a verified Health live outcome")
    policy = load_json(policy_path)
    _, manifest_sha256, source_sha256 = validate_manifest(manifest_path, check_artifacts=True)
    for receipt in (catalog, live):
        validate_receipt(
            receipt, schema=schema, policy=policy, policy_path=policy_path, manifest_path=manifest_path,
            manifest_sha256=manifest_sha256, source_sha256=source_sha256, artifact_roots=artifact_roots,
            admitted_at=admitted_at, label=receipt["receipt_kind"], pre_publication=True,
        )
    validate_data_observation(
        catalog, policy=policy, artifact_roots=artifact_roots, admitted_at=admitted_at,
        candidate_path=candidate_path, full_diff_path=full_diff_path,
    )
    return catalog, live


def validate_runtime_completeness(receipts: list[dict[str, Any]]) -> str:
    runtime = [receipt for receipt in receipts if receipt.get("receipt_kind") == RUNTIME_KIND]
    if len(runtime) != 8:
        raise ValueError(f"runtime completeness requires exactly 8 shard receipts, got {len(runtime)}")
    run_ids = {as_dict(receipt["execution"], "runtime.execution").get("run_id") for receipt in runtime}
    if len(run_ids) != 1:
        raise ValueError("runtime completeness requires one shared run_id")
    repositories = {as_dict(receipt["producer"], "runtime.producer").get("repository") for receipt in runtime}
    revisions = {as_dict(receipt["producer"], "runtime.producer").get("revision") for receipt in runtime}
    registry_bindings = {
        json.dumps(as_dict(receipt["registry"], "runtime.registry"), sort_keys=True, separators=(",", ":"))
        for receipt in runtime
    }
    scopes = {
        json.dumps(as_dict(receipt["scope"], "runtime.scope"), sort_keys=True, separators=(",", ":"))
        for receipt in runtime
    }
    if len(repositories) != 1 or len(revisions) != 1:
        raise ValueError("runtime completeness requires one producer repository and revision")
    if len(registry_bindings) != 1:
        raise ValueError("runtime completeness requires one Registry manifest/source binding")
    if len(scopes) != 1:
        raise ValueError("runtime completeness requires one runtime scope")
    indices = [as_dict(receipt["execution"], "runtime.execution").get("shard_index") for receipt in runtime]
    if sorted(indices) != list(range(8)):
        raise ValueError("runtime completeness requires shard indexes 0 through 7 exactly once")
    digests = [as_dict(receipt["execution"], "runtime.execution").get("shard_digest") for receipt in runtime]
    if len(set(digests)) != 8:
        raise ValueError("runtime completeness requires unique shard_digest values")
    return str(next(iter(run_ids)))
