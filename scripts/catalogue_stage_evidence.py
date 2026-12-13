#!/usr/bin/env python3
"""Evaluate an independently SHA-256-pinned, offline successor catalogue capture.

Input is a normalized evidence envelope, not a new producer format. An evidence
custodian supplies the expected digest out of band after authenticating the native
attempts, artifact bytes, dispatch inputs, Git membership/ref observations and
anonymous read-back. The digest does not authenticate a capture on its own. Fields
named *_sha256 are native byte digests, except receipt links (canonical JSON SHA-256).
No native capture adapter, network access, checkout, persistence or recovery action
is performed here. In particular a green watchdog run is not a durable Health receipt.

Envelope: schema_version, namespace (live|fixture), as_of, policy, last_good and
chronological cycles. Each cycle has scheduled_at, stages (keyed by stage), and
optional recovery (ordered exact attempts). Each stage has run (GitHub REST-shaped
metadata), optional artifact, and optional receipt. Artifact metadata belongs to
that exact attempt; a Git-backed Health/ACK receipt can outlive the Actions artifact.
Run updated_at is the latest captured activity or terminal timestamp. `scheduled_at`
is supplied by the capture custodian; it is not inferred from successful runs.
Omitted slots between the first and last supplied slot are reported as missing;
no completeness inference is made before or after those bounds. Only the initial
shadow slice and unchanged-base promotion are admitted by this capture version.
The promotion artifact and Git-backed Health member are successor evidence
interfaces, not assertions that current workflows already emit these members.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha1, sha256
import json
from pathlib import Path
import re

SCHEMA = "datapan.catalogue-stage-capture.v1"
REPO = "StatPan/datapan-registry"
SOURCE = "data_go_kr"
POLICY = "catalogue-reconcile-v9"
WORKFLOWS = {
    "collector": "upstream-catalog-refresh.yml",
    "shadow": "catalogue-reconcile-shadow.yml",
    "promotion": "catalogue-verified-promotion.yml",
    "publication": "huggingface-distribution.yml",
    "ack": "canonical-update-publication-ack.yml",
    "health": "upstream-catalogue-health.yml",
}
CHAIN = tuple(WORKFLOWS)[:-1]
LIMITS = {
    key: timedelta(minutes=minutes)
    for key, minutes in zip(WORKFLOWS, (120, 120, 150, 150, 90, 90), strict=True)
}
COLLECTOR_SLOTS = {(2, 17), (8, 37), (14, 49), (20, 17)}
FRESHNESS = timedelta(hours=24)
MAX_RECOVERY = 2
MAX_CAPTURE = 4 << 20
ACK_REF = "refs/heads/automation/catalogue-ack/"
HEALTH_REF = "refs/heads/automation/catalogue-stage-health"
READBACK_STEPS = {"Publish two-phase immutable distribution", "Verify published pointer anonymously"}


class InvalidEvidence(ValueError):
    """Malformed evidence or a disagreement between independently captured identities."""


def require(condition, reason):
    if not condition:
        raise InvalidEvidence(reason)


def obj(value):
    require(isinstance(value, dict), "expected_object")
    return value


def array(value):
    require(isinstance(value, list), "expected_array")
    return value


def integer(value, minimum=1):
    require(type(value) is int and value >= minimum, "invalid_integer")
    return value


def text(value):
    require(isinstance(value, str) and bool(value), "invalid_string")
    return value


def hex_id(value, size=64):
    require(re.fullmatch(f"[0-9a-f]{{{size}}}", text(value)), "invalid_digest")
    return value


def instant(value):
    require(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", text(value)),
            "invalid_utc_time")
    return datetime.fromisoformat(value)


def wire(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def exact(value, expected):
    """JSON equality without Python's bool/number coercions."""
    return wire(value) == wire(expected)


def seal(value):
    return sha256(wire(value)).hexdigest()


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_key")
        result[key] = value
    return result


def invalid_constant(_value):
    raise InvalidEvidence("invalid_json_constant")


def observation_id(run, evidence_sha256):
    # Exact preimage used by upstream_catalogue_handoff.admission_id.
    return seal([str(run[0]), run[1], evidence_sha256])


def run_identity(run):
    return integer(run["id"]), integer(run["run_attempt"])


def release(value):
    require(obj(value).keys() == {"source_sha", "manifest_sha256", "payload_revision", "pointer_revision"},
            "invalid_release_identity")
    for key, digest in value.items():
        hex_id(digest, 64 if key == "manifest_sha256" else 40)
    return value


def run_record(value, stage, after, as_of, retry_of=None):
    run = obj(value["run"])
    identity = run_identity(run)
    events = {"schedule"} if stage in {"collector", "health"} else {"workflow_dispatch"}
    if stage == "ack":
        events.add("schedule")
    require(run["path"] == f".github/workflows/{WORKFLOWS[stage]}" and run["event"] in events
            and run["head_branch"] == "main" and obj(run["repository"])["full_name"] == obj(run["head_repository"])["full_name"] == REPO,
            "workflow_identity_mismatch")
    hex_id(run["head_sha"], 40)
    created, updated = instant(run["created_at"]), instant(run["updated_at"])
    require(created <= updated <= as_of, "workflow_time_mismatch")
    rerun = retry_of is not None and run["id"] == retry_of["id"]
    if rerun:
        require(run["created_at"] == retry_of["created_at"] and run["head_sha"] == retry_of["head_sha"]
                and run["event"] == retry_of["event"], "rerun_identity_drift")
    else:
        require(after <= created, "workflow_time_mismatch")
    if run["status"] == "queued":
        require(run["run_started_at"] is None, "queued_run_already_started")
        started = instant(value["attempt_queued_at"]) if rerun and "attempt_queued_at" in value else after if rerun else created
        require(created <= started <= updated, "workflow_queue_time_mismatch")
    else:
        started = instant(run["run_started_at"])
        require(created <= started <= updated, "workflow_start_mismatch")
    if rerun:
        require(after <= started, "workflow_time_mismatch")
    require((run["status"] in {"queued", "in_progress"} and run["conclusion"] is None)
            or (run["status"] == "completed" and run["conclusion"] in
                {"success", "failure", "cancelled", "timed_out", "skipped", "action_required", "startup_failure"}),
            "workflow_status_mismatch")
    return run, identity, started if rerun else created, started, updated


def artifact_name(stage, identity):
    run_id, attempt = identity
    return {
        "collector": f"upstream-catalog-refresh-{run_id}",
        "shadow": f"catalogue-shadow-{run_id}-{attempt}",
        "promotion": f"catalogue-promotion-stage-{run_id}-{attempt}",
        "publication": "huggingface-registry-publication-receipts",
    }.get(stage)


def native_artifact(stage, value, identity, seen):
    artifact = obj(value["artifact"])
    key = ("artifact", integer(artifact["id"]))
    require(key not in seen, "artifact_identity_replayed")
    seen.add(key)
    integer(artifact["size_in_bytes"])
    digest = hex_id(artifact["sha256"])
    require(artifact["name"] == artifact_name(stage, identity) and exact(artifact["run"], list(identity))
            and artifact["digest"] == f"sha256:{digest}" and artifact["archived"] is True,
            "artifact_identity_mismatch")
    return digest


def git_digest(kind, raw):
    return sha1(f"{kind} {len(raw)}\0".encode() + raw).hexdigest()


def durable(value, path, ref, *, parent=None):
    # The authenticated capture attests the ref, commit -> tree -> member and the
    # member payload. These are not inferred from a successful Actions result.
    proof = obj(value)
    require(proof["ref"] == ref and proof["path"] == path and proof["ref_target"] == proof["commit"],
            "durable_ref_mismatch")
    for key in ("commit", "tree", "blob"):
        hex_id(proof[key], 40)
    commit = text(proof["commit_utf8"]).encode()
    headers, separator, _ = commit.partition(b"\n\n")
    require(separator and git_digest("commit", commit) == proof["commit"], "durable_commit_mismatch")
    rows = headers.splitlines()
    require([row for row in rows if row.startswith(b"tree ")] == [f"tree {proof['tree']}".encode()],
            "durable_commit_tree_mismatch")
    if parent is not None:
        require([row for row in rows if row.startswith(b"parent ")] == [f"parent {parent}".encode()],
                "durable_parent_mismatch")
    # These small dedicated receipt trees contain one regular file.
    tree = f"100644 {path}\0".encode() + bytes.fromhex(proof["blob"])
    require(git_digest("tree", tree) == proof["tree"], "durable_tree_member_mismatch")
    body = obj(proof["body"])
    # Normalized durable member must retain exact on-disk JSON serialization.
    raw = text(proof["body_utf8"]).encode()
    require(exact(json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=invalid_constant), body)
            and sha256(raw).hexdigest() == proof["body_sha256"], "durable_member_mismatch")
    require(git_digest("blob", raw) == proof["blob"], "durable_blob_mismatch")
    return body


def validate_collector(receipt, identity, started, updated, artifact):
    evidence = hex_id(receipt["refresh_evidence_sha256"])
    observed = instant(receipt["observed_at"])
    require(receipt["status"] in {"no_change", "material_change"}
            and started - timedelta(minutes=5) <= observed <= updated
            and receipt["observation_id"] == observation_id(identity, evidence)
            and receipt["archive_sha256"] == artifact, "collector_observation_mismatch")
    hex_id(receipt["list_sha256"])
    return {"id": receipt["observation_id"], "observed_at": receipt["observed_at"],
            "evidence_sha256": evidence, "archive_sha256": artifact, "collector_run": identity}


def validate_shadow(receipt, run, collector, info, artifact, as_of):
    run_id, attempt = info["collector_run"]
    require(run["display_title"] == f"Catalogue {run_id} / resume 0"
            and exact(obj(receipt["observation"]), {
                "producer_run_id": str(run_id), "run_attempt": attempt, "observed_at": collector["observed_at"],
                "archive_sha256": collector["archive_sha256"], "list_sha256": collector["list_sha256"],
                "refresh_evidence_sha256": info["evidence_sha256"], "observation_id": info["id"],
            }), "shadow_observation_mismatch")
    key = obj(receipt["key"])
    require(key["policy"] == POLICY and key["observation_id"] == info["id"], "shadow_policy_or_observation_mismatch")
    hex_id(key["canonical_sha256"])
    if as_of - instant(info["observed_at"]) > FRESHNESS:
        raise StageFault("observation_expired")
    require(receipt["archive_sha256"] == artifact, "shadow_artifact_mismatch")
    if receipt["list_integrity"] != "count_matched" or receipt["list_completeness"] == "incomplete":
        raise StageFault("incomplete_source")
    require(receipt["list_completeness"] in {"unknown", "complete"}, "invalid_list_completeness")
    for key in ("candidate_sha256", "promotion_diff_sha256"):
        hex_id(receipt[key])
    integer(receipt["promotion_rows"], 0)
    integer(obj(receipt["dispositions"]).get("needs_review", 0), 0)
    integer(receipt["pending"], 0)


def validate_promotion(receipt, run, shadow, shadow_run, info, last_good, artifact):
    before, after = hex_id(receipt["base_sha"], 40), hex_id(receipt["main_sha"], 40)
    base_digest, main_digest = map(hex_id, (receipt["base_registry_sha256"], receipt["main_registry_sha256"]))
    admitted = integer(receipt["verified"], 0)
    require(run["display_title"] == f"Catalogue promote {shadow_run[0]} / attempt {shadow_run[1]}"
            and receipt["archive_sha256"] == artifact and exact(receipt["shadow_run"], list(shadow_run)) and receipt["dispatch_inputs"] == {
        "shadow_run": str(shadow_run[0]), "shadow_attempt": str(shadow_run[1]),
    } and receipt["observation_id"] == info["id"] and receipt["promotion_diff_sha256"] == shadow["promotion_diff_sha256"]
            and receipt["shadow_candidate_sha256"] == shadow["candidate_sha256"]
            and integer(receipt["holds"], 0) == shadow["dispositions"].get("needs_review", 0)
            and integer(receipt["pending"], 0) == shadow["pending"] and admitted <= shadow["promotion_rows"],
            "promotion_checkpoint_mismatch")
    if instant(receipt["output_at"]) - instant(info["observed_at"]) > FRESHNESS:
        raise StageFault("promotion_evidence_expired")
    if receipt["status"] == "pending_review":
        raise StageFault("pending_review")
    manifest = hex_id(receipt["manifest_sha256"])
    # Same-base promotion must reproduce the exact verified shadow delta.
    # A moved base requires re-composition evidence, outside this capture version.
    if base_digest != shadow["key"]["canonical_sha256"]:
        raise StageFault("promotion_base_changed")
    require(admitted == shadow["promotion_rows"] and main_digest == shadow["candidate_sha256"],
            "promotion_output_mismatch")
    if receipt["status"] == "no_change":
        require(admitted == 0 and before == after and base_digest == main_digest and receipt["landed"] is False,
                "no_change_modified_main")
        if last_good is None:
            raise StageFault("last_good_unavailable")
        require(receipt["last_good"] == last_good, "no_change_last_good_mismatch")
        if before == last_good["source_sha"]:
            require(manifest == last_good["manifest_sha256"], "no_change_manifest_mismatch")
        return "no_change_with_holds" if receipt["holds"] or receipt["pending"] else "no_change"
    require(receipt["status"] == "landed" and receipt["landed"] is True and admitted > 0
            and before != after and base_digest != main_digest
            and receipt["main_parent_sha"] == before and receipt["exact_verify_head_sha"] == after
            and receipt["exact_verify_status"] == "success"
            and receipt["commit_trailers"] == {"Catalogue-observation": info["id"],
                "Catalogue-slice": f"{shadow_run[0]}{shadow_run[1]:06d}", "Catalogue-manifest": manifest},
            "verified_landing_mismatch")
    require(last_good is None or after != last_good["source_sha"], "publication_replays_last_good")
    return "landed"


def validate_publication(receipt, run, promotion, artifact):
    value = release(receipt["publication"])
    require(receipt["schema_version"] == "datapan.registry-publication-receipt.v1"
            and receipt["status"] == "verified" and receipt["publication_status"] == "published"
            and receipt["anonymous_readback_status"] == "verified" and receipt["dataset"] == REPO
            and receipt["anonymous_revision"] == value["payload_revision"]
            and READBACK_STEPS <= set(array(receipt["succeeded_validate_steps"]))
            and run["display_title"] == f"Catalogue publication {value['source_sha']}"
            and receipt["archive_sha256"] == artifact and receipt["workflow_sha"] == run["head_sha"]
            and value["source_sha"] == promotion["main_sha"]
            and value["manifest_sha256"] == promotion["manifest_sha256"], "publication_lineage_mismatch")
    hex_id(receipt["receipt_sha256"])
    return value


def validate_ack(receipt, publication, publisher_run, run):
    value = publication["publication"]
    body = durable(receipt["durable"], "publication-ack.json", ACK_REF + value["source_sha"], parent=value["source_sha"])
    require(exact(body, {
        "schema_version": "datapan.catalogue-publication-ack.v1", "status": "read-back-confirmed",
        "publication": value, "receipt_sha256": publication["receipt_sha256"],
        "publisher_run_id": publisher_run[0], "publisher_attempt": publisher_run[1],
    }), "acknowledgement_lineage_mismatch")
    if run["event"] == "workflow_dispatch":
        require(run["display_title"] == f"Catalogue ack {publisher_run[0]} / attempt {publisher_run[1]}",
                "acknowledgement_dispatch_mismatch")


class StageFault(Exception):
    """Well-formed evidence reporting a stage that has not completed."""


RETRYABLE = {"workflow_failed", "missing_artifact", "missing_receipt"}


def check_stage(stage, entry, after, as_of, expected_input, seen, *, subject=None, retry_of=None, verify_receipt=None):
    if entry is None:
        if as_of - after < LIMITS[stage]:
            raise StageFault("awaiting_schedule" if stage in {"collector", "health"} else "awaiting_stage")
        raise StageFault("missing_schedule" if stage in {"collector", "health"} else "missing_run")
    run, identity, created, started, updated = run_record(obj(entry), stage, after, as_of, retry_of)
    require(identity not in seen, "workflow_attempt_replayed")
    seen.add(identity)
    if subject is not None:
        require(run["display_title"] == subject, f"{stage}_dispatch_mismatch")
    if stage == "collector":
        require(created - after < timedelta(hours=4), "collector_outside_schedule_window")
    if identity[1] != 1 and retry_of is None:
        raise StageFault("collector_rerun_not_unattended" if stage == "collector" else "unlinked_stage_rerun")
    receipt = None
    if entry.get("receipt") is not None:
        receipt = obj(entry["receipt"])
        require(exact(receipt["run"], list(identity)) and receipt["input_sha256"] == expected_input,
                "receipt_predecessor_mismatch")
        available = instant(receipt["output_at"])
        require(started <= available <= updated, "receipt_output_time_mismatch")
        if verify_receipt is not None:
            verify_receipt(receipt, run)
    if run["status"] != "completed":
        # Use actual progress time, not a polling/health heartbeat, and impose a
        # hard total deadline even if activity keeps moving.
        progress = instant(entry["last_progress_at"]) if "last_progress_at" in entry else started
        require(created <= progress <= updated, "invalid_progress_time")
        raise StageFault("hung" if as_of - progress >= LIMITS[stage] or as_of - created >= 2 * LIMITS[stage]
                         else "running")
    if run["conclusion"] == "skipped":
        raise StageFault("workflow_skipped")
    interrupted_publish = stage == "publication" and run["conclusion"] in {"failure", "cancelled", "timed_out"}
    if run["conclusion"] != "success" and not (interrupted_publish and entry.get("receipt")):
        raise StageFault("workflow_failed")
    artifact = None
    if artifact_name(stage, identity):
        if entry.get("artifact") is None:
            raise StageFault("missing_artifact")
        artifact = native_artifact(stage, entry, identity, seen)
    if receipt is None:
        raise StageFault("missing_durable_health" if stage == "health" else "missing_receipt")
    return receipt, run, identity, started, updated, artifact


def fault(slot, stage, reason, *, subject=None):
    # Scoped by observation when known; otherwise the expected collector slot is
    # the immutable subject. The run/attempt is intentionally not in the key.
    key = seal([SOURCE, subject or slot, stage, reason])
    return {"key": key, "stage": stage, "reason": reason, "owner": "StatPan/datapan-registry#659"}


def stage_title(stage, records, runs, entry):
    if stage == "shadow":
        return f"Catalogue {runs['collector'][0]} / resume 0"
    if stage == "promotion":
        run, attempt = runs["shadow"]
        return f"Catalogue promote {run} / attempt {attempt}"
    if stage == "publication":
        return f"Catalogue publication {records['promotion']['main_sha']}"
    if stage == "ack" and entry is not None:
        run, attempt = runs["publication"]
        run_value = obj(obj(entry)["run"])
        if "selected_publisher_run" in entry:
            require(exact(entry["selected_publisher_run"], [run, attempt]), "ack_selection_unproven")
        if run_value["event"] == "schedule":
            if entry.get("receipt") is None or run_value["conclusion"] != "success":
                require(exact(entry.get("selected_publisher_run"), [run, attempt]), "ack_selection_unproven")
            return "Recover publication acknowledgements"
        return f"Catalogue ack {run} / attempt {attempt}"
    return None


def evaluate_cycle(cycle, slot, as_of, last_good, seen_runs, seen_observations, fault_history, *, last_good_at=None):
    stages = obj(cycle["stages"])
    require(stages.keys() <= WORKFLOWS.keys(), "unknown_stage")
    recoveries = array(cycle.get("recovery", []))
    require(len(recoveries) <= MAX_RECOVERY, "recovery_budget_exhausted")
    next_recovery = 0
    slot = slot.isoformat()
    after = instant(slot)
    previous = seal([SCHEMA, SOURCE, POLICY, slot])
    records, runs, faults = {}, {}, []
    info, result, candidate = None, None, last_good
    blocked = False
    health_after = after

    def record(stage, reason):
        item = fault(slot, stage, reason, subject=info["id"] if info else None)
        if item["key"] not in fault_history:
            faults.append(item)
            fault_history.add(item["key"])
        return item["key"]

    for stage in CHAIN:
        if result in {"no_change", "no_change_with_holds"}:
            require(stages.get(stage) is None, "publication_claimed_for_no_change")
            continue
        if blocked:
            require(stages.get(stage) is None, "downstream_evidence_without_predecessor")
            continue
        entry = stages.get(stage)
        ready_after = after
        retry_of = None
        subject = stage_title(stage, records, runs, entry)
        verify_receipt = None
        if stage == "ack":
            def verify_receipt(receipt, run):
                validate_ack(receipt, records["publication"], runs["publication"], run)
        while True:
            try:
                receipt, run, identity, started, _, artifact = check_stage(
                    stage, entry, ready_after, as_of, previous, seen_runs, subject=subject,
                    retry_of=retry_of, verify_receipt=verify_receipt)
                if stage == "collector":
                    observed = validate_collector(receipt, identity, started, instant(receipt["output_at"]), artifact)
                    seen_observations.add(observed)
                    info = observed
                elif stage == "shadow":
                    validate_shadow(receipt, run, records["collector"], info, artifact, instant(receipt["output_at"]))
                elif stage == "promotion":
                    require(last_good_at is None or last_good_at <= started, "last_good_from_future_cycle")
                    result = validate_promotion(
                        receipt, run, records["shadow"], runs["shadow"], info, last_good, artifact)
                elif stage == "publication":
                    validate_publication(receipt, run, records["promotion"], artifact)
                elif stage == "ack":
                    result, candidate = "published", records["publication"]["publication"]
                records[stage], runs[stage] = receipt, identity
                previous, after = seal(receipt), instant(receipt["output_at"])
                break
            except StageFault as exc:
                reason = str(exc)
                key = record(stage, reason)
                if entry is not None:
                    activity = instant(entry["run"]["updated_at"])
                    if reason == "hung":
                        failed_run = entry["run"]
                        same_run = retry_of is not None and failed_run["id"] == retry_of["id"]
                        anchor = failed_run["created_at"]
                        if same_run:
                            anchor = failed_run["run_started_at"] or entry.get("attempt_queued_at", ready_after.isoformat())
                        run_created = instant(anchor)
                        progress = instant(entry["last_progress_at"]) if "last_progress_at" in entry else instant(failed_run["run_started_at"] or anchor)
                        activity = max(activity, min(progress + LIMITS[stage], run_created + 2 * LIMITS[stage]))
                    health_after = max(health_after, activity)
                elif reason in {"missing_schedule", "missing_run"}:
                    health_after = max(health_after, ready_after + LIMITS[stage])
                recovery = obj(recoveries[next_recovery]) if next_recovery < len(recoveries) else {}
                if recovery.get("stage") != stage:
                    blocked = True
                    break
                require(reason in RETRYABLE and entry is not None and stage != "collector", "unsafe_stage_recovery")
                failed = obj(entry["run"])
                failed_id = run_identity(failed)
                require(recovery["fault_key"] == key and exact(recovery["previous_run"], list(failed_id))
                        and integer(recovery["ordinal"]) == next_recovery + 1, "recovery_predecessor_mismatch")
                replacement = obj(recovery["attempt"])
                new = run_identity(obj(replacement["run"]))
                expected_attempt = failed_id[1] + 1 if new[0] == failed_id[0] else 1
                require(new[1] == expected_attempt, "invalid_recovery_attempt")
                # A known read-back can be recovered by ACK, never by publishing again.
                # A missing publication receipt is not proof that publishing did not happen.
                if stage == "publication":
                    require(reason == "workflow_failed" and failed["conclusion"] == "failure"
                            and entry.get("publish_step_started") is False, "publication_retry_unsafe")
                ready_after = max(after, instant(failed["updated_at"]))
                _, _, _, retry_start, _ = run_record(replacement, stage, ready_after, as_of, failed)
                # The clock used for expiry is the same one used for liveness.
                require(info is not None and retry_start - instant(info["observed_at"]) <= FRESHNESS,
                        "recovery_input_expired")
                next_recovery += 1
                entry = replacement
                retry_of = failed
                subject = stage_title(stage, records, runs, entry)
    require(next_recovery == len(recoveries), "orphaned_recovery_attempt")

    health_ok = False
    health_status = None
    health_persisted_at = None
    try:
        health, _, health_id, started, _, _ = check_stage(
            "health", stages.get("health"), max(after, health_after), as_of, previous, seen_runs)
        require(last_good_at is None or last_good_at <= started, "last_good_from_future_cycle")
        body = durable(health["durable"], "catalogue-stage-health.json", HEALTH_REF)
        promotion = records.get("promotion", {})
        health_status = "degraded" if blocked or promotion.get("holds") or promotion.get("pending") else "healthy"
        require(exact(body, {"schema_version": "datapan.catalogue-stage-health.v1", "status": health_status,
                         "run": list(health_id), "input_sha256": previous, "scheduled_at": slot,
                         "observation_id": info["id"] if info else None, "fault_keys": [item["key"] for item in faults],
                         "outcome": result if not blocked else "incomplete", "last_good": candidate}),
                "durable_health_state_mismatch")
        require(started <= instant(health["persisted_at"]) <= instant(health["output_at"]), "durable_health_time_mismatch")
        health_ok = True
        health_persisted_at = health["persisted_at"]
    except StageFault as exc:
        record("health", str(exc))
    complete = not blocked and health_ok
    return {
        "scheduled_at": slot, "outcome": result if complete else "incomplete", "health_verified": health_ok,
        "health_status": health_status,
        "observation": info, "stage_runs": runs, "verified_outcome": result,
        "acknowledged_release": candidate if result == "published" else None, "health_persisted_at": health_persisted_at, "faults": faults,
        "recovery_attempts": next_recovery, "verified_recoveries": next_recovery if complete else 0,
    }, candidate if complete else last_good


class Observations:
    """Count sources, not repeated bytes, attempts, or terminal checkpoints."""

    def __init__(self):
        self.runs = set()
        self.digests = set()
        self.archives = set()
        self.latest = datetime.min.replace(tzinfo=timezone.utc)

    def add(self, info):
        run_id = info["collector_run"][0]
        evidence = info["evidence_sha256"]
        archive = info["archive_sha256"]
        observed = instant(info["observed_at"])
        require(run_id not in self.runs and evidence not in self.digests and observed > self.latest,
                "source_observation_replayed")
        require(archive not in self.archives, "source_archive_replayed")
        self.runs.add(run_id)
        self.digests.add(evidence)
        self.archives.add(archive)
        self.latest = observed


def schedule_slots_between(start, end):
    day = start.replace(hour=0, minute=0)
    while day <= end:
        for hour, minute in sorted(COLLECTOR_SLOTS):
            slot = day.replace(hour=hour, minute=minute)
            if start < slot < end:
                yield slot
        if day.date() == end.date():
            break
        day += timedelta(days=1)


def evaluate(raw: bytes, *, expected_sha256: str) -> dict:
    """Fail closed across the whole capture; rejected histories cannot advance last-good."""
    last_good = None
    try:
        require(len(raw) <= MAX_CAPTURE, "capture_too_large")
        require(sha256(raw).hexdigest() == hex_id(expected_sha256), "capture_sha256_mismatch")
        value = obj(json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=invalid_constant))
        require(value["schema_version"] == SCHEMA and value["policy"] == POLICY
                and value["namespace"] in {"fixture", "live"}, "capture_contract_mismatch")
        as_of = instant(value["as_of"])
        last_good = release(value["last_good"]) if value["last_good"] is not None else None
        slots = array(value["cycles"])
        require(0 < len(slots) <= 64, "invalid_cycle_count")
        output, current, last_good_at = [], last_good, None
        prior = datetime.min.replace(tzinfo=timezone.utc)
        seen_runs, observations, fault_history = set(), Observations(), set()
        for cycle in slots:
            slot = instant(obj(cycle)["scheduled_at"])
            require((slot.hour, slot.minute) in COLLECTOR_SLOTS and not (slot.second or slot.microsecond)
                    and prior < slot <= as_of, "invalid_schedule_slot")
            if output:
                for missed in schedule_slots_between(prior, slot):
                    require(len(output) < 64, "capture_schedule_span_too_large")
                    missing, _ = evaluate_cycle({"stages": {}}, missed, as_of, current,
                                                seen_runs, observations, fault_history)
                    output.append(missing)
            prior = slot
            result, current = evaluate_cycle(cycle, slot, as_of, current, seen_runs, observations, fault_history,
                                             last_good_at=last_good_at)
            if result["outcome"] == "published":
                last_good_at = instant(result["health_persisted_at"])
            output.append(result)
            require(len(output) <= 64, "capture_schedule_span_too_large")
        completed = sum(row["outcome"] != "incomplete" for row in output)
        return {"accepted": True, "cycles": output, "last_good": current,
                "completed_evidence_cycles": completed,
                "live_evidence_cycles": completed if value["namespace"] == "live" else 0,
                "operational_completion": False}
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError) as exc:
        return {"accepted": False, "reason": str(exc) if isinstance(exc, InvalidEvidence) else "malformed_capture",
                "cycles": [], "last_good": last_good, "completed_evidence_cycles": 0, "live_evidence_cycles": 0,
                "operational_completion": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--expected-sha256", required=True, help="independent trusted digest of capture bytes")
    args = parser.parse_args(argv)
    try:
        with args.capture.open("rb") as stream:
            result = evaluate(stream.read(MAX_CAPTURE + 1), expected_sha256=args.expected_sha256)
    except OSError:
        parser.exit(2, "could not read capture\n")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
