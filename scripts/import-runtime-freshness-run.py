#!/usr/bin/env python3
"""Safely import one sanitized runtime-freshness run through datapan-cli."""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime
from functools import cache
from typing import Any

import jsonschema

# Also support isolated execution and importlib loading by the recovery projector.
SCRIPTS = str(pathlib.Path(__file__).resolve().parent)
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)


FORBIDDEN_KEYS = {
    "url", "request_url", "request_urls", "response_body", "response_bodies",
    "body", "credential_value", "credential_hash", "authorization",
    "authorization_header", "servicekey", "service_key", "apikey", "api_key",
    "secret", "token",
}
SECRET_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"authorization:\s*bearer", r"bearer\s+[a-z0-9._~+/=-]{16,}",
        r"servicekey=", r"api[_-]?key=", r"secret=", r"token=",
    )
)
IDENTITY_ALGORITHM = "data_go_kr.batch-plan-identity-key.v1"
IDENTITY_DIGEST_ALGORITHM = "sha256-canonical-json-array.v1"


def load(path: pathlib.Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def scan_boundary(value: object, label: str = "report") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() in FORBIDDEN_KEYS:
                raise ValueError(f"{label}: forbidden field {key}")
            scan_boundary(child, f"{label}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            scan_boundary(child, f"{label}[{index}]")
    elif isinstance(value, str):
        for pattern in SECRET_PATTERNS:
            if pattern.search(value):
                raise ValueError(f"{label}: secret-like string matches {pattern.pattern}")


def identity_set_digest(identities: set[str]) -> str:
    encoded = json.dumps(sorted(identities), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def reported_identities(report: dict[str, Any]) -> set[str]:
    results = report.get("results")
    if not isinstance(results, list):
        raise ValueError("verification report results must be an array")
    identities: set[str] = set()
    for index, result in enumerate(results):
        if not isinstance(result, dict):
            raise ValueError("verification results must contain objects")
        identity = result.get("identity_key")
        if not isinstance(identity, str) or not identity:
            raise ValueError(f"verification result[{index}] has an empty identity_key")
        if identity in identities:
            raise ValueError(f"verification result[{index}] duplicates identity_key {identity!r}")
        identities.add(identity)
    return identities


SCHEMA_DIR = pathlib.Path(__file__).resolve().parents[1] / "schemas"
RESULT_SCHEMA = SCHEMA_DIR / "datapan.verification.v1.schema.json"
RECEIPT_SCHEMA = SCHEMA_DIR / "datapan.runtime-freshness-run-receipt.v1.schema.json"
SHA256 = re.compile(r"[a-f0-9]{64}")
# Check ranges explicitly before parsing: fromisoformat can normalize invalid
# inputs, including 24:00 on Python 3.14 and offsets such as +00:60.
RFC3339_TIMESTAMP = re.compile(
    r"(?P<whole>[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])(?:\.(?P<fraction>[0-9]+))?"
    r"(?P<offset>Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


@cache
def verification_schema() -> dict[str, Any]:
    return load(RESULT_SCHEMA)


@cache
def verification_result_fields() -> frozenset[str]:
    properties = verification_schema()["$defs"]["result"]["properties"]
    if not isinstance(properties, dict) or not properties:
        raise ValueError("verification result schema properties are missing")
    return frozenset(properties)


def importable_result(result: dict[str, Any]) -> dict[str, Any]:
    allowed = verification_result_fields()
    # Raw CLI timing is diagnostic only, even if a future result schema names it.
    # This projection also defines the historical import receipt's result hash.
    return {key: value for key, value in result.items() if key in allowed and key != "duration_ms"}


@cache
def binding_validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(verification_schema()["$defs"]["contract_binding"])


@cache
def bound_receipt_validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(load(RECEIPT_SCHEMA))


def parse_generated_at(value: object, *, label: str, utc_only: bool = False) -> tuple[datetime, str]:
    match = RFC3339_TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match and (not utc_only or match["offset"] == "Z"):
        try:
            whole = datetime.fromisoformat(match["whole"] + match["offset"])
            # Aware datetimes order whole seconds across offsets; compare the
            # exact fractional digits separately, ignoring trailing zeroes.
            return whole, (match["fraction"] or "").rstrip("0")
        except ValueError:
            pass  # A syntactically valid timestamp may not be a real calendar date.
    kind = "RFC 3339 UTC" if utc_only else "RFC 3339"
    raise ValueError(f"{label} generated_at must be a valid {kind} timestamp")


def validate_result_mappings(results: list[dict[str, Any]]) -> None:
    result_keys: set[tuple[str, str]] = set()
    for index, row in enumerate(results):
        dataset_id, operation = row.get("dataset_id"), row.get("operation")
        if not isinstance(dataset_id, str) or not dataset_id or not isinstance(operation, str) or not operation:
            raise ValueError(f"verification result[{index}]: missing dataset_id or operation")
        pair = (dataset_id, operation)
        if pair in result_keys:
            raise ValueError(f"verification result[{index}]: duplicate dataset_id and operation mapping")
        result_keys.add(pair)


def validate_result_diagnostics_and_bindings(results: list[dict[str, Any]], receipt: dict[str, Any]) -> None:
    bound_plans: collections.Counter[str] = collections.Counter()
    run_snapshot: tuple[str, str] | None = None
    for index, row in enumerate(results):
        label = f"verification result[{index}]"
        if "duration_ms" in row and (type(row["duration_ms"]) is not int or row["duration_ms"] < 0):
            raise ValueError(f"{label}: duration_ms must be a nonnegative integer")
        if "contract_binding" not in row:
            continue  # A genuinely unbound legacy row is not an invalid present binding.
        binding = row["contract_binding"]
        if not binding_validator().is_valid(binding):
            # JSON Schema error messages can include the untrusted input value.
            raise ValueError(f"{label}: contract_binding does not match the verification schema")
        for field, value in binding.items():
            if field.endswith("_sha256") and not SHA256.fullmatch(value):
                raise ValueError(f"{label}: contract_binding digest is not an exact SHA-256")
        identity = f"data_go_kr:{binding['dataset_id']}:{binding['operation_key']}"
        if (
            binding["source_id"] != "data_go_kr"
            or binding["dataset_id"] != row.get("dataset_id")
            or binding["identity_key"] != identity
            or binding["identity_key"] != row["identity_key"]
        ):
            raise ValueError(f"{label}: contract_binding identity does not match the result")
        if binding["run_id"] != receipt.get("run_id"):
            raise ValueError(f"{label}: contract_binding run_id does not match the receipt")
        # The producer builds every shard of a run from the same source/manifest pair.
        snapshot = (binding["source_snapshot_sha256"], binding["operation_manifest_sha256"])
        if run_snapshot is not None and snapshot != run_snapshot:
            raise ValueError(f"{label}: contract_binding source snapshot or operation manifest digest differs within the run")
        run_snapshot = snapshot
        bound_plans[binding["plan_sha256"]] += 1

    if not bound_plans:
        return
    validate_result_mappings(results)
    if not bound_receipt_validator().is_valid(receipt):
        raise ValueError("bound run receipt does not match the run receipt schema")
    shards = receipt["shards"]
    summary = receipt["summary"]
    if (
        len(shards) != summary["shards"]
        or len(shards) != summary["expected_shards"]
        or {shard["shard_index"] for shard in shards} != set(range(len(shards)))
        or sum(shard["operation_count"] for shard in shards) != summary["planned_operations"]
    ):
        raise ValueError("bound run receipt shard counts do not reconcile")
    # Receipt-only imports have plan digests and sizes, not the plan payloads.
    # Check digest membership and capacity; per-operation proof needs the plans.
    plans = {shard["batch_plan"]["sha256"]: shard["operation_count"] for shard in shards}
    if len(plans) != len(shards) or any(count > plans.get(digest, 0) for digest, count in bound_plans.items()):
        raise ValueError("contract_binding plan_sha256 does not reconcile with receipt shard plans")


def counts(report: dict[str, Any]) -> dict[str, int]:
    results = report.get("results")
    if not isinstance(results, list):
        raise ValueError("verification report results must be an array")
    status_counts: collections.Counter[str] = collections.Counter()
    for result in results:
        if not isinstance(result, dict):
            raise ValueError("verification results must contain objects")
        status = result.get("status")
        status_counts[status if status in {"verified", "failed", "skipped"} else "unknown"] += 1
    return {"total": len(results), **{key: status_counts[key] for key in ("verified", "failed", "skipped", "unknown")}}


def validate_receipt(report_path: pathlib.Path, report: dict[str, Any], receipt: dict[str, Any]) -> dict[str, int]:
    scan_boundary(report, "sanitized verification")
    redaction = receipt.get("redaction")
    if not isinstance(redaction, dict) or any(redaction.get(key) is not False for key in (
        "secret_values_present", "secret_hashes_present", "request_urls_present", "response_bodies_present"
    )):
        raise ValueError("receipt does not assert the complete redaction boundary")
    combined = receipt.get("combined_verification")
    if not isinstance(combined, dict):
        raise ValueError("receipt is missing combined_verification")
    content = report_path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if combined.get("sha256") != digest or type(combined.get("bytes")) is not int or combined["bytes"] != len(content):
        raise ValueError("sanitized verification digest or byte count does not match receipt")
    observed = counts(report)
    summary = receipt.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("receipt is missing summary")
    expected = {
        "total": summary.get("reported_results"),
        "verified": summary.get("verified"),
        "failed": summary.get("failed"),
        "skipped": summary.get("skipped"),
        "unknown": summary.get("unknown"),
    }
    if any(type(value) is not int for value in expected.values()) or observed != expected:
        raise ValueError("receipt result counts do not reconcile")

    equality = receipt.get("identity_equality")
    if not isinstance(equality, dict):
        raise ValueError("receipt is missing identity_equality")
    if equality.get("identity_algorithm") != IDENTITY_ALGORITHM:
        raise ValueError("receipt identity algorithm is unsupported")
    if equality.get("result_identity_field") != "identity_key":
        raise ValueError("receipt result identity field is unsupported")
    if equality.get("result_mapping_fields") != ["dataset_id", "operation"]:
        raise ValueError("receipt result identity mapping fields are unsupported")
    if equality.get("digest_algorithm") != IDENTITY_DIGEST_ALGORITHM:
        raise ValueError("receipt identity digest algorithm is unsupported")
    planned, reported = equality.get("planned"), equality.get("reported")
    if not isinstance(planned, dict) or not isinstance(reported, dict):
        raise ValueError("receipt identity sets are missing")
    identities = reported_identities(report)
    reported_digest = identity_set_digest(identities)
    reported_count = len(identities)
    if type(reported.get("count")) is not int or reported["count"] != reported_count or reported.get("sha256") != reported_digest:
        raise ValueError("reported identity count or digest disagrees with sanitized verification")
    if type(planned.get("count")) is not int or planned["count"] != summary.get("planned_operations"):
        raise ValueError("planned identity count disagrees with receipt summary")
    if reported.get("count") != summary.get("reported_results"):
        raise ValueError("reported identity count disagrees with receipt summary")
    if (
        equality.get("equal") is not True
        or planned.get("count") != reported.get("count")
        or planned.get("sha256") != reported.get("sha256")
    ):
        raise ValueError("planned and reported identity sets are not exactly equal")
    if type(summary.get("planned_operations")) is not int or summary["planned_operations"] != observed["total"]:
        raise ValueError("planned_operations and reported status counts do not reconcile")
    parse_generated_at(receipt.get("generated_at"), label="receipt", utc_only=True)
    validate_result_diagnostics_and_bindings(report["results"], receipt)
    return observed


def validate_input(
    report_path: pathlib.Path, receipt_path: pathlib.Path, report: dict[str, Any],
    receipt: dict[str, Any], producer_bundle: pathlib.Path | None = None,
) -> dict[str, int]:
    from runtime_freshness_historical_import import for_validation

    verification_view = for_validation(report_path, receipt_path, receipt, producer_bundle)
    try:
        return validate_receipt(report_path, report, verification_view)
    except ValueError:
        if verification_view is not receipt:
            raise ValueError("historical_strict_receipt_rejected") from None
        raise


def run(command: list[str]) -> None:
    subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def import_run(
    *, report_path: pathlib.Path, receipt_path: pathlib.Path, current_path: pathlib.Path,
    summary_path: pathlib.Path, datapan_command: list[str], apply: bool,
    producer_bundle: pathlib.Path | None = None,
) -> dict[str, Any]:
    report, receipt, current = load(report_path), load(receipt_path), load(current_path)
    imported = validate_input(report_path, receipt_path, report, receipt, producer_bundle)
    generated_at = receipt["generated_at"]
    before = counts(current)
    current_results = current.get("results")
    incoming_results = report.get("results")
    assert isinstance(current_results, list) and isinstance(incoming_results, list)
    existing = {
        json.dumps(importable_result(result), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for result in current_results
        if isinstance(result, dict)
    }
    selected_results = []
    selected_identities: set[str] = set()
    for result in incoming_results:
        assert isinstance(result, dict)
        importable = importable_result(result)
        serialized = json.dumps(importable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if serialized not in existing:
            selected_results.append(importable)
            selected_identities.add(result["identity_key"])
    selected_counts = counts({"results": selected_results})
    # A replay may land after a newer slice; retain its exact evaluation time.
    current_time = current.get("generated_at")
    if selected_results and isinstance(current_time, str):
        if parse_generated_at(current_time, label="current verification") > parse_generated_at(
            generated_at, label="receipt", utc_only=True,
        ):
            generated_at = current_time
    with tempfile.TemporaryDirectory(prefix="datapan-freshness-import-") as directory:
        root = pathlib.Path(directory)
        selected_path = root / "selected.json"
        merged = root / "verification.json"
        summary = root / "summary.json"
        selected_path.write_text(
            json.dumps({**report, "results": selected_results}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if selected_results:
            run(datapan_command + ["catalog", "verify", "merge", "--input", str(current_path), "--input", str(selected_path), "--output", str(merged), "--json"])
            merged_value = load(merged)
            expected_rows = [*current_results, *selected_results]
            if counts(merged_value) != counts({"results": expected_rows}):
                raise ValueError("CLI merge arithmetic does not match the retained and selected result rows")
            # The pinned CLI's typed merge omits Registry-only row bindings.
            # Keep its report metadata, but persist each exact sanitized row.
            merged_value["results"] = expected_rows
            merged_value["generated_at"] = generated_at
            merged.write_text(json.dumps(merged_value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            run(datapan_command + ["catalog", "verify", "summary", "--input", str(merged), "--output", str(summary), "--limit", "0", "--json"])
            summary_value = load(summary)
            summary_value["source"] = current_path.as_posix()
            summary.write_text(json.dumps(summary_value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            merged.write_bytes(current_path.read_bytes())
            summary.write_bytes(summary_path.read_bytes())
        after = counts(load(merged))
        delta = {key: after[key] - before[key] for key in before}
        if delta != selected_counts:
            raise ValueError("post-import status arithmetic does not equal selected result counts")
        proposal = {
            "status": "applied" if apply else "dry_run",
            "run_id": receipt.get("run_id"),
            "receipt_sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
            "sanitized_report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest(),
            "imported": imported,
            "selected": selected_counts,
            "selected_identity_set": {
                "count": len(selected_identities),
                "sha256": identity_set_digest(selected_identities),
            },
            "selected_new_results": len(selected_results),
            "before": before,
            "after": after,
            "delta": delta,
        }
        if apply:
            current_path.write_bytes(merged.read_bytes())
            summary_path.write_bytes(summary.read_bytes())
        return proposal


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True, type=pathlib.Path)
    parser.add_argument("--receipt", required=True, type=pathlib.Path)
    parser.add_argument("--current", type=pathlib.Path, default=pathlib.Path("reports/latest-verification.json"))
    parser.add_argument("--summary", type=pathlib.Path, default=pathlib.Path("reports/latest-verification-summary.json"))
    parser.add_argument("--datapan-command", default="datapan")
    parser.add_argument("--proposal-output", type=pathlib.Path)
    parser.add_argument("--producer-bundle", type=pathlib.Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        proposal = import_run(
            report_path=args.report, receipt_path=args.receipt, current_path=args.current,
            summary_path=args.summary, datapan_command=shlex.split(args.datapan_command), apply=args.apply,
            producer_bundle=args.producer_bundle,
        )
        rendered = json.dumps(proposal, ensure_ascii=False, sort_keys=True)
        if args.proposal_output:
            args.proposal_output.parent.mkdir(parents=True, exist_ok=True)
            args.proposal_output.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL import runtime freshness run: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
