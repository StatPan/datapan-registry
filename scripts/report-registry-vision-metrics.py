#!/usr/bin/env python3
"""Report Registry vision metrics from pinned local inputs, without provider calls."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import zipfile

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = "data/data-go-kr.registry.json"
OPERATIONS = "reports/data-go-kr/operation-manifest.json"
PROJECTION = "reports/current-runtime-evidence-projection.json"
EXPECTED = "policy/data-go-kr-operation-denominator-expectation.json"
LATEST = "reports/latest-verification.json"
SOURCE = "data_go_kr"
MAX_BYTES = 256 * 1024 * 1024
REPORT_SCHEMA = "datapan.registry-vision-metrics.v1"
MEMBERS = {"candidate.registry.json", "catalog-diff.json", "upstream-refresh-evidence.json",
           "upstream-refresh-work-packet.json"}
SHADOW_MEMBERS = {"candidate.registry.json", "evidence.json", "promotion-diff.json"}
RELEASE_SIDECARS = {"release-diff-stat.txt", "release-diff-numstat.txt", "release-sha256.txt"}
ACTIONS = {"added", "changed", "possibly_removed", "periodic"}
DISPOSITIONS = {"verified_update", "verified_unchanged", "checked_retained", "needs_review",
                "unsupported_coverage", "retry_pending"}
# Wire codes are allowlisted, not interpolated from the input. Unknown codes stay counted.
REASONS = frozenset("""
    catalog_identity_missing declared_operation_contract detail_operations_not_fully_verified
    incomplete_detail_verification license_or_rights_change link_host_not_registered
    link_identity_or_url_invalid link_operation_identity_unmatched no_detail_operations
    operation_identity_unmatched_or_ambiguous operation_parameter_contract_requires_review
    unsupported_displayed_request_address unsupported_probe_target operation_route_or_identity_change
    unsupported_detail_kind upstream_missing upstream_throttled request_budget incomplete_list
    time_budget upstream_unresponsive detail_fetch_failed detail_transport_failed link_invalid_response_headers
""".split())


class InputError(ValueError):
    """A bounded, redacted diagnostic for invalid input."""


def require(condition, code):
    if not condition:
        raise InputError(code)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n").encode()


def load(data):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate_json_key")
        return result

    def invalid_constant(_):
        raise InputError("non_finite_json_number")

    return json.loads(data, object_pairs_hook=unique, parse_constant=invalid_constant)


def hex_digest(value, size=64):
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{size}}}", value) is not None


def dataset_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) is not None


def timestamp(value):
    require(isinstance(value, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", value), "invalid_utc_timestamp")
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def utc(value):
    return value.isoformat().replace("+00:00", "Z")


def read(path, limit=MAX_BYTES):
    require(not path.is_symlink() and path.is_file(), "input_not_regular_file")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    require(0 < len(data) <= limit, "input_size_invalid")
    return data


def pinned(path, expected):
    require(hex_digest(expected), "invalid_input_pin")
    data = read(path)
    require(sha(data) == expected, "input_digest_mismatch")
    return data


def zip_members(archive, allow, *, optional=lambda name: False):
    """Only read named regular members. Never extract archive paths."""
    entries = archive.infolist()
    names = {item.filename for item in entries}
    require(len(names) == len(entries) and allow <= names and len(entries) <= 30000
            and all(name in allow or optional(name) for name in names)
            and sum(item.file_size for item in entries) <= MAX_BYTES
            and all(not stat.S_ISLNK(item.external_attr >> 16) for item in entries), "archive_members_invalid")


def shadow_zip_members(archive):
    """Allow the incidental dry-promotion CLI checkout without opening any of it."""
    prefix = "datapan-cli/"
    zip_members(archive, SHADOW_MEMBERS, optional=lambda name: name in RELEASE_SIDECARS | {
        "checkpoint.json", "holds.md", "previous-checkpoint.json", "details/"
    } or re.fullmatch(r"details/[0-9a-f]{64}\.json", name) is not None or name.startswith(prefix))
    entries = archive.infolist()
    require(all(item.file_size <= 1 << 20 for item in entries if item.filename in RELEASE_SIDECARS),
            "shadow_sidecar_size_invalid")
    cli = [item for item in entries if item.filename.startswith(prefix)]
    require(len(cli) <= 4096 and sum(item.file_size for item in cli) <= 32 << 20,
            "shadow_cli_subtree_limit_exceeded")
    paths = {}
    for item in cli:
        name = item.filename
        parts = tuple(name.rstrip("/").split("/"))
        is_dir = item.is_dir()
        kind = stat.S_IFMT(item.external_attr >> 16)
        require(item.orig_filename == name and len(name) <= 1024 and name.isprintable()
                and "\\" not in name and all(part not in {"", ".", ".."} for part in parts)
                and ("/".join(parts) + ("/" if is_dir else "") == name)
                and len(parts) <= 32 and parts not in paths
                and kind in (0, stat.S_IFDIR if is_dir else stat.S_IFREG)
                and (item.file_size == 0 if is_dir else item.file_size <= 8 << 20),
                "shadow_cli_subtree_entry_invalid")
        paths[parts] = is_dir
    require(all(all(paths.get(parts[:depth], True) for depth in range(1, len(parts))) for parts in paths),
            "shadow_cli_subtree_path_conflict")


def by_id(values):
    require(isinstance(values, list), "registry_not_array")
    result = {}
    for value in values:
        key = value["id"]
        require(dataset_id(key) and key not in result, "invalid_or_duplicate_dataset_id")
        result[key] = value
    return result


def raw(value):
    return value["source"]["raw"]


def openapi_ids(rows):
    result = set()
    for key, row in rows.items():
        require(row["source"]["system"] == "data.go.kr" and raw(row)["list_type"] == "PR0027"
                and row["source"]["url"] == f"https://www.data.go.kr/catalog/{key}/openapi.json",
                "observed_source_identity_mismatch")
        result.add(key)
    require(result, "empty_openapi_list")
    return result


class GitSource:
    """Read immutable blobs and locally available LFS objects; never fetch or checkout."""

    def __init__(self, root):
        self.root = root
        self.common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())

        require(self.git("rev-parse", "--is-shallow-repository") == b"false\n", "registry_history_incomplete")
        self.clocks = {}

    def git(self, *args):
        return subprocess.run(["git", "--no-replace-objects", "-C", str(self.root), *args],
                              check=True, capture_output=True, timeout=60,
                              env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}).stdout

    def revision(self, revision):
        require(hex_digest(revision, 40) and self.git("cat-file", "-t", revision) == b"commit\n", "invalid_commit_pin")
        return revision

    def clock(self, revision):
        if revision not in self.clocks:
            rows = self.git("log", "--first-parent", "--format=%H %cI", revision).decode().splitlines()
            self.clocks.update(ancestry_clocks(rows))
        return self.clocks[revision]

    def blob(self, revision, path):
        size = int(self.git("cat-file", "-s", f"{revision}:{path}"))
        require(0 < size <= MAX_BYTES, "git_blob_size_invalid")
        return self.git("cat-file", "blob", f"{revision}:{path}")

    def registry(self, revision, *, manifest=None):
        data = self.blob(revision, REGISTRY)
        if match := re.fullmatch(rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize (\d+)\n", data):
            address, size = match[1].decode(), int(match[2])
            data = read(self.common / "lfs/objects" / address[:2] / address[2:4] / address)
            require(len(data) == size and sha(data) == address, "registry_lfs_binding_mismatch")
        verify_asset(data, manifest or load(self.blob(revision, "manifest.json")), REGISTRY)
        return data

    def asset(self, revision, manifest, path):
        data = self.blob(revision, path)
        verify_asset(data, manifest, path)
        return data


def ancestry_clocks(rows):
    """A backdated commit cannot predate any of its first-parent ancestors."""
    result = {}
    latest = datetime.min.replace(tzinfo=timezone.utc)
    for row in reversed(rows):
        revision, committed = row.split(" ", 1)
        latest = max(latest, datetime.fromisoformat(committed).astimezone(timezone.utc))
        result[revision] = latest
    return result


def asset_receipt(manifest, path):
    matches = [item for item in manifest["artifacts"] if item["path"] == path]
    require(len(matches) == 1, "release_asset_binding_mismatch")
    return matches[0]


def verify_asset(data, manifest, path):
    receipt = asset_receipt(manifest, path)
    require(receipt["bytes"] == len(data) and receipt["sha256"] == sha(data), "release_asset_binding_mismatch")


def validate_schema(source, revision, release, name, value):
    schema = load(source.asset(revision, release, f"schemas/datapan.{name}.v1.schema.json"))
    errors = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).iter_errors(value)
    require(next(errors, None) is None, "release_asset_schema_invalid")


def operation_index(source, revision, release, registry_bytes):
    data = source.asset(revision, release, OPERATIONS)
    manifest = load(data)
    validate_schema(source, revision, release, "data-go-kr-operation-manifest", manifest)
    expected = load(source.asset(revision, release, EXPECTED))
    validate_schema(source, revision, release, "data-go-kr-operation-denominator-expectation", expected)
    snapshot = {"path": REGISTRY, "bytes": len(registry_bytes), "sha256": sha(registry_bytes)}
    summary = manifest["summary"]
    ops = manifest["operations"]
    require(manifest["source_snapshot"] == expected["source_snapshot"] == snapshot
            and summary == expected["expected_summary"]
            and summary["identity_collisions"] == summary["identity_omissions"] == 0
            and summary["api_operations"] == len(ops)
            and Counter(op["protocol"] for op in ops) == Counter(summary["protocols"])
            and len({op["operation_id"] for op in ops}) == len(ops), "operation_manifest_binding_mismatch")
    exact = {}
    for op in ops:
        provenance = op["provenance"]
        key = provenance["dataset_id"]
        if (dataset_id(key) and provenance["provider"] == "data.go.kr" and op["protocol"] in {"REST", "SOAP"}
                and op["eligibility"]["status"] != "excluded" and op["transport"]["endpoint"]):
            exact[op["operation_id"]] = key
    return sha(data), exact


def eligible_ids(projection, exact, *, as_of, registry_sha, manifest_sha, latest_sha, contracts=None,
                 exact_success=None):
    inputs = projection["inputs"]
    require(inputs == {"registry": REGISTRY, "registry_source_sha256": registry_sha,
                       "operation_manifest": OPERATIONS, "operation_manifest_sha256": manifest_sha,
                       "latest_verification": LATEST, "latest_verification_sha256": latest_sha},
            "runtime_projection_binding_mismatch")
    clock = timestamp(projection["generated_at"])
    fresh = projection["freshness"]["fresh_days"]
    require(clock == timestamp(projection["freshness"]["as_of"]) <= as_of and type(fresh) is int and 0 < fresh <= 365,
            "runtime_projection_clock_mismatch")
    operations = {item["identity_key"]: item for item in projection["operations"]}
    require(len(operations) == len(projection["operations"]), "duplicate_projection_operation")
    if contracts is not None:
        contracts.update((op["operation_manifest_id"], (op["dataset_id"], op["contract_sha256"], op["contract_complete"]))
                         for op in operations.values() if op["operation_manifest_id"] in exact)
    seen, covered = set(), {}
    for item in projection["current_evidence"]:
        identity = item["identity_key"]
        require(identity not in seen, "duplicate_current_evidence")
        seen.add(identity)
        if item["disposition"] != "eligible":
            continue
        op = operations[identity]
        verified = timestamp(item["verified_at"])
        require(clock - timedelta(days=fresh) <= verified <= clock and item["status"] == "verified"
                and item["contract_sha256"] == op["contract_sha256"] and op["contract_complete"] is True
                and item["dataset_id"] == op["dataset_id"], "eligible_evidence_mismatch")
        key = exact.get(op["operation_manifest_id"])
        if key is not None:
            require(op["source_id"] == SOURCE and key == op["dataset_id"], "eligible_operation_identity_mismatch")
            if verified >= as_of - timedelta(days=fresh):
                covered[key] = max(verified, covered.get(key, verified))
                if exact_success is not None:
                    exact_success[op["operation_manifest_id"]] = verified
    return clock, fresh, covered


def collector(archive_bytes, evidence, producer, as_of):
    proof = evidence["observation"]
    attempt = proof["run_attempt"]
    observed_at = timestamp(proof["observed_at"])
    require(proof["schema_version"] == "datapan.upstream-catalogue-admission-envelope.v1"
            and proof["repository"] == "StatPan/datapan-registry" and proof["producer_run_id"] == producer
            and re.fullmatch(r"[1-9][0-9]*", producer) and type(attempt) is int and attempt > 0
            and proof["event"] in {"schedule", "workflow_dispatch"}
            and proof["artifact_name"] == f"upstream-catalog-refresh-{producer}"
            and proof["archive_sha256"] == proof["artifact_digest_sha256"] == sha(archive_bytes)
            and proof["archive_size_bytes"] == proof["artifact_size_bytes"] == len(archive_bytes),
            "producer_archive_binding_mismatch")
    started, job, created, finished, ended, expires = (timestamp(proof[field]) for field in (
        "run_started_at", "observe_job_started_at", "artifact_created_at", "observe_job_completed_at",
        "run_completed_at", "artifact_expires_at"))
    require(started <= job <= observed_at <= created <= finished <= ended <= as_of and created < expires,
            "producer_clock_mismatch")
    with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
        zip_members(archive, MEMBERS)
        refresh_bytes = archive.read("upstream-refresh-evidence.json")
        refresh = load(refresh_bytes)
        work = load(archive.read("upstream-refresh-work-packet.json"))
        diff_bytes = archive.read("catalog-diff.json")
        diff = load(diff_bytes)
        rows_bytes = archive.read("candidate.registry.json")
    refresh_sha = sha(refresh_bytes)
    observation = sha(json.dumps([producer, attempt, refresh_sha], separators=(",", ":")).encode())
    require(observation == proof["observation_id"] == evidence["key"]["observation_id"]
            and refresh_sha == proof["refresh_evidence_sha256"]
            and proof["observed_at"] == refresh["observed_at"] == work["observed_at"]
            and refresh["schema_version"] == "datapan.upstream-refresh-evidence.v1"
            and work["schema_version"] == "datapan.upstream-refresh-work-packet.v1"
            and refresh["source_id"] == work["source_id"] == SOURCE
            and refresh["snapshot"]["path"] == work["snapshot"] == diff["new"]
            and refresh["diff"]["path"] == work["diff"] and refresh["diff"]["sha256"] == sha(diff_bytes)
            and refresh["snapshot"]["sha256"] == proof["list_sha256"] == sha(rows_bytes)
            and refresh["snapshot"]["bytes"] == len(rows_bytes), "producer_observation_binding_mismatch")
    collection = refresh["collection"]
    require(collection["succeeded"] is True and collection.get("complete") is not False
            and diff["provider"] == "data.go.kr" and diff["limit"] == 0 and diff["truncated"] is False,
            "producer_partial_or_sampled")
    rows = by_id(load(rows_bytes))
    require(openapi_ids(rows) and refresh["snapshot"]["records"] == diff["counts"]["new"] == len(rows),
            "observed_count_mismatch")
    return rows, proof, ended, refresh["baseline"]


def repair_unicode(value):
    # The producer can emit escaped lone surrogates. Match the reconcile wire normalization.
    if isinstance(value, str):
        return re.sub(r"[\ud800-\udfff]", "�", value)
    if isinstance(value, list):
        return [repair_unicode(item) for item in value]
    if isinstance(value, dict):
        return {key: repair_unicode(item) for key, item in value.items()}
    return value


def attempted(item):
    if item.get("error") or item.get("detail_sha256"):
        return True
    return (item["disposition"] not in {"retry_pending", "unsupported_coverage"}
            and item.get("reason") != "unsupported_detail_kind")


def classify(items, observed):
    buckets = {"listed": {}, "omitted": {}}
    retry, unknown = {"listed": [], "omitted": []}, {"listed": [], "omitted": []}
    unresolved = set()
    for key, item in sorted(items.items()):
        disposition = item["disposition"]
        if disposition in {"verified_update", "verified_unchanged", "checked_retained"}:
            continue
        unresolved.add(key)
        scope = "listed" if key in observed else "omitted"
        reason = item.get("reason")
        known = isinstance(reason, str) and reason in REASONS
        if not known:
            unknown[scope].append(key)
        if disposition == "retry_pending":
            retry[scope].append(key)
        if not attempted(item):
            continue
        buckets[scope].setdefault(reason if known else "unknown_reason", []).append(key)
    result = {}
    for scope, groups in buckets.items():
        result[scope] = {
            "unverified_count": sum(map(len, groups.values())),
            "by_reason": {reason: {"count": len(ids), "ids": ids} for reason, ids in groups.items()},
            "retry_pending_count": len(retry[scope]), "retry_pending_ids": retry[scope],
            "unknown_reason_count": len(unknown[scope]), "unknown_reason_ids": unknown[scope],
        }
    return unresolved, result


def reconciliation(evidence, promotion_bytes, candidate_bytes, read_detail, observed, base_hashes, head_hashes,
                   base_sha, producer_end, as_of):
    policy = evidence["key"]["policy"]
    require(policy in {f"catalogue-reconcile-v{n}" for n in (6, 7, 8, 9)}
            and evidence["status"] == "pending" and evidence.get("reason") is None
            and evidence["key"]["canonical_sha256"] == base_sha
            and evidence["list_completeness"] == "unknown" and evidence["list_integrity"] == "count_matched",
            "reconciliation_incomplete_or_binding_mismatch")
    items = evidence["per_id"]
    actions, dispositions, errors = Counter(), Counter(), Counter()
    audited = {}
    for key, item in items.items():
        action, disposition = item["list_diff"], item["disposition"]
        require(dataset_id(key) and action in ACTIONS and disposition in DISPOSITIONS
                and type(item.get("error", False)) is bool
                and ((action == "possibly_removed") == (key not in observed))
                and ((action == "added") == (key not in base_hashes))
                and (disposition != "checked_retained" or action == "possibly_removed")
                and (action != "possibly_removed" or not disposition.startswith("verified_")),
                "reconciliation_identity_or_disposition_mismatch")
        actions[action] += 1
        dispositions[disposition] += 1
        if item.get("error"):
            errors[item["reason"]] += 1
        address = item.get("detail_sha256")
        if address is None:
            require(not disposition.startswith("verified_") and disposition != "checked_retained"
                    and "detail_kind" not in item and "verified_at" not in item, "verified_detail_missing")
            continue
        require(hex_digest(address), "invalid_detail_address")
        data = read_detail(address)
        require(sha(data) == address, "detail_digest_mismatch")
        detail = load(data)
        checked = timestamp(item["verified_at"])
        expected = sha(encode([policy, evidence["key"]["observation_id"], action,
                               repair_unicode(observed.get(key))]))
        require(detail["identity"] == key and detail["verified_at"] == item["verified_at"]
                and detail["detail"]["kind"] == item["detail_kind"] and detail["fingerprint"] == expected
                and producer_end <= checked <= as_of, "detail_identity_or_clock_mismatch")
        if disposition.startswith("verified_"):
            valid_kind = {"REST": "rest", "SOAP": "soap", "LINK": "link"}.get(raw(observed[key])["api_type"])
            require(valid_kind is not None and item["detail_kind"] == valid_kind, "verified_detail_kind_mismatch")
        audited[key] = checked

    listed = observed.keys() & items.keys()
    require({key for key, item in items.items() if item["list_diff"] == "added"} == observed.keys() - base_hashes.keys()
            and {key for key, item in items.items() if item["list_diff"] == "possibly_removed"} == base_hashes.keys() - observed.keys()
            and dict(actions) == evidence["counts"] and dict(dispositions) == evidence["dispositions"]
            and dict(errors) == evidence["errors_by_class"] and sum(errors.values()) == evidence["errors"]
            and len(observed) - len(listed) == evidence["stable_not_revalidated"]
            and dispositions["retry_pending"] == evidence["pending"], "reconciliation_accounting_mismatch")
    diff = load(promotion_bytes)
    updates = {key for key, item in items.items() if item["disposition"] == "verified_update"}
    wire = evidence["promotion_counts"]
    require(diff.keys() == updates and evidence["promotion_rows"] == len(diff)
            and evidence["promotion_diff_bytes"] == len(promotion_bytes)
            and wire == {"added": sum(items[key]["list_diff"] == "added" for key in updates),
                         "changed": sum(items[key]["list_diff"] == "changed" for key in updates),
                         "verified": len(updates), "holds": dispositions["needs_review"],
                         "pending": dispositions["retry_pending"]}, "promotion_accounting_mismatch")
    require(sha(candidate_bytes) == evidence["candidate_sha256"], "promotion_candidate_digest_mismatch")
    candidate = row_hashes(candidate_bytes)
    require(base_hashes.keys() <= candidate.keys()
            and {key for key, value in candidate.items() if value != base_hashes.get(key)} == updates,
            "promotion_candidate_row_set_mismatch")
    pending = []
    for key, delta in diff.items():
        item = items[key]
        require(set(delta) == {"before", "after", "detail", "verified_at"}
                and delta["before"] == base_hashes.get(key) and delta["after"] == candidate[key]
                and delta["before"] != delta["after"] and delta["detail"] == item["detail_sha256"]
                and delta["verified_at"] == item["verified_at"], "promotion_row_binding_mismatch")
        if delta["after"] != head_hashes.get(key):
            pending.append(audited[key])
    unresolved, v3 = classify(items, observed)
    v2 = {"state": "partial" if dispositions["retry_pending"] else "verified_batch",
          "target_max_age_seconds": 86400, "verified_update_count": len(updates),
          "reflected_count": len(updates) - len(pending),
          "verified_pending_count": len(pending) if not dispositions["retry_pending"] else None,
          "known_verified_pending_count": len(pending),
          "oldest_verified_pending_age_seconds": int((as_of - min(pending)).total_seconds())
          if pending and not dispositions["retry_pending"] else None}
    listed_attempted = sum(attempted(items[key]) for key in listed)
    omitted_attempted = sum(attempted(item) for key, item in items.items() if key not in listed)
    v3.update(target_listed_unverified_count=0, evaluated_or_queued_count=len(items),
              listed_evaluated_count=listed_attempted, listed_not_attempted_count=len(listed) - listed_attempted,
              listed_evaluated_fraction=round(listed_attempted / len(observed), 8),
              omitted_evaluated_count=omitted_attempted, omitted_not_attempted_count=len(items) - len(listed) - omitted_attempted,
              listed_not_revalidated_count=len(observed) - len(listed),
              state="partial" if dispositions["retry_pending"] else "evaluated_subset")
    return unresolved, wire["added"], v2, v3


def row_hashes(data):
    return {key: sha(encode(row)) for key, row in by_id(load(data)).items()}


@contextmanager
def shadow_files(path, evidence_pin, promotion_pin, bundle_pin=None):
    if bundle_pin is None:
        require(path.is_dir() and not path.is_symlink() and not (path / "details").is_symlink(),
                "invalid_shadow_directory")
        yield pinned(path / "evidence.json", evidence_pin), pinned(path / "promotion-diff.json", promotion_pin), read(
            path / "candidate.registry.json"), (
            lambda key: read(path / "details" / f"{key}.json", 8 * 1024 * 1024))
    else:
        with zipfile.ZipFile(BytesIO(pinned(path, bundle_pin))) as archive:
            shadow_zip_members(archive)
            evidence, promotion = (archive.read(name) for name in ("evidence.json", "promotion-diff.json"))
            require(sha(evidence) == evidence_pin and sha(promotion) == promotion_pin, "shadow_input_digest_mismatch")

            def detail(key):
                name = f"details/{key}.json"
                require(archive.getinfo(name).file_size <= 8 * 1024 * 1024, "detail_size_invalid")
                return archive.read(name)

            yield evidence, promotion, archive.read("candidate.registry.json"), detail


def snapshot(source, args):
    as_of = timestamp(args.as_of)
    revision, base = source.revision(args.revision), source.revision(args.base_revision)
    require(source.clock(revision) <= as_of and source.clock(base) <= as_of, "registry_revision_after_as_of")
    release = load(source.blob(revision, "manifest.json"))
    registry_bytes = source.registry(revision, manifest=release)
    head_sha = sha(registry_bytes)
    manifest_sha, exact = operation_index(source, revision, release, registry_bytes)
    head_hashes = row_hashes(registry_bytes)
    del registry_bytes
    require(set(exact.values()) <= head_hashes.keys(), "operation_dataset_not_in_registry")
    projection = load(source.asset(revision, release, PROJECTION))
    validate_schema(source, revision, release, "current-runtime-evidence-projection", projection)
    clock, fresh, eligible = eligible_ids(projection, exact, as_of=as_of, registry_sha=head_sha, manifest_sha=manifest_sha,
                                   latest_sha=sha(source.asset(revision, release, LATEST)))
    del projection
    base_bytes = source.registry(base)
    base_sha, base_hashes = sha(base_bytes), row_hashes(base_bytes)
    del base_bytes
    with shadow_files(args.shadow, args.evidence_sha256, args.promotion_sha256, args.shadow_sha256) as shadow:
        evidence = load(shadow[0])
        observed, proof, producer_end, producer_base = collector(pinned(args.list_archive, args.list_sha256), evidence, args.producer, as_of)
        producer_revision = source.revision(proof["head_sha"])
        require(source.clock(producer_revision) <= timestamp(proof["run_started_at"]), "producer_revision_after_start")
        producer_release = load(source.blob(producer_revision, "manifest.json"))
        producer_assets = [asset for asset in producer_release["artifacts"] if asset["path"] == REGISTRY]
        require(len(producer_assets) == 1 and producer_base["path"] == REGISTRY
                and all(producer_base[key] == producer_assets[0][key] for key in ("bytes", "sha256")),
                "producer_registry_baseline_mismatch")
        unresolved, added, v2, v3 = reconciliation(evidence, shadow[1], shadow[2], shadow[3], observed,
                                                     base_hashes, head_hashes, base_sha, producer_end, as_of)
    registered = ((set(exact.values()) & observed.keys()) - unresolved)
    verified = {key: eligible[key] for key in registered & eligible.keys()}
    denominator = len(observed)
    result = {
        "schema_version": REPORT_SCHEMA, "as_of": utc(as_of),
        "inputs": {"registry_revision": revision, "registry_sha256": head_sha, "base_revision": base,
                   "base_registry_sha256": base_sha, "producer_revision": producer_revision,
                   "producer_run_id": args.producer, "producer_run_attempt": proof["run_attempt"],
                   "observation_id": proof["observation_id"], "observed_at": proof["observed_at"],
                   "archive_sha256": args.list_sha256, "evidence_sha256": args.evidence_sha256,
                   "promotion_diff_sha256": args.promotion_sha256, "operation_manifest_sha256": manifest_sha,
                   "runtime_projection_as_of": utc(clock), "runtime_fresh_days": fresh, "reconciliation_policy": evidence["key"]["policy"]},
        "v1": {"target_fraction": 1, "state": "provisional_observed_coverage",
               "observed_openapi_ids": denominator, "verified_spec_ids": len(verified),
               "observed_verified_fraction": round(len(verified) / denominator, 8),
               "registered_not_known_failing_spec_ids": len(registered),
               "registered_not_known_failing_fraction": round(len(registered) / denominator, 8),
               "upstream_completeness": "unknown", "authoritative_coverage_fraction": None,
               "shadow_verified_update_list_diff_added_ids": added},
        "v2": v2, "v3": v3,
    }
    return result, verified, registered, set(observed), exact


def projection_history(source, current, prior):
    """Read every first-parent projection revision, not operator-selected waypoints."""
    now, final, registered, _, exact = current
    previous, initial, _, _, _ = prior
    start, end = (report["inputs"]["registry_revision"] for report in (previous, now))
    commits = source.git("rev-list", "--first-parent", "--max-count=257", end, f"^{start}").decode().splitlines()
    if (not commits or len(commits) > 256 or source.git("rev-parse", f"{commits[-1]}^1").decode().strip() != start
            or source.clock(end).astimezone(timezone.utc).date() != timestamp(now["as_of"]).date()):
        return None
    # Replay projection, source and manifest changes, including metadata-only promotions.
    revisions = source.git("rev-list", "--first-parent", "--reverse", f"{start}..{end}", "--",
                           REGISTRY, OPERATIONS, PROJECTION, LATEST).decode().splitlines()
    inputs = now["inputs"]
    fresh = inputs["runtime_fresh_days"]
    as_of, last_clock = timestamp(now["as_of"]), timestamp(previous["as_of"])
    midnight = as_of.replace(hour=0, minute=0, second=0, microsecond=0)
    if midnight - last_clock > timedelta(seconds=1):
        return None
    # Bind each projection to its own revision, not the final revision's bytes.
    # Reuse validated source/manifest only when the Git object identities and receipts match.
    source_cache = {}
    snapshots = []
    for revision in [start, *revisions]:
        clock = last_clock if revision == start else source.clock(revision)
        if revision != start and (not last_clock <= clock <= as_of or clock.date() != as_of.date()):
            return None
        release = load(source.blob(revision, "manifest.json"))
        receipts = [asset_receipt(release, path) for path in (REGISTRY, OPERATIONS, EXPECTED)]
        blob_ids = source.git("rev-parse", *(f"{revision}:{path}" for path in (REGISTRY, OPERATIONS, EXPECTED)))
        cache_key = (blob_ids, tuple((receipt["sha256"], receipt["bytes"]) for receipt in receipts))
        if cache_key not in source_cache:
            registry = source.registry(revision, manifest=release)
            source_cache[cache_key] = operation_index(source, revision, release, registry)
            del registry
        manifest_sha, exact = source_cache[cache_key]
        projection = load(source.asset(revision, release, PROJECTION))
        validate_schema(source, revision, release, "current-runtime-evidence-projection", projection)
        contracts, successes = {}, {}
        _, window, eligible = eligible_ids(projection, exact, as_of=clock, registry_sha=receipts[0]["sha256"],
                                           manifest_sha=manifest_sha, latest_sha=sha(source.asset(revision, release, LATEST)),
                                           contracts=contracts, exact_success=successes)
        if window != fresh:
            return None
        covered = {key: eligible[key] for key in registered & eligible.keys()}
        snapshots.append((clock, covered, contracts, successes))
        last_clock = clock
    # Require unchanged exact operation contracts for every contributing dataset at every step.
    # A metadata change outside those contributors does not reset the series.
    stable = dict(snapshots[0][2])
    for _, _, contracts, _ in snapshots[1:]:
        stable = {key: contract for key, contract in stable.items() if contracts.get(key) == contract}
    steps = []
    for clock, covered, _, successes in snapshots:
        stable_covered = {}
        for operation in stable.keys() & successes.keys():
            key = stable[operation][0]
            if key in registered:
                verified = successes[operation]
                stable_covered[key] = max(verified, stable_covered.get(key, verified))
        if stable_covered != covered:
            return None
        steps.append((clock, covered))
    if steps[0][1] != initial or set(final) - steps[-1][1].keys():
        return None
    steps.append((as_of, final))
    return evidence_transitions(initial, steps[1:], fresh, revisions)


def evidence_transitions(initial, steps, fresh_days, revisions):
    added, aged_out, other_losses = set(), set(), set()
    previous = initial
    for clock, new in steps:
        added.update(new.keys() - previous.keys())
        for key in previous.keys() - new.keys():
            losses = aged_out if previous[key] < clock - timedelta(days=fresh_days) else other_losses
            losses.add(key)
        previous = new
    return {"gross_new_verified_ids_per_day": len(added), "aged_out_verified_ids_per_day": len(aged_out),
            "other_verified_ids_lost_per_day": len(other_losses), "projection_revisions": revisions}


def movements(current, prior=None, source=None):
    fields = (("observed_verified_fraction", "v1"), ("verified_pending_count", "v2"),
              ("oldest_verified_pending_age_seconds", "v2"))
    metrics = dict(comparable_prior_as_of=None, verified_ids_added_since_prior=None,
                   verified_ids_lost_since_prior=None, net_verified_ids_delta=None,
                   gross_new_verified_ids_per_day=None, aged_out_verified_ids_per_day=None,
                   other_verified_ids_lost_per_day=None, projection_revisions=None,
                   listed_unverified_count_delta=None, omitted_unverified_count_delta=None,
                   listed_unverified_by_reason_delta=None, omitted_unverified_by_reason_delta=None,
                   **{f"{key}_delta": None for key, _ in fields})
    if prior is None:
        return metrics
    report, verified, registered, observed, _ = current
    previous, prior_verified, prior_registered, prior_observed, _ = prior
    now, then = timestamp(report["as_of"]), timestamp(previous["as_of"])
    require(then < now and timestamp(previous["inputs"]["observed_at"]) < timestamp(report["inputs"]["observed_at"]),
            "prior_snapshot_not_earlier")
    if ((now.date() - then.date()).days != 1 or observed != prior_observed
            or report["v3"]["state"] != previous["v3"]["state"] or report["v3"]["state"] == "partial"):
        return metrics
    metrics["comparable_prior_as_of"] = previous["as_of"]
    metrics["verified_ids_added_since_prior"] = len(verified.keys() - prior_verified.keys())
    metrics["verified_ids_lost_since_prior"] = len(prior_verified.keys() - verified.keys())
    metrics["net_verified_ids_delta"] = len(verified) - len(prior_verified)
    if source is not None and registered == prior_registered:
        metrics.update(projection_history(source, current, prior) or {})

    def delta(new, old):
        return round(new - old, 8) if new is not None and old is not None else None

    for key, field in fields:
        metrics[f"{key}_delta"] = delta(report[field][key], previous[field][key])
    for scope in ("listed", "omitted"):
        metrics[f"{scope}_unverified_count_delta"] = delta(report["v3"][scope]["unverified_count"],
                                                             previous["v3"][scope]["unverified_count"])
        current_reasons = report["v3"][scope]["by_reason"]
        previous_reasons = previous["v3"][scope]["by_reason"]
        metrics[f"{scope}_unverified_by_reason_delta"] = {
            reason: current_reasons.get(reason, {}).get("count", 0) - previous_reasons.get(reason, {}).get("count", 0)
            for reason in current_reasons.keys() | previous_reasons.keys()
        }
    return metrics


def add_inputs(parser, prefix=""):
    for name in ("as-of", "revision", "base-revision", "producer", "list-archive", "list-sha256", "shadow",
                 "evidence-sha256", "promotion-sha256", "shadow-sha256"):
        parser.add_argument(f"--{prefix}{name}", type=Path if name in {"list-archive", "shadow"} else str,
                            required=not prefix and name != "shadow-sha256")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_inputs(parser)
    add_inputs(parser, "prior-")
    args = parser.parse_args()
    try:
        source = GitSource(ROOT)
        current = snapshot(source, args)
        result = current[0]
        prior_inputs = {key.removeprefix("prior_"): value for key, value in vars(args).items() if key.startswith("prior_")}
        prior = None
        if any(value is not None for value in prior_inputs.values()):
            require(all(value is not None for key, value in prior_inputs.items() if key != "shadow_sha256"),
                    "prior_snapshot_inputs_incomplete")
            prior = snapshot(source, argparse.Namespace(**prior_inputs))
        result["movement"] = movements(current, prior, source)
        if prior is not None:
            result["prior_inputs"] = {"as_of": prior[0]["as_of"], **prior[0]["inputs"]}
    except InputError as exc:
        print(f"Registry vision metrics rejected: {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError, RecursionError,
            subprocess.SubprocessError, zipfile.BadZipFile, NotImplementedError):
        print("Registry vision metrics rejected: invalid_or_unavailable_input", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(encode(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
