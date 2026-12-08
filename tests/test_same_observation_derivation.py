from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import hashlib
import importlib.util
import io
import json
import pathlib
import pprint
import sys
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from datetime import timezone
from typing import Any
from unittest import mock
import shutil
import zipfile
from contextlib import contextmanager

import jsonschema


ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import upstream_catalogue_handoff as HANDOFF


def load_script(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DERIVATION = load_script("same_observation_derivation_tests", ROOT / "scripts/upstream_catalogue_derivation.py")
PROCESSOR = load_script("same_observation_processor_tests", ROOT / "scripts/process-upstream-catalogue-candidate.py")
PREPARATION = load_script("same_observation_preparation_tests", ROOT / "scripts/prepare-upstream-catalogue-derivation.py")
PROMOTION = load_script("same_observation_promotion_tests", ROOT / "scripts/run-canonical-update-promotion.py")
COMPOSER = load_script("same_observation_composer_tests", ROOT / "scripts/compose-upstream-catalogue-candidate.py")
FIXTURES = ROOT / "tests/fixtures/same-observation-derivation"
PROCESSOR_TESTS = load_script(
    "same_observation_processor_test_helpers",
    ROOT / "tests/test_process_upstream_catalogue_candidate.py",
)
WORKFLOW_REPLAY_TESTS = load_script(
    "same_observation_workflow_replay_helpers",
    ROOT / "tests/test_issue_761_quarantine_replay.py",
)
HEALTH_TESTS = load_script(
    "same_observation_health_test_helpers",
    ROOT / "tests/test_check_upstream_catalogue_health.py",
)


def read_json(path: pathlib.Path):
    return json.loads(path.read_text(encoding="utf-8"))


_USE_READBACK_MERGED = object()


def primary_pr_transport(
    readback: Mapping[str, Any],
    *,
    cli_state: str | None = None,
    rest_merged: Any = _USE_READBACK_MERGED,
    include_rest_merged: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split one normalized fixture into the two native GitHub response shapes."""
    state = cli_state or str(readback.get("state") or "")
    cli = {
        key: copy.deepcopy(readback.get(key))
        for key in (
            "number", "url", "body", "headRefName", "headRefOid",
            "baseRefName", "mergeCommit",
        )
    }
    cli["state"] = state
    merged = readback.get("merged") if rest_merged is _USE_READBACK_MERGED else rest_merged
    rest = {
        "state": "closed" if state in {"CLOSED", "MERGED"} else "open",
        "merged_at": "2026-10-01T00:00:00Z" if merged is True else None,
        "base": {
            "sha": readback.get("baseRefOid") or "0" * 40,
            "repo": {"full_name": readback.get("repository")},
        },
        "head": {
            "sha": readback.get("headRefOid"),
            "repo": {"full_name": readback.get("headRepository")},
        },
    }
    if include_rest_merged:
        rest["merged"] = merged
    return cli, rest


def actual_admission(checkpoint: dict, summary: dict) -> dict:
    original = summary["original_a"]
    reference = checkpoint["input_artifacts"][0]
    return {
        "producer_run_id": original["producer_run_id"],
        "run_attempt": original["producer_run_attempt"],
        "head_sha": original["producer_head_sha"],
        "artifact_id": original["producer_artifact_id"],
        "artifact_name": original["producer_artifact_name"],
        "artifact_digest_sha256": "a" * 64,
        "observed_at": original["observed_at"],
        "candidate_sha256": reference["candidate_sha256"],
        "refresh_evidence_sha256": reference["evidence_sha256"],
    }


def native_parent_reference(name: str, checkpoint: dict, original: dict) -> dict:
    evidence_bytes = (FIXTURES / f"native-b-{name}-enrichment.json").read_bytes()
    evidence = json.loads(evidence_bytes)
    return DERIVATION.processor_parent_reference(
        checkpoint,
        repository="StatPan/datapan-registry",
        original_observation=original,
        enrichment_evidence=evidence,
        enrichment_evidence_bytes=evidence_bytes,
    )


def native_c_journal() -> dict:
    fixture = read_json(FIXTURES / "native-merged-c-row.json")
    return {"records": [copy.deepcopy(fixture["journal_record"])]}


def synthetic_contribution(identity: str, endpoint: str) -> dict:
    operation = {
        "id": f"synthetic-operation-{identity}",
        "endpoint": endpoint,
        "source": {"system": "test-only synthetic fixture", "url": f"https://www.data.go.kr/data/{identity}/openapi.do"},
    }
    row = {
        "api_key": {"provider": "data.go.kr", "id": identity},
        "status": "enriched",
        "source_sha256": "c" * 64,
        "guide_sha256": None,
        "observed_guide_url": None,
        "observed_guide_url_sha256": None,
        "operations": [operation],
        "operations_sha256": DERIVATION.object_sha256([operation]),
        "source_provenance": {"system": "test-only synthetic fixture"},
    }
    return row


def synthetic_readback(
    *, generation_id: str, registry_sha256: str, registry_bytes: int,
    main_sha: str, merge_sha: str, pr_number: int, journal_ref_sha: str,
    manifest_sha256: str,
) -> tuple[dict, dict]:
    body = f"Synthetic test-only canonical merge fixture for {generation_id}; no remote PR exists."
    row = {
        "schema_version": "datapan.canonical-update-promotion-journal-record.v1",
        "status": "merged",
        "superseded_by": None,
        "candidate": {
            "repository": "StatPan/datapan-registry", "source_id": "data_go_kr",
            "scope": "aggregate_supported_catalog", "generation_id": generation_id,
            "registry_path": DERIVATION.SAFE_PATH, "registry_bytes": registry_bytes,
            "registry_sha256": registry_sha256, "manifest_sha256": manifest_sha256,
            "head_sha": "d" * 40,
        },
        "ownership": {
            "branch": f"automation/canonical-update/test-{pr_number}",
            "expected_head_sha": "d" * 40,
            "body": body,
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
        },
        "pr": {"number": pr_number, "state": "merged", "merge_commit_sha": merge_sha},
        "acknowledgements": [{
            "status": "merged", "observed_at": "2026-10-05T00:00:00Z",
            "source_sha": merge_sha, "manifest_sha256": manifest_sha256,
            "run_id": 99000000000 + pr_number, "run_attempt": 1,
            "run_url": f"https://github.com/StatPan/datapan-registry/actions/runs/{99000000000 + pr_number}/attempts/1",
        }],
        "test_only": True,
    }
    journal = {"records": [row], "test_only": True}
    readback = DERIVATION.canonical_parent_readback_reference(
        journal, journal_ref_sha=journal_ref_sha, record_index=0,
    )
    composition_baseline = {
        "main_sha": main_sha,
        "manifest_sha256": manifest_sha256,
        "registry_path": DERIVATION.SAFE_PATH,
        "registry_sha256": registry_sha256,
        "registry_bytes": registry_bytes,
    }
    return journal, {"readback": readback, "composition_baseline": composition_baseline}


def synthetic_bundle_checkpoint(
    template: dict, original: dict, envelope: dict, *, registry_bytes: bytes,
    evidence: dict, run_id: str, artifact_id: str,
) -> tuple[dict, dict[str, bytes]]:
    """Build a sealed synthetic B output from native A identity; never provider proof."""
    generation_id, inputs = PROCESSOR.generation_identity(
        original["source_id"], original["source_scope"], original["original_baseline_sha256"],
        original["candidate_sha256"], None, original["source_policy_sha256"],
        original["provider_index_sha256"], same_observation_derivation=envelope,
    )
    evidence_bytes = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    synthetic_outputs = {
        "composed-candidate.registry.json": registry_bytes,
        "ready-scope.registry.json": registry_bytes,
        "semantic-diff.json": b'{"test_only":true,"summary":{"added":1,"changed":0,"removed":0}}',
        "regeneration-queue.json": b'{"test_only":true,"items":[]}',
        "quarantine.json": b'{"test_only":true,"items":[]}',
        "composition-receipt.json": b'{"test_only":true,"status":"ready_scoped"}',
        "upstream-catalogue-enrichment-evidence.json": evidence_bytes,
        "upstream-catalogue-processing-result.json": b'{}',
    }
    checkpoint = copy.deepcopy(template)
    checkpoint.update({
        "generation_id": generation_id,
        "generation_inputs": inputs,
        "source_id": original["source_id"],
        "source_scope": original["source_scope"],
        "observed_at": original["observed_at"],
        "observation_count": original["observation_count"],
        "last_observation": {
            "observed_at": original["observed_at"],
            "producer_run_id": original["producer_run_id"],
            "refresh_evidence_sha256": original["evidence_sha256"],
            "collection_status": "success", "execution_mode": "live",
        },
        "status": "ready",
        "output_digests": [
            {"path": name, "sha256": hashlib.sha256(synthetic_outputs[name]).hexdigest(), "bytes": len(synthetic_outputs[name])}
            for name in DERIVATION.PROCESSOR_BUNDLE_FILES
        ],
        "outcome": copy.deepcopy(template.get("outcome", {})),
    })
    checkpoint["output_artifact"] = {
        "repository": "StatPan/datapan-registry", "run_id": run_id,
        "name": f"upstream-catalogue-processing-{run_id}-1", "artifact_id": artifact_id,
        "expires_at": "2026-11-04T00:00:00Z",
        "bundle_manifest_sha256": DERIVATION.object_sha256(checkpoint["output_digests"]),
    }
    PROCESSOR.seal_checkpoint(checkpoint)
    result = {
        "generation_id": generation_id, "status": "ready", "source_id": original["source_id"],
        "processor_artifact_run_id": run_id,
        "processor_run_id": f"{run_id}-1", "candidate_available": True,
    }
    synthetic_outputs["upstream-catalogue-processing-result.json"] = json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    result_row = next(row for row in checkpoint["output_digests"] if row["path"] == "upstream-catalogue-processing-result.json")
    result_row.update({"sha256": hashlib.sha256(synthetic_outputs["upstream-catalogue-processing-result.json"]).hexdigest(), "bytes": len(synthetic_outputs["upstream-catalogue-processing-result.json"])})
    checkpoint["output_artifact"]["bundle_manifest_sha256"] = DERIVATION.object_sha256(checkpoint["output_digests"])
    PROCESSOR.seal_checkpoint(checkpoint)
    synthetic_outputs[DERIVATION.CHECKPOINT_RECEIPT] = json.dumps(checkpoint, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return checkpoint, synthetic_outputs


class SameObservationNativeLineageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.summary = read_json(FIXTURES / "native-lineage-identities.json")
        self.parents = {
            name: read_json(FIXTURES / f"native-b-{name}.json")
            for name in ("66a", "9938")
        }
        self.schema = read_json(ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json")

    def test_retained_native_parents_preserve_one_original_a_and_distinct_b_cursors(self) -> None:
        originals = {}
        references = {}
        for name, checkpoint in self.parents.items():
            jsonschema.Draft202012Validator(self.schema).validate(checkpoint)
            self.assertEqual(
                checkpoint["checkpoint_sha256"],
                PROCESSOR.checkpoint_digest(checkpoint),
            )
            admission = actual_admission(checkpoint, self.summary)
            originals[name] = DERIVATION.original_observation_from_checkpoint(checkpoint, admission)
            references[name] = native_parent_reference(name, checkpoint, originals[name])

        self.assertEqual(originals["66a"], originals["9938"])
        original = originals["9938"]
        self.assertEqual(original["producer_run_id"], "36646768289")
        self.assertEqual(original["observed_at"], "2026-09-29T23:44:39Z")
        self.assertEqual(original["observation_count"], 1)
        self.assertEqual(original["original_baseline_sha256"], "eeda72ee8590f458de8d75703662578e80edf3e61282f0e5e67547c4f6e5f644")
        self.assertEqual(original["candidate_sha256"], "90bc22e0ad61dd3672b09b7c52e4898be5afb535f87a8d7fa9e5e5c983e6e3b5")

        # The two retained B checkpoints belong to the same A but were made by
        # distinct processor revisions and carry distinct retry windows.
        self.assertNotEqual(
            references["66a"]["processor_generator_revision"],
            references["9938"]["processor_generator_revision"],
        )
        self.assertNotEqual(
            references["66a"]["processor_extractor_revision"],
            references["9938"]["processor_extractor_revision"],
        )
        self.assertEqual(self.parents["66a"]["attempts_consumed"], 48)
        self.assertEqual(self.parents["66a"]["detail_queue_cursor"], 72)
        self.assertEqual(self.parents["9938"]["attempts_consumed"], 24)
        self.assertEqual(self.parents["9938"]["detail_queue_cursor"], 248)
        self.assertEqual(len(self.parents["9938"]["attempts_by_id"]), 248)
        self.assertEqual(sum(self.parents["9938"]["attempts_by_id"].values()), 264)
        self.assertEqual(self.parents["9938"]["observation_count"], 1)

        # These are the retained native parent outputs: no successful detail
        # contribution existed to copy. Additional test operations are marked
        # synthetic elsewhere and cannot be mistaken for live provider proof.
        self.assertEqual(references["66a"]["contribution_count"], 0)
        self.assertEqual(references["9938"]["contribution_count"], 0)
        self.assertIn("synthetic", self.summary["test_disclaimer"])

    def test_native_merged_c_row_binds_exact_producer_manifest_pr_and_run_attempt(self) -> None:
        journal = native_c_journal()
        row = journal["records"][0]
        original = DERIVATION.original_observation_from_checkpoint(
            self.parents["9938"], actual_admission(self.parents["9938"], self.summary),
        )
        resume = native_parent_reference("9938", self.parents["9938"], original)
        canonical = native_parent_reference("66a", self.parents["66a"], original)
        reference = DERIVATION.canonical_parent_readback_reference(
            journal, journal_ref_sha="a" * 40, record_index=0,
        )
        envelope = DERIVATION.build_derivation_envelope(
            original_observation=original,
            resume_parent_processor=resume,
            canonical_parent_processor=canonical,
            canonical_parent_readback=reference,
            composition_baseline={
                "main_sha": "6a5138c792f4b7402da0c5ab439646bd752a307f",
                "manifest_sha256": reference["manifest_sha256"],
                "registry_path": reference["registry_path"],
                "registry_sha256": reference["registry_sha256"],
                "registry_bytes": reference["registry_bytes"],
            },
            derivation_processor_revision_sha256="b" * 64,
        )
        self.assertEqual(reference["canonical_producer_generation_id"], self.summary["merged_c"]["generation_id"])
        self.assertEqual(reference["pr_number"], 686)
        self.assertEqual(reference["pr_head_sha"], "8b086826fb1e30ea949cfb8222a252e7aa09fa40")
        self.assertEqual(reference["merge_sha"], "6a5138c792f4b7402da0c5ab439646bd752a307f")
        self.assertEqual(reference["merge_ack_run_id"], 37101245239)
        self.assertEqual(reference["merge_ack_run_attempt"], 12)
        self.assertEqual(reference["manifest_sha256"], "71a5ad4716ef5847210e2aeb8513ec136619e9521e757af106fdb3d048c33e50")
        self.assertEqual(reference["registry_sha256"], self.summary["canonical_payload"]["sha256"])
        self.assertIs(DERIVATION.validate_readback_against_journal(
            envelope, journal, journal_ref_sha="a" * 40,
        ), row)

        # No sibling generation, PR body edit, or substituted C attempt can be
        # treated as the exact selected canonical merge.
        mutated = copy.deepcopy(row)
        mutated["candidate"]["generation_id"] = "f" * 64
        with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_journal_snapshot_changed"):
            DERIVATION.validate_readback_against_journal(
                envelope, {"records": [mutated]}, journal_ref_sha="a" * 40,
            )

    def test_exact_c_merge_ack_accepts_authenticated_in_job_emission_with_bounded_order(self) -> None:
        journal = native_c_journal()
        row = journal["records"][0]
        ack = next(item for item in row["acknowledgements"] if item["status"] == "merged")
        run_id, attempt = str(ack["run_id"]), int(ack["run_attempt"])
        workflow_path = ".github/workflows/canonical-update-promotion.yml"
        workflow_id = 912345
        # These are the retained PR686 readback identities/times. The run head
        # is the workflow_run source, while the ACK source_sha is the merge SHA.
        head = "dc79e3931d6cfbbe5b19917487d356f88d0682f0"
        evidence_template = {
            "attempt_number": attempt,
            "jobs_api_endpoint": f"repos/StatPan/datapan-registry/actions/runs/{run_id}/attempts/{attempt}/jobs",
            "job_count": 1,
            "run": {
                "id": int(run_id), "run_attempt": attempt, "workflow_id": workflow_id,
                "path": workflow_path, "event": "workflow_run", "head_branch": "main",
                "head_sha": head, "status": "completed", "conclusion": "success",
                "run_started_at": "2026-10-03T14:52:04Z", "completed_at": "2026-10-03T14:53:12Z",
                "repository": {"full_name": "StatPan/datapan-registry"},
                "head_repository": {"full_name": "StatPan/datapan-registry"},
            },
            "jobs": [{
                "id": 111226407734, "run_id": int(run_id), "run_attempt": attempt,
                "head_sha": head, "status": "completed", "conclusion": "success",
                "started_at": "2026-10-03T14:52:08Z", "completed_at": "2026-10-03T14:53:12Z",
            }],
        }
        default_now = dt.datetime(2026, 10, 5, 0, 0, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory(prefix="same-a-c-ack-") as temp:
            scripts = pathlib.Path(temp) / "scripts"
            scripts.mkdir()
            (scripts / "canonical_update_pr.py").write_bytes((ROOT / "scripts/canonical_update_pr.py").read_bytes())
            shutil.copy2(
                ROOT / "scripts/canonical_update_terminal_evidence.py",
                scripts / "canonical_update_terminal_evidence.py",
            )
            checker = scripts / "check-upstream-catalogue-health.py"
            health_source = (ROOT / "scripts/check-upstream-catalogue-health.py").read_text(encoding="utf-8")

            def authenticate(
                *, observed_at: str | None = None, jobs: list[dict[str, Any]] | None = None,
                now: dt.datetime = default_now, skew: Any = 300,
                row_override: dict[str, Any] | None = None,
                run_changes: dict[str, Any] | None = None,
                collectors_fail: bool = False,
            ) -> dict[str, Any]:
                selected_row = copy.deepcopy(row_override if row_override is not None else row)
                selected_ack = next(item for item in selected_row["acknowledgements"] if item["status"] == "merged")
                if observed_at is not None:
                    selected_ack["observed_at"] = observed_at
                evidence = copy.deepcopy(evidence_template)
                if jobs is not None:
                    evidence["jobs"] = copy.deepcopy(jobs)
                    evidence["job_count"] = len(jobs)
                if run_changes:
                    evidence["run"].update(run_changes)
                if collectors_fail:
                    collector_definitions = (
                        "def collect_workflow_identity(repository, workflow_path):\n"
                        "    raise AssertionError('native workflow read must not run')\n"
                        "def collect_run_attempt_evidence(repository, run_id, run_attempt):\n"
                        "    raise AssertionError('native attempt read must not run')\n"
                    )
                else:
                    collector_definitions = (
                        "def collect_workflow_identity(repository, workflow_path):\n    return 912345\n"
                        "def collect_run_attempt_evidence(repository, run_id, run_attempt):\n"
                        "    return TEST_RUN_EVIDENCE.get(f'{run_id}/{run_attempt}', {'availability_error': True})\n"
                    )
                checker.write_text(
                    health_source
                    + "\n\n# Test-only exact-attempt API fixture; no network is used.\n"
                    + f"TEST_RUN_EVIDENCE = {pprint.pformat({f'{run_id}/{attempt}': evidence})}\n"
                    + collector_definitions,
                    encoding="utf-8",
                )
                policy = {
                    "promotion_state": {"promotion_workflow_path": workflow_path},
                    "clock": {"maximum_future_skew_seconds": skew},
                }
                return DERIVATION.authenticate_canonical_merge_ack(
                    pathlib.Path(temp), "StatPan/datapan-registry", selected_row, policy, now=now,
                )

            trusted = authenticate()
            self.assertEqual(trusted["run_id"], run_id)
            self.assertEqual(trusted["run_attempt"], attempt)
            self.assertEqual(trusted["jobs_completed_at"], "2026-10-03T14:53:12Z")
            self.assertEqual(trusted["observed_at"], "2026-10-03T14:52:44.916636+00:00")

            # Exact equality at both ends of the successful emitting job is
            # admissible, while policy skew applies inclusively around it.
            self.assertEqual(authenticate(observed_at="2026-10-03T14:52:08Z", skew=0)["observed_at"], "2026-10-03T14:52:08Z")
            self.assertEqual(authenticate(observed_at="2026-10-03T14:53:12Z", skew=0)["observed_at"], "2026-10-03T14:53:12Z")
            self.assertEqual(authenticate(observed_at="2026-10-03T14:52:03Z", skew=5)["observed_at"], "2026-10-03T14:52:03Z")

            # Keep a later successful job in the exact attempt so the upper
            # in-job bound and an uncovered inter-job gap are both observable
            # before the all-job finality timestamp.
            later_job = {
                "id": 111226407735, "run_id": int(run_id), "run_attempt": attempt,
                "head_sha": head, "status": "completed", "conclusion": "success",
                "started_at": "2026-10-03T14:53:30Z", "completed_at": "2026-10-03T14:54:00Z",
            }
            later_jobs = copy.deepcopy(evidence_template["jobs"]) + [later_job]
            self.assertEqual(
                authenticate(
                    observed_at="2026-10-03T14:53:17Z", jobs=later_jobs, skew=5,
                    now=dt.datetime(2026, 10, 3, 14, 54, tzinfo=dt.timezone.utc),
                    run_changes={"completed_at": "2026-10-03T14:54:00Z"},
                )["observed_at"],
                "2026-10-03T14:53:17Z",
            )
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                authenticate(observed_at="2026-10-03T14:52:02.999999Z", skew=5)
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                authenticate(
                    observed_at="2026-10-03T14:53:17.000001Z", jobs=later_jobs, skew=5,
                    now=dt.datetime(2026, 10, 3, 14, 54, tzinfo=dt.timezone.utc),
                    run_changes={"completed_at": "2026-10-03T14:54:00Z"},
                )

            # The compatible old branch still accepts observations at/after
            # the maximum completion of every job in the attempt.
            self.assertEqual(
                authenticate(
                    observed_at="2026-10-03T14:54:00Z", jobs=later_jobs, skew=0,
                    now=dt.datetime(2026, 10, 3, 14, 54, tzinfo=dt.timezone.utc),
                    run_changes={"completed_at": "2026-10-03T14:54:00Z"},
                )["jobs_completed_at"],
                "2026-10-03T14:54:00Z",
            )
            self.assertEqual(
                authenticate(
                    observed_at="2026-10-03T14:54:05Z", jobs=later_jobs, skew=5,
                    now=dt.datetime(2026, 10, 3, 14, 54, tzinfo=dt.timezone.utc),
                    run_changes={"completed_at": "2026-10-03T14:54:00Z"},
                )["observed_at"],
                "2026-10-03T14:54:05Z",
            )
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                authenticate(
                    observed_at="2026-10-03T14:54:05.000001Z", jobs=later_jobs, skew=5,
                    now=dt.datetime(2026, 10, 3, 14, 54, tzinfo=dt.timezone.utc),
                    run_changes={"completed_at": "2026-10-03T14:54:00Z"},
                )

            # Missing/reversed intervals and skipped jobs cannot establish an
            # in-job emission window. They do not remove the old after-complete
            # branch when its independent temporal condition is met.
            missing_start = copy.deepcopy(evidence_template["jobs"])
            missing_start[0].pop("started_at")
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                authenticate(jobs=missing_start)
            naive_start = copy.deepcopy(evidence_template["jobs"])
            naive_start[0]["started_at"] = "2026-10-03T14:52:08"
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                authenticate(jobs=naive_start)
            reversed_interval = copy.deepcopy(evidence_template["jobs"])
            reversed_interval[0]["started_at"] = "2026-10-03T14:53:13Z"
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                authenticate(jobs=reversed_interval)
            skipped_only = copy.deepcopy(evidence_template["jobs"])
            skipped_only[0]["conclusion"] = "skipped"
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                authenticate(jobs=skipped_only)
            self.assertEqual(
                authenticate(
                    observed_at="2026-10-03T14:53:13Z", jobs=missing_start,
                )["observed_at"],
                "2026-10-03T14:53:13Z",
            )
            fractional_completion = copy.deepcopy(evidence_template["jobs"])
            fractional_completion[0]["conclusion"] = "skipped"
            fractional_completion[0]["completed_at"] = "2026-10-03T14:53:12.999999Z"
            self.assertEqual(
                authenticate(
                    observed_at="2026-10-03T14:53:12.999999Z", jobs=fractional_completion,
                    run_changes={"completed_at": "2026-10-03T14:53:12.999999Z"},
                )["jobs_completed_at"],
                "2026-10-03T14:53:12Z",
            )
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                authenticate(
                    observed_at="2026-10-03T14:53:12.500000Z", jobs=fractional_completion,
                    run_changes={"completed_at": "2026-10-03T14:53:12.999999Z"},
                )

            for bad_skew in (True, -1, 3601, 1.5, float("inf"), float("-inf"), float("nan")):
                with self.subTest(bad_skew=bad_skew), self.assertRaisesRegex(
                    DERIVATION.DerivationError, "canonical_parent_merge_ack_clock_invalid",
                ):
                    authenticate(skew=bad_skew, collectors_fail=True)
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_clock_invalid"):
                authenticate(now=dt.datetime(2026, 10, 5), collectors_fail=True)
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_clock_invalid"):
                authenticate(observed_at="2026-10-03T14:52:44.916636", collectors_fail=False)

            for run_changes, job_changes in (
                ({"repository": {"full_name": "Other/repository"}}, None),
                ({"path": ".github/workflows/other.yml"}, None),
                ({"event": "push"}, None),
                ({"status": "in_progress", "conclusion": None}, None),
                ({"status": "failure", "conclusion": "failure"}, None),
                ({}, {"head_sha": "e" * 40}),
                ({}, {"conclusion": "failure"}),
            ):
                bad_jobs = copy.deepcopy(evidence_template["jobs"])
                if job_changes:
                    bad_jobs[0].update(job_changes)
                with self.subTest(run_changes=run_changes, job_changes=job_changes), self.assertRaisesRegex(
                    DERIVATION.DerivationError, "canonical_parent_merge_ack_run_untrusted",
                ):
                    authenticate(jobs=bad_jobs, run_changes=run_changes)

            wrong_attempt = copy.deepcopy(row)
            selected = next(item for item in wrong_attempt["acknowledgements"] if item["status"] == "merged")
            selected["run_attempt"] = attempt + 1
            with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_run_untrusted"):
                authenticate(row_override=wrong_attempt)

    def test_live_canonical_parent_preparation_admits_in_job_ack_before_next_step(self) -> None:
        journal = native_c_journal()
        row = journal["records"][0]
        readback = DERIVATION.canonical_parent_readback_reference(
            journal, journal_ref_sha="a" * 40, record_index=0,
        )
        candidate = row["candidate"]
        checkpoint = {
            "generation_id": candidate["generation_id"],
            "source_id": candidate["source_id"],
            "source_scope": candidate["scope"],
        }
        canonical_context = {"identity": {
            "registry_path": candidate["registry_path"],
            "registry_bytes": candidate["registry_bytes"],
            "registry_sha256": candidate["registry_sha256"],
            "main_sha": "968a76d04e73016db7433018ddc4e27e9f3b2dcb",
        }}
        run_id, attempt = "37101245239", 12
        workflow_path = ".github/workflows/canonical-update-promotion.yml"
        head = "dc79e3931d6cfbbe5b19917487d356f88d0682f0"
        evidence = {
            "attempt_number": attempt,
            "jobs_api_endpoint": f"repos/StatPan/datapan-registry/actions/runs/{run_id}/attempts/{attempt}/jobs",
            "job_count": 1,
            "run": {
                "id": int(run_id), "run_attempt": attempt, "workflow_id": 912345,
                "path": workflow_path, "event": "workflow_run", "head_branch": "main",
                "head_sha": head, "status": "completed", "conclusion": "success",
                "run_started_at": "2026-10-03T14:52:04Z", "completed_at": "2026-10-03T14:53:12Z",
                "repository": {"full_name": "StatPan/datapan-registry"},
                "head_repository": {"full_name": "StatPan/datapan-registry"},
            },
            "jobs": [{
                "id": 111226407734, "run_id": int(run_id), "run_attempt": attempt,
                "head_sha": head, "status": "completed", "conclusion": "success",
                "started_at": "2026-10-03T14:52:08Z", "completed_at": "2026-10-03T14:53:12Z",
            }],
        }
        policy = {
            "promotion_state": {"promotion_workflow_path": workflow_path},
            "clock": {"maximum_future_skew_seconds": 300},
        }

        class ReadOnlyRunner:
            def __init__(self, selected_readback: Mapping[str, Any]) -> None:
                self.selected_readback = selected_readback
                self.calls: list[str] = []

            def load_object(self, _path: pathlib.Path) -> dict[str, Any]:
                return policy

            def gh_pr_readback(self, _root: pathlib.Path, _repository: str, _number: int) -> dict[str, Any]:
                self.calls.append("read_pr")
                return {
                    "number": self.selected_readback["pr_number"],
                    "state": "MERGED",
                    "repository": "StatPan/datapan-registry",
                    "headRepository": "StatPan/datapan-registry",
                    "headRefName": self.selected_readback["pr_branch"],
                    "headRefOid": self.selected_readback["pr_head_sha"],
                    "baseRefName": "main",
                    "mergeCommit": {"oid": self.selected_readback["merge_sha"]},
                    "merged": True,
                    "body": row["ownership"]["body"],
                }

        with tempfile.TemporaryDirectory(prefix="same-a-c-preparation-ack-") as temp:
            root = pathlib.Path(temp)
            scripts = root / "scripts"
            scripts.mkdir()
            (root / ".git").symlink_to(ROOT / ".git", target_is_directory=True)
            (scripts / "canonical_update_pr.py").write_bytes((ROOT / "scripts/canonical_update_pr.py").read_bytes())
            shutil.copy2(
                ROOT / "scripts/canonical_update_terminal_evidence.py",
                scripts / "canonical_update_terminal_evidence.py",
            )
            checker = scripts / "check-upstream-catalogue-health.py"

            def install_offline_native_reads(selected_evidence: dict[str, Any]) -> None:
                checker.write_text(
                    (ROOT / "scripts/check-upstream-catalogue-health.py").read_text(encoding="utf-8")
                    + "\n\n# Test-only exact-attempt API fixture; no network is used.\n"
                    + f"TEST_RUN_EVIDENCE = {pprint.pformat({f'{run_id}/{attempt}': selected_evidence})}\n"
                    + "def collect_workflow_identity(repository, workflow_path):\n    return 912345\n"
                    + "def collect_run_attempt_evidence(repository, run_id, run_attempt):\n"
                    + "    return TEST_RUN_EVIDENCE.get(f'{run_id}/{run_attempt}', {'availability_error': True})\n",
                    encoding="utf-8",
                )

            install_offline_native_reads(evidence)
            runner = ReadOnlyRunner(readback)
            authorized = PREPARATION.authenticate_live_canonical_parent(
                root, "StatPan/datapan-registry", "main", checkpoint, row, readback,
                canonical_context, runner, DERIVATION,
                now=dt.datetime(2026, 10, 5, 0, 0, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(authorized.generation_id, candidate["generation_id"])
            self.assertEqual(authorized.readback["merge_ack_observed_at"], "2026-10-03T14:52:44.916636+00:00")
            self.assertEqual(runner.calls, ["read_pr"])

            # The same real preparation gate rejects an out-of-window ACK
            # before it attempts the subsequent local ancestry step. The only
            # preceding operation is the exact read-only PR identity check.
            bad_journal = copy.deepcopy(journal)
            bad_ack = next(item for item in bad_journal["records"][0]["acknowledgements"] if item["status"] == "merged")
            bad_ack["observed_at"] = "2026-10-03T14:52:02.999999Z"
            bad_readback = DERIVATION.canonical_parent_readback_reference(
                bad_journal, journal_ref_sha="a" * 40, record_index=0,
            )
            policy["clock"]["maximum_future_skew_seconds"] = 5
            install_offline_native_reads(evidence)
            negative_runner = ReadOnlyRunner(bad_readback)
            with mock.patch.object(subprocess, "run", return_value=mock.Mock(returncode=0)) as ancestry:
                with self.assertRaisesRegex(DERIVATION.DerivationError, "canonical_parent_merge_ack_order_invalid"):
                    PREPARATION.authenticate_live_canonical_parent(
                        root, "StatPan/datapan-registry", "main", checkpoint,
                        bad_journal["records"][0], bad_readback, canonical_context,
                        negative_runner, DERIVATION,
                        now=dt.datetime(2026, 10, 5, 0, 0, tzinfo=dt.timezone.utc),
                    )
                ancestry.assert_not_called()
            self.assertEqual(negative_runner.calls, ["read_pr"])

    def test_same_payload_from_a_different_original_observation_is_not_a_parent(self) -> None:
        summary = read_json(FIXTURES / "native-lineage-identities.json")
        parents = {
            name: read_json(FIXTURES / f"native-b-{name}.json")
            for name in ("66a", "9938")
        }
        original = DERIVATION.original_observation_from_checkpoint(
            parents["9938"], actual_admission(parents["9938"], summary),
        )
        resume = native_parent_reference("9938", parents["9938"], original)
        canonical = native_parent_reference("66a", parents["66a"], original)
        journal = native_c_journal()
        readback = DERIVATION.canonical_parent_readback_reference(
            journal, journal_ref_sha="a" * 40, record_index=0,
        )
        baseline = {
            "main_sha": "6a5138c792f4b7402da0c5ab439646bd752a307f",
            "manifest_sha256": readback["manifest_sha256"],
            "registry_path": readback["registry_path"],
            "registry_sha256": readback["registry_sha256"],
            "registry_bytes": readback["registry_bytes"],
        }
        envelope = DERIVATION.build_derivation_envelope(
            original_observation=original,
            resume_parent_processor=resume,
            canonical_parent_processor=canonical,
            canonical_parent_readback=readback,
            composition_baseline=baseline,
            derivation_processor_revision_sha256="b" * 64,
        )
        # The canonical payload and C row remain byte-identical. Changing only
        # the claimed A candidate must still fail because neither B parent was
        # admitted for that source observation.
        forged = copy.deepcopy(envelope)
        forged["original_observation"]["candidate_sha256"] = "f" * 64
        with self.assertRaisesRegex(DERIVATION.DerivationError, "resume_parent_original_observation_mismatch"):
            DERIVATION.validate_derivation_envelope(forged)

    def test_recursive_parent_graph_rejects_a_sealed_compound_cycle(self) -> None:
        summary = read_json(FIXTURES / "native-lineage-identities.json")
        parents = {
            name: read_json(FIXTURES / f"native-b-{name}.json")
            for name in ("66a", "9938")
        }
        original = DERIVATION.original_observation_from_checkpoint(
            parents["9938"], actual_admission(parents["9938"], summary),
        )
        resume = native_parent_reference("9938", parents["9938"], original)
        canonical = native_parent_reference("66a", parents["66a"], original)
        journal = native_c_journal()
        readback = DERIVATION.canonical_parent_readback_reference(
            journal, journal_ref_sha="a" * 40, record_index=0,
        )
        baseline = {
            "main_sha": "6a5138c792f4b7402da0c5ab439646bd752a307f",
            "manifest_sha256": readback["manifest_sha256"],
            "registry_path": readback["registry_path"],
            "registry_sha256": readback["registry_sha256"],
            "registry_bytes": readback["registry_bytes"],
        }
        cycle_id = "f" * 64
        resume["generation_id"] = cycle_id
        envelope = DERIVATION.build_derivation_envelope(
            original_observation=original,
            resume_parent_processor=resume,
            canonical_parent_processor=canonical,
            canonical_parent_readback=readback,
            composition_baseline=baseline,
            derivation_processor_revision_sha256="b" * 64,
        )
        derived = copy.deepcopy(parents["9938"])
        derived["generation_id"] = cycle_id
        derived["generation_inputs"] = dict(derived["generation_inputs"])
        derived["generation_inputs"]["same_observation_derivation"] = envelope
        PROCESSOR.seal_checkpoint(derived)
        by_id = {cycle_id: derived, parents["66a"]["generation_id"]: parents["66a"], parents["9938"]["generation_id"]: parents["9938"]}

        with self.assertRaisesRegex(DERIVATION.DerivationError, "derivation_parent_graph_cycle"):
            DERIVATION.validate_processor_parent_graph(
                [cycle_id],
                load_checkpoint=lambda generation_id: by_id[generation_id],
                admission_for=lambda checkpoint: actual_admission(checkpoint, summary),
                original_observation=original,
            )

    def test_parent_graph_rejects_a_two_generation_compound_cycle(self) -> None:
        summary = self.summary
        original = DERIVATION.original_observation_from_checkpoint(
            self.parents["9938"], actual_admission(self.parents["9938"], summary),
        )
        resume_template = native_parent_reference("9938", self.parents["9938"], original)
        canonical = native_parent_reference("66a", self.parents["66a"], original)
        journal = native_c_journal()
        readback = DERIVATION.canonical_parent_readback_reference(
            journal, journal_ref_sha="a" * 40, record_index=0,
        )
        baseline = {
            "main_sha": "6a5138c792f4b7402da0c5ab439646bd752a307f",
            "manifest_sha256": readback["manifest_sha256"],
            "registry_path": readback["registry_path"],
            "registry_sha256": readback["registry_sha256"],
            "registry_bytes": readback["registry_bytes"],
        }
        generation_a, generation_b = "a" * 64, "b" * 64
        resume_for_a = copy.deepcopy(resume_template)
        resume_for_a["generation_id"] = generation_b
        resume_for_b = copy.deepcopy(resume_template)
        resume_for_b["generation_id"] = generation_a
        envelope_a = DERIVATION.build_derivation_envelope(
            original_observation=original,
            resume_parent_processor=resume_for_a,
            canonical_parent_processor=canonical,
            canonical_parent_readback=readback,
            composition_baseline=baseline,
            derivation_processor_revision_sha256="c" * 64,
            resume_parent_ancestors=[generation_a],
        )
        envelope_b = DERIVATION.build_derivation_envelope(
            original_observation=original,
            resume_parent_processor=resume_for_b,
            canonical_parent_processor=canonical,
            canonical_parent_readback=readback,
            composition_baseline=baseline,
            derivation_processor_revision_sha256="d" * 64,
            resume_parent_ancestors=[generation_b],
        )
        checkpoint_a = copy.deepcopy(self.parents["9938"])
        checkpoint_a["generation_id"] = generation_a
        checkpoint_a["generation_inputs"] = dict(checkpoint_a["generation_inputs"])
        checkpoint_a["generation_inputs"]["same_observation_derivation"] = envelope_a
        checkpoint_b = copy.deepcopy(self.parents["9938"])
        checkpoint_b["generation_id"] = generation_b
        checkpoint_b["generation_inputs"] = dict(checkpoint_b["generation_inputs"])
        checkpoint_b["generation_inputs"]["same_observation_derivation"] = envelope_b
        by_id = {
            generation_a: checkpoint_a,
            generation_b: checkpoint_b,
            self.parents["66a"]["generation_id"]: self.parents["66a"],
        }
        with self.assertRaisesRegex(DERIVATION.DerivationError, "derivation_parent_graph_cycle"):
            DERIVATION.validate_processor_parent_graph(
                [generation_a], load_checkpoint=lambda generation_id: by_id[generation_id],
                admission_for=lambda checkpoint: actual_admission(checkpoint, summary),
                original_observation=original,
            )

    def test_parent_graph_enforces_visit_cap_before_loading_excess_nodes(self) -> None:
        summary = self.summary
        original = DERIVATION.original_observation_from_checkpoint(
            self.parents["9938"], actual_admission(self.parents["9938"], summary),
        )
        resume_template = native_parent_reference("9938", self.parents["9938"], original)
        canonical = native_parent_reference("66a", self.parents["66a"], original)
        journal = native_c_journal()
        readback = DERIVATION.canonical_parent_readback_reference(
            journal, journal_ref_sha="a" * 40, record_index=0,
        )
        baseline = {
            "main_sha": "6a5138c792f4b7402da0c5ab439646bd752a307f",
            "manifest_sha256": readback["manifest_sha256"],
            "registry_path": readback["registry_path"],
            "registry_sha256": readback["registry_sha256"],
            "registry_bytes": readback["registry_bytes"],
        }
        native_leaf_id = self.parents["9938"]["generation_id"]
        canonical_leaf_id = self.parents["66a"]["generation_id"]
        by_id = {
            native_leaf_id: self.parents["9938"],
            canonical_leaf_id: self.parents["66a"],
        }
        previous_id = native_leaf_id
        previous_closure = {native_leaf_id}
        for number in range(1, 64):
            current_id = hashlib.sha256(f"bounded-derivation-{number}".encode()).hexdigest()
            resume = copy.deepcopy(resume_template)
            resume["generation_id"] = previous_id
            envelope = DERIVATION.build_derivation_envelope(
                original_observation=original,
                resume_parent_processor=resume,
                canonical_parent_processor=canonical,
                canonical_parent_readback=readback,
                composition_baseline=baseline,
                derivation_processor_revision_sha256=hashlib.sha256(str(number).encode()).hexdigest(),
                resume_parent_ancestors=sorted(previous_closure - {previous_id}),
            )
            checkpoint = copy.deepcopy(self.parents["9938"])
            checkpoint["generation_id"] = current_id
            checkpoint["generation_inputs"] = dict(checkpoint["generation_inputs"])
            checkpoint["generation_inputs"]["same_observation_derivation"] = envelope
            by_id[current_id] = checkpoint
            previous_closure = set(envelope["ancestor_generation_ids"]) | {current_id}
            previous_id = current_id

        loaded: list[str] = []

        def load_checkpoint(generation_id: str) -> Mapping[str, Any]:
            loaded.append(generation_id)
            return by_id[generation_id]

        with self.assertRaisesRegex(DERIVATION.DerivationError, "derivation_parent_graph_too_large"):
            DERIVATION.validate_processor_parent_graph(
                [previous_id], load_checkpoint=load_checkpoint,
                admission_for=lambda checkpoint: actual_admission(checkpoint, summary),
                original_observation=original,
            )
        self.assertEqual(len(loaded), 64)
        self.assertEqual(len(set(loaded)), 64)


class SameObservationProcessorFlowTests(unittest.TestCase):
    """Run the real B claim/worker/composer path on a labelled synthetic A."""

    def setUp(self) -> None:
        self.helper = PROCESSOR_TESTS.UpstreamCatalogueProcessorTest()
        self.helper.setUp()
        self.now = dt.datetime.now(timezone.utc).replace(microsecond=0)
        self.now_text = self.now.isoformat().replace("+00:00", "Z")
        self.observation_run = "99000000001"
        self.observation_artifact = "99000000002"
        self.observation_head = "a" * 40
        self.artifact_expiry = (self.now + dt.timedelta(days=30)).isoformat().replace("+00:00", "Z")
        self.output_expiry = (self.now + dt.timedelta(days=31)).isoformat().replace("+00:00", "Z")
        self.output_by_generation: dict[str, pathlib.Path] = {}
        self.checkpoints: dict[str, dict[str, Any]] = {}
        self.state_snapshots: dict[str, dict[str, bytes]] = {}
        self.current_manifests: dict[str, bytes] = {}
        self.claim_runs: list[str] = []
        self.detail_calls: list[str] = []
        self.operation_endpoint_overrides: dict[str, str] = {}
        (self.helper.root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        (self.helper.root / "schemas").symlink_to(ROOT / "schemas", target_is_directory=True)
        (self.helper.root / "policy").mkdir(exist_ok=True)
        shutil.copy2(ROOT / "policy/upstream-catalogue-health.json", self.helper.root / "policy/upstream-catalogue-health.json")
        self._write_synthetic_observation()
        self.admission_path, self.archive_path = self._write_admission()

    def tearDown(self) -> None:
        self.helper.tearDown()

    def _write_synthetic_observation(self, identities: list[str] | None = None) -> None:
        rows = []
        selected_ids = identities if identities is not None else [str(number) for number in range(1, 5)]
        for identity in selected_ids:
            row = self.helper.real_link_row()
            identity = str(identity)
            row["id"] = identity
            row["title"] = f"Test-only synthetic LINK {identity}"
            row["source"]["url"] = f"https://www.data.go.kr/data/{identity}/openapi.do"
            row["source"]["raw"].update({
                "api_id": str(identity), "meta_url": row["source"]["url"],
                "title": row["title"],
            })
            rows.append(row)
        self.helper.write_real_composer_inputs([], rows, self.now_text)

    def _write_admission(self) -> tuple[pathlib.Path, pathlib.Path]:
        archive_path = self.helper.root / "synthetic-observation.zip"
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(self.helper.candidate_path, "candidate.registry.json")
            archive.write(self.helper.evidence_path, "upstream-refresh-evidence.json")
            archive.write(self.helper.diff_path, "catalog-diff.json")
        archive_digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        archive_size = archive_path.stat().st_size
        started = (self.now - dt.timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
        completed = (self.now - dt.timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
        value = {
            "schema_version": "datapan.upstream-catalogue-admission-envelope.v1",
            "repository": "StatPan/datapan-registry",
            "producer_run_id": self.observation_run,
            "run_attempt": 1,
            "head_sha": self.observation_head,
            "run_started_at": started,
            "run_completed_at": completed,
            "observe_job_started_at": started,
            "observe_job_completed_at": completed,
            "artifact_id": self.observation_artifact,
            "artifact_name": f"upstream-catalog-refresh-{self.observation_run}",
            "artifact_expires_at": self.artifact_expiry,
            "artifact_created_at": (self.now - dt.timedelta(seconds=20)).isoformat().replace("+00:00", "Z"),
            "artifact_digest_sha256": archive_digest,
            "artifact_size_bytes": archive_size,
            "archive_sha256": archive_digest,
            "archive_size_bytes": archive_size,
            "observed_at": self.now_text,
            "refresh_evidence_sha256": hashlib.sha256(self.helper.evidence_path.read_bytes()).hexdigest(),
            "event": "schedule",
        }
        self.admission_metadata = {
            "repository": value["repository"],
            "producer_run_id": value["producer_run_id"],
            "run_attempt": value["run_attempt"],
            "head_sha": value["head_sha"],
            "run_started_at": value["run_started_at"],
            "run_completed_at": value["run_completed_at"],
            "observe_job_started_at": value["observe_job_started_at"],
            "observe_job_completed_at": value["observe_job_completed_at"],
            "artifact_id": value["artifact_id"],
            "artifact_name": value["artifact_name"],
            "artifact_expires_at": value["artifact_expires_at"],
            "artifact_created_at": value["artifact_created_at"],
            "artifact_digest_sha256": value["artifact_digest_sha256"],
            "artifact_size_bytes": value["artifact_size_bytes"],
            "event": value["event"],
        }
        path = self.helper.root / "collector-admission.json"
        path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
        return path, archive_path

    def _args(
        self, processor_attempt: int, *, generator_revision: str | None = None,
        max_attempts: int = 1, max_queue: int = 1, retries_per_detail: int = 2,
    ) -> argparse.Namespace:
        processor_artifact_run = str(99000000010 + processor_attempt)
        args = self.helper.args(run_id=self.observation_run, **{
            "--execution-mode": "live",
            "--processor-run-id": f"{processor_artifact_run}-1",
            "--processor-artifact-run-id": processor_artifact_run,
            "--producer-head-sha": self.observation_head,
            "--producer-run-attempt": self.admission_metadata["run_attempt"],
            "--producer-run-started-at": self.admission_metadata["run_started_at"],
            "--producer-run-completed-at": self.admission_metadata["run_completed_at"],
            "--producer-observe-job-started-at": self.admission_metadata["observe_job_started_at"],
            "--producer-observe-job-completed-at": self.admission_metadata["observe_job_completed_at"],
            "--producer-artifact-created-at": self.admission_metadata["artifact_created_at"],
            "--producer-artifact-digest-sha256": self.admission_metadata["artifact_digest_sha256"],
            "--producer-artifact-size-bytes": self.admission_metadata["artifact_size_bytes"],
            "--producer-event": self.admission_metadata["event"],
            "--artifact-name": f"upstream-catalog-refresh-{self.observation_run}",
            "--input-artifact-id": self.observation_artifact,
            "--artifact-expires-at": self.artifact_expiry,
            "--output-artifact-expires-at": self.output_expiry,
            "--collector-admission-file": self.admission_path,
            "--collector-archive": self.archive_path,
            "--max-attempts": max_attempts,
            "--max-queue": max_queue,
            "--retries-per-detail": retries_per_detail,
            "--composer": ROOT / "scripts/compose-upstream-catalogue-candidate.py",
            "--state-dir": self.helper.state_dir,
        })
        args.fixture_composer = None
        args.allow_fixture_composer = False
        args.now = None
        if generator_revision is not None:
            # Model a later processor revision without changing any A input.
            # The old parent's revision is preserved in its exact checkpoint.
            args.test_generator_revision = generator_revision
        return args

    def _fetch(self, url: str, _timeout: float) -> Any:
        self.detail_calls.append(url)
        identity = url.split("/data/", 1)[1].split("/", 1)[0]
        body = (
            f'<a href="https://www.data.go.kr/guide/{identity}.pdf">API Guide</a>'
            f'<a href="{self.operation_endpoint_overrides.get(identity, f"https://openapi.airport.co.kr/test/{identity}")}" '
            'onclick="fn_LinkApiRequest()">API</a>'
        ).encode("utf-8")
        return PROCESSOR.DetailPageObservation(
            body=body.decode("utf-8"), page_bytes=body, page_url=url, effective_url=url,
            page_sha256=PROCESSOR.sha256_bytes(body), observed_at=self.now_text,
        )

    def _state_tree_bytes(self, state_dir: pathlib.Path) -> dict[str, bytes]:
        paths = sorted(state_dir.rglob("*"))
        self.assertTrue(all(not path.is_symlink() for path in paths))
        return {
            path.relative_to(state_dir).as_posix(): path.read_bytes()
            for path in paths if path.is_file()
        }

    def _new_workflow_state_repo(
        self, label: str, state_bytes: Mapping[str, bytes],
    ) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path, str]:
        flow_root = self.helper.root / f"{label}-workflow"
        flow_root.mkdir()
        (flow_root / "bootstrap").symlink_to(ROOT, target_is_directory=True)
        checkout = flow_root / "datapan-registry"
        checkout.mkdir()
        state_repo = flow_root / "state-repo"
        state_dir = state_repo / ".datapan/upstream-catalogue-state"
        for relative, content in state_bytes.items():
            path = state_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        bare_repo = flow_root / "state.git"
        support = WORKFLOW_REPLAY_TESTS.Issue761QuarantineReplayTest
        support.init_state_repo(self, state_repo, bare_repo)
        selected_sha = support.commit_state(self, state_repo, f"capture {label} State")
        support.push_state(self, state_repo)
        self.assertRegex(selected_sha, r"^[a-f0-9]{40}$")
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(bare_repo, "rev-parse", "refs/heads/automation/upstream-catalogue-state"), selected_sha)
        return flow_root, checkout, state_repo, bare_repo, state_dir, selected_sha

    def _run_processor_cli_without_provider(self, args: argparse.Namespace) -> tuple[int, str, str]:
        provider_calls: list[str] = []

        def forbidden_provider(url: str, _timeout: float) -> Any:
            provider_calls.append(url)
            raise AssertionError("exact replay must not call a provider")

        original_defaults = PROCESSOR.process.__kwdefaults__ or {}
        safe_defaults = dict(original_defaults)
        safe_defaults.update({
            "fetcher": forbidden_provider,
            "resolver_fetcher": forbidden_provider,
            "sleeper": lambda _delay: None,
        })
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(PROCESSOR.process, "__kwdefaults__", safe_defaults),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            exit_code = PROCESSOR.main(PROCESSOR_TESTS.UpstreamCatalogueProcessorTest.namespace_argv(args))
        self.assertEqual(provider_calls, [])
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def _run_workflow_body(
        self, code: str, *, cwd: pathlib.Path, output_file: pathlib.Path, env: dict[str, str],
    ) -> dict[str, str]:
        return WORKFLOW_REPLAY_TESTS.Issue761QuarantineReplayTest.run_workflow_body(
            self, code, cwd=cwd, output_file=output_file, env=env,
        )

    def _connected_replay_args(
        self, template: argparse.Namespace, *, state_dir: pathlib.Path, output_dir: pathlib.Path,
        state_head_sha: str, generation_id: str,
    ) -> argparse.Namespace:
        args = copy.deepcopy(template)
        args.state_dir = state_dir
        args.output_dir = output_dir
        args.replay_state_head_sha = state_head_sha
        args.expected_generation_id = generation_id
        args.now = None
        return args

    def _expect_connected_cli_refusal(
        self, label: str, *, template: argparse.Namespace, state_bytes: Mapping[str, bytes],
        generation_id: str, generator_revision: str,
        derivation: tuple[dict[str, Any], dict[str, Any], str] | None = None,
        mutate_state: Any | None = None, mutate_args: Any | None = None,
    ) -> None:
        selected_state = dict(state_bytes)
        if mutate_state is not None:
            mutate_state(selected_state)
        flow_root, _checkout, state_repo, bare_repo, state_dir, state_head_sha = (
            self._new_workflow_state_repo(label, selected_state)
        )
        output_dir = flow_root / "processor-output"
        args = self._connected_replay_args(
            template, state_dir=state_dir, output_dir=output_dir,
            state_head_sha=state_head_sha, generation_id=generation_id,
        )
        if mutate_args is not None:
            mutate_args(args, flow_root)
        derivation_snapshot, derivation_readback_sha, derivation_envelope = derivation or (None, None, None)
        before_details = len(self.detail_calls)
        with (
            mock.patch.object(PROCESSOR, "generator_revision", return_value=generator_revision),
            self._derivation_git(
                snapshot=derivation_snapshot, journal_ref_sha=derivation_readback_sha,
                derivation=derivation_envelope,
            ),
        ):
            exit_code, _stdout, stderr = self._run_processor_cli_without_provider(args)
        self.assertEqual(exit_code, 1, stderr)
        result_path = output_dir / "upstream-catalogue-processing-result.json"
        self.assertTrue(result_path.is_file())
        self.assertEqual(PROCESSOR.load_json(result_path).get("status"), "retry")
        self.assertFalse((output_dir / "upstream-catalogue-checkpoint-receipt.json").exists())
        self.assertFalse((output_dir / PROCESSOR.REPLAY_PERSISTENCE_RECEIPT).exists())
        self.assertEqual(self._state_tree_bytes(state_dir), selected_state)
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(state_repo, "status", "--porcelain"), "")
        self.assertEqual(len(self.detail_calls), before_details)
        self.assertEqual(
            WORKFLOW_REPLAY_TESTS.git(
                bare_repo, "rev-parse", "refs/heads/automation/upstream-catalogue-state",
            ),
            state_head_sha,
        )

    def _assert_connected_b3_ordinary_identity_mismatch_refusal(
        self, label: str, *, template: argparse.Namespace,
        state_bytes: Mapping[str, bytes], b0: Mapping[str, Any], b3: Mapping[str, Any],
        generator_revision: str,
        derivation: tuple[dict[str, Any], dict[str, Any], str],
    ) -> None:
        """Reject an ordinary proposal deliberately stored at the trusted B3 path."""
        original_state = dict(state_bytes)
        index_rel = "sources/data_go_kr/index.json"
        b0_rel = f"sources/data_go_kr/generations/{b0['generation_id']}.json"
        b3_rel = f"sources/data_go_kr/generations/{b3['generation_id']}.json"
        self.assertIn(index_rel, original_state)
        self.assertIn(b0_rel, original_state)
        self.assertIn(b3_rel, original_state)
        self.assertEqual(self.state_snapshots[b3["generation_id"]], original_state)

        b0_checkpoint = json.loads(original_state[b0_rel])
        b3_checkpoint = json.loads(original_state[b3_rel])
        self.assertEqual(b0_checkpoint["generation_id"], b0["generation_id"])
        self.assertEqual(b3_checkpoint["generation_id"], b3["generation_id"])
        self.assertEqual(
            b3_checkpoint["generation_inputs"]["same_observation_derivation"],
            derivation[2],
        )

        # Removing only the derivation envelope reveals the exact ordinary B0
        # identity. B0 itself remains byte-for-byte untouched.
        ordinary_inputs = dict(b3_checkpoint["generation_inputs"])
        del ordinary_inputs["same_observation_derivation"]
        self.assertEqual(set(ordinary_inputs), PROCESSOR._GENERATION_IDENTITY_INPUT_KEYS)
        self.assertEqual(PROCESSOR._object_sha256(ordinary_inputs), b0["generation_id"])
        self.assertEqual(ordinary_inputs, b0_checkpoint["generation_inputs"])

        # Propose one distinct, valid ordinary input. Keep the proposal at the
        # trusted B3 filename so the unchanged CLI selects that path and must
        # reject the checkpoint/file identity mismatch before State writes.
        proposed_inputs = dict(ordinary_inputs)
        proposed_candidate_sha = hashlib.sha256(
            b"issue-761-r008-proposed-candidate\0"
            + bytes.fromhex(str(ordinary_inputs["candidate_sha256"])),
        ).hexdigest()
        self.assertRegex(proposed_candidate_sha, r"^[a-f0-9]{64}$")
        self.assertNotEqual(proposed_candidate_sha, ordinary_inputs["candidate_sha256"])
        proposed_inputs["candidate_sha256"] = proposed_candidate_sha
        proposed_generation_id = PROCESSOR._object_sha256(proposed_inputs)
        self.assertRegex(proposed_generation_id, r"^[a-f0-9]{64}$")
        self.assertNotEqual(proposed_generation_id, b0["generation_id"])
        self.assertNotEqual(proposed_generation_id, b3["generation_id"])

        proposed_checkpoint = copy.deepcopy(b3_checkpoint)
        proposed_checkpoint["generation_inputs"] = proposed_inputs
        proposed_checkpoint["generation_id"] = proposed_generation_id
        PROCESSOR.seal_checkpoint(proposed_checkpoint)
        self.assertEqual(PROCESSOR.verify_checkpoint(proposed_checkpoint), proposed_checkpoint)
        for field in (
            "source_id", "source_scope", "status", "observed_at", "last_observation",
            "observation_count", "input_artifacts", "outcome",
        ):
            self.assertEqual(proposed_checkpoint[field], b3_checkpoint[field])
        self.assertEqual(
            set(proposed_checkpoint) - {"generation_id", "generation_inputs", "checkpoint_sha256"},
            set(b3_checkpoint) - {"generation_id", "generation_inputs", "checkpoint_sha256"},
        )

        flow_root, checkout, state_repo, bare_repo, state_dir, old_sha = (
            self._new_workflow_state_repo(label, original_state)
        )
        state_git_prefix = ".datapan/upstream-catalogue-state/"
        b0_git_path = state_git_prefix + b0_rel
        b3_git_path = state_git_prefix + b3_rel
        index_git_path = state_git_prefix + index_rel
        bare_ref = "refs/heads/automation/upstream-catalogue-state"
        old_bare_sha = WORKFLOW_REPLAY_TESTS.git(bare_repo, "rev-parse", bare_ref)
        self.assertEqual(old_bare_sha, old_sha)
        original_index = json.loads(original_state[index_rel])
        original_rows = copy.deepcopy(original_index["generations"])
        b3_positions = [
            position for position, row in enumerate(original_rows)
            if isinstance(row, dict) and row.get("generation_id") == b3["generation_id"]
        ]
        self.assertEqual(len(b3_positions), 1)
        b3_position = b3_positions[0]
        proposal_row = {
            "generation_id": proposed_generation_id,
            "status": proposed_checkpoint["status"],
            "checkpoint": f"{proposed_generation_id}.json",
            "updated_at": proposed_checkpoint["last_heartbeat_at"],
            "candidate_sha256": proposed_candidate_sha,
        }
        proposed_index = copy.deepcopy(original_index)
        proposed_index["generations"][b3_position] = proposal_row
        self.assertEqual(
            [row for position, row in enumerate(proposed_index["generations"])
             if position != b3_position],
            [row for position, row in enumerate(original_rows) if position != b3_position],
        )
        self.assertEqual(
            next(row for row in proposed_index["generations"]
                 if row.get("generation_id") == b0["generation_id"]),
            next(row for row in original_rows if row.get("generation_id") == b0["generation_id"]),
        )

        proposed_checkpoint_bytes = json.dumps(
            proposed_checkpoint, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        proposed_index_bytes = json.dumps(
            proposed_index, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        (state_dir / b3_rel).write_bytes(proposed_checkpoint_bytes)
        (state_dir / index_rel).write_bytes(proposed_index_bytes)
        proposed_state = self._state_tree_bytes(state_dir)
        self.assertEqual(
            {path for path in original_state if original_state[path] != proposed_state[path]},
            {b3_rel, index_rel},
        )
        self.assertEqual(proposed_state[b0_rel], original_state[b0_rel])

        def committed_blob(repo: pathlib.Path, revision: str, path: str) -> bytes:
            return subprocess.run(
                ["git", "-C", str(repo), "show", f"{revision}:{path}"],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ).stdout

        for path, expected in (
            (b0_git_path, original_state[b0_rel]),
            (b3_git_path, original_state[b3_rel]),
            (index_git_path, original_state[index_rel]),
        ):
            self.assertEqual(committed_blob(state_repo, old_sha, path), expected)
            self.assertEqual(committed_blob(bare_repo, bare_ref, path), expected)

        output_dir = checkout / ".datapan/ci/upstream-catalogue-processing"
        args = self._connected_replay_args(
            template, state_dir=state_dir, output_dir=output_dir,
            state_head_sha=old_sha, generation_id=b3["generation_id"],
        )
        self.assertEqual(args.expected_generation_id, b3["generation_id"])
        self.assertEqual(args.same_observation_derivation, template.same_observation_derivation)
        before_details = len(self.detail_calls)
        derivation_snapshot, derivation_readback_sha, derivation_envelope = derivation
        with (
            mock.patch.object(PROCESSOR, "generator_revision", return_value=generator_revision),
            self._derivation_git(
                snapshot=derivation_snapshot, journal_ref_sha=derivation_readback_sha,
                derivation=derivation_envelope,
            ),
        ):
            exit_code, stdout, stderr = self._run_processor_cli_without_provider(args)
        self.assertEqual(exit_code, 1, stderr or stdout)
        self.assertEqual(len(self.detail_calls), before_details)
        result_path = output_dir / "upstream-catalogue-processing-result.json"
        result = PROCESSOR.load_json(result_path)
        self.assertEqual(result.get("status"), "retry")
        self.assertFalse(result.get("processing_replay", False))
        self.assertFalse(result.get("candidate_available", False))
        self.assertFalse((output_dir / "upstream-catalogue-checkpoint-receipt.json").exists())
        self.assertFalse((output_dir / PROCESSOR.REPLAY_PERSISTENCE_RECEIPT).exists())
        self.assertEqual(self._state_tree_bytes(state_dir), proposed_state)
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(state_repo, "rev-parse", "HEAD"), old_sha)
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(bare_repo, "rev-parse", bare_ref), old_bare_sha)
        state_porcelain = subprocess.run(
            ["git", "-C", str(state_repo), "status", "--porcelain=v1"],
            check=True, text=True, capture_output=True,
        ).stdout
        self.assertEqual(
            set(state_porcelain.splitlines()),
            {f" M {b3_git_path}", f" M {index_git_path}"},
        )

        # The real Claim body sees exit 1 and no checkpoint receipt, so its
        # outputs cannot satisfy the workflow's State CAS condition.
        common_claim_env = {
            "PROCESS_EXIT_CODE": str(exit_code),
            "PRODUCER_RUN_ID": str(args.producer_run_id),
            "PROCESSOR_RUN_ID": str(args.processor_run_id),
            "PROCESSOR_ARTIFACT_RUN_ID": str(args.processor_artifact_run_id),
            "REPOSITORY": "StatPan/datapan-registry",
            "EXPECTED_STATE_HEAD_SHA": old_sha,
        }
        claim_output = self._run_workflow_body(
            WORKFLOW_REPLAY_TESTS.workflow_python("Claim bounded request budget"),
            cwd=checkout, output_file=flow_root / "claim-identity-mismatch.outputs",
            env=common_claim_env,
        )
        self.assertEqual(claim_output.get("replay_candidate"), "false")
        self.assertEqual(claim_output.get("checkpoint_persisted"), "false")
        self.assertEqual(claim_output.get("replay_authenticated"), "false")
        self.assertFalse(
            claim_output.get("checkpoint_persisted") == "true" and exit_code != 1,
        )

        bundle_output = self._run_workflow_body(
            WORKFLOW_REPLAY_TESTS.workflow_python(
                "Validate the processor bundle and write a failure receipt if needed",
            ),
            cwd=flow_root, output_file=flow_root / "bundle-identity-mismatch.outputs",
            env={
                "DECISION": "process",
                "PROCESSOR_RUN_ID": str(args.processor_run_id),
                "PROCESSOR_ARTIFACT_RUN_ID": str(args.processor_artifact_run_id),
                "PRODUCER_RUN_ID": str(args.producer_run_id),
                "REPOSITORY": "StatPan/datapan-registry",
                "STATE_HEAD_SHA": old_sha,
                "CLAIM_SHA": "",
                "CLAIM_CHANGED": "false",
                "CLAIM_OUTCOME": "skipped",
            },
        )
        self.assertEqual(bundle_output.get("verified"), "false")
        self.assertEqual(bundle_output.get("replay"), "false")
        self.assertEqual(self._state_tree_bytes(state_dir), proposed_state)
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(state_repo, "rev-parse", "HEAD"), old_sha)
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(bare_repo, "rev-parse", bare_ref), old_bare_sha)
        for path, expected in (
            (b0_git_path, original_state[b0_rel]),
            (b3_git_path, original_state[b3_rel]),
            (index_git_path, original_state[index_rel]),
        ):
            self.assertEqual(committed_blob(state_repo, old_sha, path), expected)
            self.assertEqual(committed_blob(bare_repo, bare_ref, path), expected)

    def _assert_connected_workflow_replay(
        self, label: str, *, template: argparse.Namespace, state_bytes: Mapping[str, bytes],
        generation_id: str, generator_revision: str,
        derivation: tuple[dict[str, Any], dict[str, Any], str] | None = None,
    ) -> None:
        flow_root, checkout, state_repo, bare_repo, state_dir, old_sha = (
            self._new_workflow_state_repo(label, state_bytes)
        )
        output_dir = checkout / ".datapan/ci/upstream-catalogue-processing"
        args = self._connected_replay_args(
            template, state_dir=state_dir, output_dir=output_dir,
            state_head_sha=old_sha, generation_id=generation_id,
        )
        derivation_snapshot, derivation_readback_sha, derivation_envelope = derivation or (None, None, None)
        with (
            mock.patch.object(PROCESSOR, "generator_revision", return_value=generator_revision),
            self._derivation_git(
                snapshot=derivation_snapshot, journal_ref_sha=derivation_readback_sha,
                derivation=derivation_envelope,
            ),
        ):
            exit_code, stdout, stderr = self._run_processor_cli_without_provider(args)
        self.assertEqual(exit_code, 0, stderr or stdout)
        result_path = output_dir / "upstream-catalogue-processing-result.json"
        checkpoint_path = output_dir / "upstream-catalogue-checkpoint-receipt.json"
        replay_path = output_dir / PROCESSOR.REPLAY_PERSISTENCE_RECEIPT
        result_bytes = result_path.read_bytes()
        checkpoint_bytes = checkpoint_path.read_bytes()
        replay_bytes = replay_path.read_bytes()
        result = json.loads(result_bytes)
        checkpoint = json.loads(checkpoint_bytes)
        replay_receipt = json.loads(replay_bytes)
        self.assertEqual(result["status"], "idle")
        self.assertEqual(result["reason"], "exact_producer_delivery_replay")
        self.assertTrue(result["processing_replay"])
        self.assertEqual(checkpoint["generation_id"], generation_id)
        self.assertEqual(replay_receipt["generation_id"], generation_id)
        self.assertEqual(
            PROCESSOR.load_json(state_dir / f"sources/data_go_kr/generations/{generation_id}.json"),
            checkpoint,
        )
        selected_state = self._state_tree_bytes(state_dir)
        self.assertEqual(
            WORKFLOW_REPLAY_TESTS.git(state_repo, "rev-parse", "HEAD"), old_sha,
        )
        self.assertEqual(
            WORKFLOW_REPLAY_TESTS.git(
                bare_repo, "rev-parse", "refs/heads/automation/upstream-catalogue-state",
            ),
            old_sha,
        )

        # The real workflow Claim body rejects a different, valid Git commit
        # identity before it can authorize the State compare-and-swap.
        old_tree = WORKFLOW_REPLAY_TESTS.git(state_repo, "rev-parse", f"{old_sha}^{{tree}}")
        foreign_sha = subprocess.run(
            ["git", "-C", str(state_repo), "commit-tree", old_tree, "-p", old_sha, "-m", f"foreign {label}"],
            check=True, text=True, capture_output=True,
        ).stdout.strip()
        self.assertRegex(foreign_sha, r"^[a-f0-9]{40}$")
        claim_code = WORKFLOW_REPLAY_TESTS.workflow_python("Claim bounded request budget")
        common_claim_env = {
            "PROCESS_EXIT_CODE": "0",
            "PRODUCER_RUN_ID": str(args.producer_run_id),
            "PROCESSOR_RUN_ID": str(args.processor_run_id),
            "PROCESSOR_ARTIFACT_RUN_ID": str(args.processor_artifact_run_id),
            "REPOSITORY": "StatPan/datapan-registry",
        }

        def claim(expected_head: str, suffix: str) -> dict[str, str]:
            return self._run_workflow_body(
                claim_code, cwd=checkout, output_file=flow_root / f"claim-{suffix}.outputs",
                env={**common_claim_env, "EXPECTED_STATE_HEAD_SHA": expected_head},
            )

        wrong_head = claim(foreign_sha, "wrong-real-head")
        self.assertEqual(wrong_head.get("replay_candidate"), "true")
        self.assertEqual(wrong_head.get("replay_authenticated"), "false")
        self.assertEqual(self._state_tree_bytes(state_dir), selected_state)
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(state_repo, "rev-parse", "HEAD"), old_sha)
        self.assertEqual(
            WORKFLOW_REPLAY_TESTS.git(
                bare_repo, "rev-parse", "refs/heads/automation/upstream-catalogue-state",
            ),
            old_sha,
        )

        # A receipt that disagrees with the selected State checkpoint is not a
        # candidate for commit, even when its JSON remains well formed.
        checkpoint_receipt = json.loads(checkpoint_bytes)
        checkpoint_receipt["checkpoint_sha256"] = "f" * 64
        checkpoint_path.write_text(json.dumps(checkpoint_receipt, sort_keys=True), encoding="utf-8")
        tampered_receipt = claim(old_sha, "tampered-checkpoint-receipt")
        self.assertEqual(tampered_receipt.get("replay_authenticated"), "false")
        checkpoint_path.write_bytes(checkpoint_bytes)

        # A resealed workflow copy still has to authenticate the stored
        # checkpoint seal against the State bytes and the replay receipt.
        state_checkpoint_path = state_dir / f"sources/data_go_kr/generations/{generation_id}.json"
        state_checkpoint_bytes = state_checkpoint_path.read_bytes()
        invalid_checkpoint = json.loads(state_checkpoint_bytes)
        invalid_checkpoint["last_heartbeat_at"] = "2026-10-12T00:00:00Z"
        invalid_checkpoint_bytes = json.dumps(invalid_checkpoint, sort_keys=True).encode("utf-8") + b"\n"
        state_checkpoint_path.write_bytes(invalid_checkpoint_bytes)
        checkpoint_path.write_bytes(invalid_checkpoint_bytes)
        tampered_seal = claim(old_sha, "tampered-state-checkpoint-seal")
        self.assertEqual(tampered_seal.get("replay_authenticated"), "false")
        state_checkpoint_path.write_bytes(state_checkpoint_bytes)
        checkpoint_path.write_bytes(checkpoint_bytes)

        replay_receipt_value = json.loads(replay_bytes)
        replay_receipt_value["collector_admission_sha256"] = "e" * 64
        replay_path.write_text(json.dumps(replay_receipt_value, sort_keys=True), encoding="utf-8")
        tampered_replay = claim(old_sha, "tampered-replay-receipt")
        self.assertEqual(tampered_replay.get("replay_authenticated"), "false")
        replay_path.write_bytes(replay_bytes)
        self.assertEqual(self._state_tree_bytes(state_dir), selected_state)

        successful_claim = claim(old_sha, "positive")
        self.assertEqual(successful_claim.get("replay_candidate"), "true")
        self.assertEqual(successful_claim.get("checkpoint_persisted"), "true")
        self.assertEqual(successful_claim.get("replay_authenticated"), "true")
        changed_paths = WORKFLOW_REPLAY_TESTS.git(
            state_repo, "status", "--porcelain=v1", "--untracked-files=all",
        ).splitlines()
        self.assertTrue(changed_paths)
        self.assertTrue(all(".datapan/upstream-catalogue-state/" in row for row in changed_paths))
        claim_sha = WORKFLOW_REPLAY_TESTS.Issue761QuarantineReplayTest.commit_state(
            self, state_repo, f"publish {label} exact replay CAS",
        )
        self.assertNotEqual(claim_sha, old_sha)
        WORKFLOW_REPLAY_TESTS.Issue761QuarantineReplayTest.push_state(
            self, state_repo, expected=old_sha,
        )
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(state_repo, "rev-parse", "HEAD"), claim_sha)
        self.assertEqual(
            WORKFLOW_REPLAY_TESTS.git(
                bare_repo, "rev-parse", "refs/heads/automation/upstream-catalogue-state",
            ),
            claim_sha,
        )

        bundle_code = WORKFLOW_REPLAY_TESTS.workflow_python(
            "Validate the processor bundle and write a failure receipt if needed",
        )
        bundle_env = {
            "DECISION": "process",
            "PROCESSOR_RUN_ID": str(args.processor_run_id),
            "PROCESSOR_ARTIFACT_RUN_ID": str(args.processor_artifact_run_id),
            "PRODUCER_RUN_ID": str(args.producer_run_id),
            "REPOSITORY": "StatPan/datapan-registry",
            "STATE_HEAD_SHA": old_sha,
            "CLAIM_SHA": claim_sha,
            "CLAIM_CHANGED": "true",
            "CLAIM_OUTCOME": "success",
        }

        def verify_bundle(old_state_sha: str, published_sha: str, suffix: str) -> dict[str, str]:
            result_path.write_bytes(result_bytes)
            return self._run_workflow_body(
                bundle_code, cwd=flow_root, output_file=flow_root / f"bundle-{suffix}.outputs",
                env={**bundle_env, "STATE_HEAD_SHA": old_state_sha, "CLAIM_SHA": published_sha},
            )

        verified = verify_bundle(old_sha, claim_sha, "positive")
        self.assertEqual(verified.get("verified"), "true")
        self.assertEqual(verified.get("replay"), "true")
        self.assertEqual(verified.get("status"), "idle")
        wrong_old_pair = verify_bundle(foreign_sha, claim_sha, "wrong-old-sha")
        self.assertEqual(wrong_old_pair.get("verified"), "false")
        wrong_current_pair = verify_bundle(old_sha, old_sha, "wrong-current-sha")
        self.assertEqual(wrong_current_pair.get("verified"), "false")
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(state_repo, "rev-parse", "HEAD"), claim_sha)
        self.assertEqual(
            WORKFLOW_REPLAY_TESTS.git(
                bare_repo, "rev-parse", "refs/heads/automation/upstream-catalogue-state",
            ),
            claim_sha,
        )

    def _assert_old_git_tree_rejects_reclassified_checkpoint(
        self, *, state_bytes: Mapping[str, bytes], checkpoint: dict[str, Any],
        generator_revision: str,
    ) -> None:
        """Keep B0 provenance and reject a reclassified proposal absent from B3 history."""
        label = "derived-checkpoint-reclassified-as-ordinary"
        flow_root, checkout, state_repo, bare_repo, state_dir, old_sha = (
            self._new_workflow_state_repo(label, state_bytes)
        )
        rewritten = dict(state_bytes)
        original_id = checkpoint["generation_id"]
        old_relative = f"sources/data_go_kr/generations/{original_id}.json"
        index_relative = "sources/data_go_kr/index.json"
        old_index = json.loads(state_bytes[index_relative])
        old_generation_ids = {
            row.get("generation_id") for row in old_index.get("generations", [])
            if isinstance(row, dict)
        }
        self.assertIn(original_id, old_generation_ids)
        first_rows = HANDOFF.validate_ledger(old_index["collector_handoff"])["admitted_observations"]
        self.assertEqual(len(first_rows), 1)
        first_admission = first_rows[0]
        self.assertEqual(PROCESSOR._replay_admission(checkpoint, old_index), first_admission)
        first_admission_id = first_admission["generation_id"]
        first_admission_relative = (
            f"sources/data_go_kr/generations/{first_admission_id}.json"
        )
        self.assertIn(first_admission_id, old_generation_ids)
        self.assertIn(first_admission_relative, state_bytes)
        first_admission_checkpoint = json.loads(state_bytes[first_admission_relative])
        self.assertEqual(first_admission_checkpoint["generation_id"], first_admission_id)
        self.assertEqual(
            PROCESSOR._object_sha256(first_admission_checkpoint["generation_inputs"]),
            first_admission_id,
        )
        stripped_inputs = copy.deepcopy(checkpoint["generation_inputs"])
        stripped_inputs.pop("same_observation_derivation")
        stripped_only_id = PROCESSOR._object_sha256(stripped_inputs)
        # B3's ordinary fields are the original B0 epoch. Removing only the
        # derivation envelope therefore resolves to the first durable B0 row;
        # it must never overwrite or evict that authentic provenance.
        self.assertEqual(stripped_inputs, first_admission_checkpoint["generation_inputs"])
        self.assertEqual(stripped_only_id, first_admission_id)
        self.assertIn(stripped_only_id, old_generation_ids)
        first_admission_git_relative = (
            f".datapan/upstream-catalogue-state/{first_admission_relative}"
        )
        first_admission_git_blob = subprocess.run(
            ["git", "-C", str(state_repo), "show", f"{old_sha}:{first_admission_git_relative}"],
            check=True, capture_output=True,
        ).stdout
        self.assertEqual(first_admission_git_blob, state_bytes[first_admission_relative])
        forged = json.loads(rewritten.pop(old_relative))
        forged["generation_inputs"].pop("same_observation_derivation")
        untrusted_generator_revision = hashlib.sha256(
            b"datapan/issue-776/untrusted-reclassified-generator-revision/v1\0"
            + generator_revision.encode("ascii")
        ).hexdigest()
        forged["generation_inputs"]["generator_revision"] = untrusted_generator_revision
        ordinary_id = PROCESSOR._object_sha256(forged["generation_inputs"])
        self.assertNotEqual(ordinary_id, original_id)
        self.assertNotEqual(ordinary_id, first_admission_id)
        self.assertNotIn(ordinary_id, old_generation_ids)
        forged["generation_id"] = ordinary_id
        PROCESSOR.seal_checkpoint(forged)
        new_relative = f"sources/data_go_kr/generations/{ordinary_id}.json"
        self.assertNotIn(new_relative, state_bytes)
        self.assertEqual(rewritten[first_admission_relative], state_bytes[first_admission_relative])
        old_git_relative = f".datapan/upstream-catalogue-state/{old_relative}"
        new_git_relative = f".datapan/upstream-catalogue-state/{new_relative}"
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(state_repo), "cat-file", "-e", f"{old_sha}:{old_git_relative}"],
                check=False, capture_output=True,
            ).returncode,
            0,
        )
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", str(state_repo), "cat-file", "-e", f"{old_sha}:{new_git_relative}"],
                check=False, capture_output=True,
            ).returncode,
            0,
        )
        rewritten[new_relative] = json.dumps(
            forged, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        index = json.loads(rewritten[index_relative])
        matches = [row for row in index["generations"] if row.get("generation_id") == original_id]
        self.assertEqual(len(matches), 1)
        matches[0]["generation_id"] = ordinary_id
        if "checkpoint" in matches[0]:
            matches[0]["checkpoint"] = f"{ordinary_id}.json"
        rewritten[index_relative] = json.dumps(
            index, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        changed_state_paths = {
            path for path in set(state_bytes) | set(rewritten)
            if state_bytes.get(path) != rewritten.get(path)
        }
        self.assertEqual(changed_state_paths, {old_relative, new_relative, index_relative})
        for relative, content in rewritten.items():
            path = state_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (state_dir / old_relative).unlink(missing_ok=True)

        args = self._args(7, generator_revision=untrusted_generator_revision)
        args.state_dir = state_dir
        args.output_dir = checkout / ".datapan/ci/upstream-catalogue-processing"
        args.expected_generation_id = ordinary_id
        args.replay_state_head_sha = old_sha
        with mock.patch.object(
            PROCESSOR, "generator_revision", return_value=untrusted_generator_revision,
        ):
            exit_code, stdout, stderr = self._run_processor_cli_without_provider(args)
        # The CLI and checkpoint intentionally share an untrusted, altered
        # generator revision so the proposed ordinary ID is distinct from B0.
        # Its replay-shaped result is only a proposal: the workflow must check
        # that ID against immutable B3 history before any State CAS.
        self.assertEqual(exit_code, 0, stderr or stdout)
        result_path = args.output_dir / "upstream-catalogue-processing-result.json"
        replay_path = args.output_dir / PROCESSOR.REPLAY_PERSISTENCE_RECEIPT
        result_value = PROCESSOR.load_json(result_path)
        self.assertEqual(result_value.get("reason"), "exact_producer_delivery_replay")
        self.assertTrue(replay_path.is_file())
        proposed_state = self._state_tree_bytes(state_dir)
        proposed_checkpoint = json.loads(proposed_state[new_relative])
        proposed_index = json.loads(proposed_state[index_relative])
        replay_receipt = PROCESSOR.load_json(replay_path)
        checkpoint_receipt = PROCESSOR.load_json(
            args.output_dir / "upstream-catalogue-checkpoint-receipt.json",
        )
        self.assertEqual(checkpoint_receipt, proposed_checkpoint)
        self.assertEqual(
            PROCESSOR.verify_replay_persistence_receipt(
                replay_receipt,
                prior_checkpoint=forged,
                current_checkpoint=proposed_checkpoint,
                prior_index=index,
                current_index=proposed_index,
                result=result_value,
                state_head_sha=old_sha,
            ),
            replay_receipt,
        )

        # The workflow reads the old commit object by the new ordinary ID.
        # That path was never present in the selected B3 commit, so no CAS is
        # authorized even though the proposed current checkpoint is resealed.
        claim = self._run_workflow_body(
            WORKFLOW_REPLAY_TESTS.workflow_python("Claim bounded request budget"),
            cwd=checkout, output_file=flow_root / "claim-reclassified.outputs",
            env={
                "EXPECTED_STATE_HEAD_SHA": old_sha,
                "PROCESS_EXIT_CODE": "0",
                "PRODUCER_RUN_ID": str(args.producer_run_id),
                "PROCESSOR_RUN_ID": str(args.processor_run_id),
                "PROCESSOR_ARTIFACT_RUN_ID": str(args.processor_artifact_run_id),
                "REPOSITORY": "StatPan/datapan-registry",
            },
        )
        self.assertEqual(claim.get("replay_candidate"), "true")
        self.assertEqual(claim.get("replay_authenticated"), "false")
        self.assertEqual(WORKFLOW_REPLAY_TESTS.git(state_repo, "rev-parse", "HEAD"), old_sha)
        self.assertEqual(
            WORKFLOW_REPLAY_TESTS.git(
                bare_repo, "rev-parse", "refs/heads/automation/upstream-catalogue-state",
            ),
            old_sha,
        )
        self.assertEqual(self._state_tree_bytes(state_dir), proposed_state)

    def _run_claim_and_worker(
        self, attempt: int, *, resume: pathlib.Path | None = None,
        derivation: dict[str, Any] | None = None,
        expected_generation_id: str | None = None,
        claim_only_return: bool = False,
        generator_revision: str | None = None,
        composition_baseline: pathlib.Path | None = None,
        resume_parent_bundle: pathlib.Path | None = None,
        canonical_parent_bundle: pathlib.Path | None = None,
        journal: dict[str, Any] | None = None,
        journal_ref_sha: str | None = None,
        max_attempts: int = 1,
        max_queue: int = 1,
        retries_per_detail: int = 2,
        fetcher: Any | None = None,
        resolver_fetcher: Any | None = None,
        expected_worker_code: int = 0,
        expected_worker_status: str | tuple[str, ...] = "ready",
        expected_claim_code: int = 0,
        expected_claim_status: str = "enriching",
        current_main_sha: str | None = None,
        expected_claim_error: str | None = None,
        extractor_revision_value: str | None = None,
    ) -> dict[str, Any]:
        args = self._args(
            attempt, generator_revision=generator_revision,
            max_attempts=max_attempts, max_queue=max_queue,
            retries_per_detail=retries_per_detail,
        )
        args.expected_generation_id = expected_generation_id
        if resume is not None:
            args.resume_enrichment_evidence = resume
        if derivation is not None:
            envelope_path = self.helper.root / f"derivation-{attempt}.json"
            envelope_path.write_bytes(DERIVATION.canonical_json(derivation) + b"\n")
            baseline_path = self.helper.root / f"composition-baseline-{attempt}.json"
            baseline_path.write_bytes(composition_baseline.read_bytes())
            journal_path = self.helper.root / f"journal-{attempt}.json"
            journal_path.write_text(json.dumps(journal, sort_keys=True), encoding="utf-8")
            args.same_observation_derivation = envelope_path
            args.composition_baseline = baseline_path
            args.current_main_root = self.helper.root
            args.derivation_journal = journal_path
            args.derivation_journal_ref_sha = journal_ref_sha
            args.resume_parent_bundle_dir = resume_parent_bundle
            args.canonical_parent_bundle_dir = canonical_parent_bundle
            args.resume_enrichment_evidence = resume_parent_bundle / "upstream-catalogue-enrichment-evidence.json"
            args.canonical_update_pr_helper = ROOT / "scripts/canonical_update_pr.py"
            args.canonical_update_journal_schema = ROOT / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json"

        processor_run = str(args.processor_run_id)
        self.claim_runs.append(processor_run)
        worker_fetcher = fetcher or self._fetch
        fixed_clock = lambda: self.now
        revision_patch = (
            mock.patch.object(PROCESSOR, "generator_revision", return_value=args.test_generator_revision)
            if hasattr(args, "test_generator_revision")
            else mock.patch.object(PROCESSOR, "generator_revision", wraps=PROCESSOR.generator_revision)
        )
        extractor_patch = (
            mock.patch.object(PROCESSOR, "extractor_revision", return_value=extractor_revision_value)
            if extractor_revision_value is not None
            else mock.patch.object(PROCESSOR, "extractor_revision", wraps=PROCESSOR.extractor_revision)
        )
        with revision_patch, extractor_patch, self._derivation_git(
            snapshot=journal, journal_ref_sha=journal_ref_sha, derivation=derivation,
            current_main_sha=current_main_sha,
        ):
            args.claim_only = True
            if expected_claim_error is not None:
                with self.assertRaisesRegex(ValueError, expected_claim_error):
                    PROCESSOR.process(
                        args, fetcher=worker_fetcher, resolver_fetcher=resolver_fetcher,
                        sleeper=lambda _delay: None, clock=fixed_clock,
                    )
                return {}
            claim_code, claim = PROCESSOR.process(
                args, fetcher=worker_fetcher, resolver_fetcher=resolver_fetcher,
                sleeper=lambda _delay: None, clock=fixed_clock,
            )
            self.assertEqual(claim_code, expected_claim_code, json.dumps(claim, sort_keys=True))
            self.assertEqual(claim["status"], expected_claim_status)
            if claim_code != 0:
                return claim
            if claim_only_return:
                return claim
            args.claim_only = False
            args.require_durable_reservation = True
            if derivation is None:
                worker_code, worker = PROCESSOR.process(
                    args, fetcher=worker_fetcher, resolver_fetcher=resolver_fetcher,
                    sleeper=lambda _delay: None, clock=fixed_clock,
                )
            else:
                worker_code, worker = PROCESSOR.process(
                    args, fetcher=worker_fetcher, resolver_fetcher=resolver_fetcher,
                    sleeper=lambda _delay: None, clock=fixed_clock,
                )
        self.assertEqual(worker_code, expected_worker_code, worker.get("outcome"))
        if isinstance(expected_worker_status, tuple):
            self.assertIn(worker["status"], expected_worker_status)
        else:
            self.assertEqual(worker["status"], expected_worker_status)
        self.assertEqual(worker["observation_count"], 1)
        self.assertEqual(worker["observed_at"], self.now_text)
        checkpoint_path = self.helper.state_dir / "sources/data_go_kr/generations" / f"{worker['generation_id']}.json"
        PROCESSOR.bind_output_artifact_id(
            self.helper.state_dir, "data_go_kr", worker["generation_id"],
            str(99000000020 + attempt), ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json",
            processor_run_id=processor_run,
            processor_artifact_run_id=str(args.processor_artifact_run_id),
            artifact_expires_at=self.output_expiry,
        )
        bound = PROCESSOR.load_json(checkpoint_path, maximum_bytes=PROCESSOR.STATE_FILE_LIMIT)
        bundle = self.helper.root / f"bundle-{attempt}"
        if bundle.exists():
            shutil.rmtree(bundle)
        shutil.copytree(self.helper.output_dir, bundle)
        self.output_by_generation[bound["generation_id"]] = bundle
        self.checkpoints[bound["generation_id"]] = bound
        self.state_snapshots[bound["generation_id"]] = self._state_tree_bytes(self.helper.state_dir)
        return bound

    @contextmanager
    def _derivation_git(
        self, *, snapshot: dict[str, Any] | None, journal_ref_sha: str | None,
        derivation: dict[str, Any] | None, current_main_sha: str | None = None,
    ):
        """Stub only git's remote/ref boundary; keep validator and local content checks real."""
        if derivation is None:
            yield
            return
        original_run = subprocess.run
        baseline = derivation["composition_baseline"]
        main_sha = current_main_sha or baseline["main_sha"]
        # Claim rejects a moved main before consuming its current manifest.
        # The exact content is therefore irrelevant in that negative case;
        # keep the old manifest available so the test fails on the intended
        # head guard rather than in the Git adapter.
        main_manifest = self.current_manifests.get(main_sha, self.current_manifests[baseline["main_sha"]])
        c_row = snapshot["records"][derivation["canonical_parent_readback"]["journal_record_index"]]
        c_ack = next(row for row in c_row["acknowledgements"] if row.get("status") == "merged")
        c_run_id = int(c_ack["run_id"])
        c_run_attempt = int(c_ack["run_attempt"])
        c_workflow_id = 912345
        c_completed_at = (self.now - dt.timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
        c_policy = read_json(ROOT / "policy/upstream-catalogue-health.json")
        c_run = {
            "id": c_run_id, "run_attempt": c_run_attempt, "workflow_id": c_workflow_id,
            "path": c_policy["promotion_state"]["promotion_workflow_path"],
            "event": "workflow_run", "head_branch": "main", "head_sha": c_ack["source_sha"],
            "status": "completed", "conclusion": "success", "completed_at": c_completed_at,
            "repository": {"full_name": "StatPan/datapan-registry"},
            "head_repository": {"full_name": "StatPan/datapan-registry"},
        }
        c_job = {
            "id": 912346, "run_id": c_run_id, "run_attempt": c_run_attempt,
            "head_sha": c_ack["source_sha"], "status": "completed", "conclusion": "success",
            "completed_at": c_completed_at,
        }

        def fake_run(argv, *args, **kwargs):
            command = tuple(str(item) for item in argv)
            if command[:2] == ("gh", "api"):
                endpoint = command[2]
                if endpoint.endswith("/actions/workflows/canonical-update-promotion.yml"):
                    value: Any = {
                        "id": c_workflow_id,
                        "path": c_policy["promotion_state"]["promotion_workflow_path"],
                    }
                elif endpoint == f"repos/StatPan/datapan-registry/actions/runs/{c_run_id}/attempts/{c_run_attempt}":
                    value = c_run
                elif endpoint.startswith(f"repos/StatPan/datapan-registry/actions/runs/{c_run_id}/attempts/{c_run_attempt}/jobs?"):
                    value = {"total_count": 1, "jobs": [c_job]}
                else:
                    raise AssertionError(f"unexpected exact C trust endpoint: {endpoint}")
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(value), stderr="")
            if command[:2] == ("git", "ls-remote"):
                ref = command[-1]
                sha = journal_ref_sha if ref.endswith("canonical-update-state") else main_sha
                result = subprocess.CompletedProcess(argv, 0, stdout=f"{sha}\t{ref}\n", stderr="")
                return result
            if command[:3] == ("git", "rev-parse", "HEAD"):
                return subprocess.CompletedProcess(argv, 0, stdout=f"{main_sha}\n", stderr="")
            if len(command) == 3 and command[:2] == ("git", "show"):
                revision = command[2]
                if revision.endswith(":manifest.json"):
                    observed_main = revision.split(":", 1)[0]
                    data = self.current_manifests.get(observed_main, main_manifest)
                elif revision.endswith(":data/data-go-kr.registry.json"):
                    data = (
                        f"version https://git-lfs.github.com/spec/v1\n"
                        f"oid sha256:{baseline['registry_sha256']}\n"
                        f"size {baseline['registry_bytes']}\n"
                    ).encode("ascii")
                else:
                    return original_run(argv, *args, **kwargs)
                if kwargs.get("text"):
                    data = data.decode("utf-8")
                return subprocess.CompletedProcess(argv, 0, stdout=data, stderr="")
            if command[:2] == ("git", "merge-base") and len(command) == 5 and command[2] == "--is-ancestor":
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            result = original_run(argv, *args, **kwargs)
            if len(command) > 1 and command[1].endswith("compose-upstream-catalogue-candidate.py") and result.returncode:
                raise AssertionError(f"composer failed: {result.stderr[-4000:]}")
            return result

        with mock.patch("subprocess.run", side_effect=fake_run):
            yield

    def _admitted_original(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        index = PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")
        handoff = HANDOFF
        admission = next(
            row for row in handoff.validate_ledger(index["collector_handoff"])["admitted_observations"]
            if row["producer_run_id"] == self.observation_run
        )
        return DERIVATION.original_observation_from_checkpoint(checkpoint, admission)

    def _parent_ref(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        bundle = self.output_by_generation[checkpoint["generation_id"]]
        evidence_bytes = (bundle / "upstream-catalogue-enrichment-evidence.json").read_bytes()
        return DERIVATION.processor_parent_reference(
            checkpoint, repository="StatPan/datapan-registry",
            original_observation=self._admitted_original(checkpoint),
            enrichment_evidence=json.loads(evidence_bytes), enrichment_evidence_bytes=evidence_bytes,
        )

    def _synthetic_c_journal(self, checkpoint: dict[str, Any], number: int) -> tuple[dict[str, Any], dict[str, Any]]:
        bundle = self.output_by_generation[checkpoint["generation_id"]]
        payload = (bundle / "composed-candidate.registry.json").read_bytes()
        registry_sha = hashlib.sha256(payload).hexdigest()
        registry_path = DERIVATION.SAFE_PATH
        source_manifest = {
            "source_registry": registry_path,
            "artifacts": [{"kind": "registry", "path": registry_path, "bytes": len(payload), "sha256": registry_sha}],
        }
        merge_manifest_sha = DERIVATION.object_sha256(source_manifest)
        current_manifest = {**source_manifest, "test_only_source_commit": number}
        current_manifest_bytes = DERIVATION.canonical_json(current_manifest)
        current_manifest_sha = hashlib.sha256(current_manifest_bytes).hexdigest()
        merge_sha = f"{number:040x}"
        source_head = f"{number + 100:040x}"
        main_sha = f"{number + 300:040x}"
        journal_ref_sha = f"{number + 200:040x}"
        self.current_manifests[main_sha] = current_manifest_bytes
        pr_number = 9000 + number
        run_id = 99000001000 + number
        body = f"Synthetic test-only PR {pr_number}; no remote PR exists.\n"
        row = copy.deepcopy(read_json(FIXTURES / "native-merged-c-row.json")["journal_record"])
        row.pop("superseded_by", None)
        candidate = row["candidate"]
        candidate.update({
            "repository": "StatPan/datapan-registry", "source_id": "data_go_kr",
            "scope": "aggregate_supported_catalog", "generation_id": checkpoint["generation_id"],
            "head_sha": source_head, "manifest_sha256": merge_manifest_sha,
            "registry_path": DERIVATION.SAFE_PATH, "registry_bytes": len(payload),
            "registry_sha256": registry_sha,
            "composition_receipt_sha256": hashlib.sha256(
                (bundle / "composition-receipt.json").read_bytes(),
            ).hexdigest(),
        })
        row["ownership"].update({
            "branch": f"automation/canonical-update/synthetic-{number}",
            "expected_head_sha": source_head, "body": body,
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
        })
        row["pr"].update({"number": pr_number, "state": "merged", "merge_commit_sha": merge_sha})
        row["acknowledgements"] = [{
            "status": "merged", "observed_at": (self.now - dt.timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
            "source_sha": merge_sha, "manifest_sha256": merge_manifest_sha,
            "run_id": run_id, "run_attempt": 1,
            "run_url": f"https://github.com/StatPan/datapan-registry/actions/runs/{run_id}/attempts/1",
            "evidence_reference": "test-only synthetic C merge acknowledgement",
            "artifact_identity": {"path": DERIVATION.SAFE_PATH, "bytes": len(payload), "sha256": registry_sha},
            "publication_revision": None, "publication_pointer_revision": None,
            "read_back_sha256": None, "read_back_bytes": None, "read_back_verified": False,
        }]
        journal = {
            "schema_version": "datapan.canonical-update-promotion-journal.v1",
            "repository": "StatPan/datapan-registry", "updated_at": self.now_text,
            "records": [row],
        }
        readback = DERIVATION.canonical_parent_readback_reference(
            journal, journal_ref_sha=journal_ref_sha, record_index=0,
        )
        baseline = {
            "main_sha": main_sha, "manifest_sha256": current_manifest_sha,
            "registry_path": DERIVATION.SAFE_PATH, "registry_sha256": registry_sha,
            "registry_bytes": len(payload),
        }
        return journal, {"readback": readback, "baseline": baseline, "payload": payload}

    def _prepare_authenticated_plan(
        self,
        target: dict[str, Any],
        journal: dict[str, Any],
        c: dict[str, Any],
        *,
        label: str,
        mutate_pr_readback: bool = False,
        current_main_sha: str | None = None,
        current_manifest_bytes: bytes | None = None,
        journal_unavailable: bool = False,
        current_identity_override: dict[str, Any] | None = None,
        admission_value_override: Any | None = None,
        authenticated_overrides: dict[str, Any] | None = None,
        source_checkout_head: str | None = None,
        omitted_authenticated_fields: set[str] | None = None,
        pr_cli_state: str = "MERGED",
        pr_rest_merged: Any = True,
        include_pr_rest_merged: bool = True,
    ) -> dict[str, Any]:
        """Run the actual prepare CLI coordinator with remote boundaries stubbed."""
        main_root = self.helper.root / f"prepared-main-{label}"
        source_root = self.helper.root / f"prepared-source-{label}"
        output_root = self.helper.root / f"prepared-output-{label}"
        main_root.mkdir(parents=True, exist_ok=True)
        source_root.mkdir(parents=True, exist_ok=True)
        for name in ("scripts", "schemas", "policy"):
            (main_root / name).symlink_to(ROOT / name, target_is_directory=True)
        # The production snapshot loader rejects paths escaping a checkout via
        # symlinked parents, so this test checkout needs the pinned source files
        # as ordinary local files rather than a contracts symlink.
        shutil.copytree(ROOT / "contracts", main_root / "contracts")
        (main_root / "data").mkdir()
        (main_root / "data/provider-index.json").write_bytes(self.helper.provider_index_path.read_bytes())

        baseline = c["baseline"]
        prepared_main_sha = current_main_sha or baseline["main_sha"]
        payload = c["payload"]
        manifest_bytes = current_manifest_bytes or self.current_manifests[baseline["main_sha"]]
        self.current_manifests[prepared_main_sha] = manifest_bytes
        (main_root / "manifest.json").write_bytes(manifest_bytes)
        pointer = (
            "version https://git-lfs.github.com/spec/v1\n"
            f"oid sha256:{baseline['registry_sha256']}\n"
            f"size {baseline['registry_bytes']}\n"
        ).encode("ascii")
        (main_root / "data/data-go-kr.registry.json").write_bytes(pointer)
        canonical_path = main_root / ".datapan/current-canonical/data/data-go-kr.registry.json"
        canonical_path.parent.mkdir(parents=True, exist_ok=True)
        canonical_path.write_bytes(payload)
        (source_root / "policy").mkdir()
        (source_root / "data").mkdir()
        (source_root / "policy/source-refresh.json").write_bytes(self.helper.policy_path.read_bytes())
        (source_root / "data/provider-index.json").write_bytes(self.helper.provider_index_path.read_bytes())
        (source_root / "data/data-go-kr.registry.json").write_bytes(self.helper.baseline_path.read_bytes())

        archives: dict[str, bytes] = {}
        checkpoints = dict(self.checkpoints)
        checkpoints.update({
            str(cp["generation_id"]): cp
            for cp in (target,)
        })
        for generation_id, checkpoint in checkpoints.items():
            bundle_dir = self.output_by_generation.get(generation_id)
            if bundle_dir is None:
                continue
            archive_path = self.helper.root / f"{label}-{generation_id}.zip"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for relative in (*DERIVATION.PROCESSOR_BUNDLE_FILES, DERIVATION.CHECKPOINT_RECEIPT):
                    archive.write(bundle_dir / relative, relative)
            archives[str(checkpoint["output_artifact"]["artifact_id"])] = archive_path.read_bytes()

        metadata_by_id: dict[str, dict[str, Any]] = {}
        run_by_id: dict[str, dict[str, Any]] = {}
        for checkpoint in checkpoints.values():
            locator = checkpoint["output_artifact"]
            if str(locator.get("artifact_id")) not in archives:
                continue
            run_id, attempt, _name = PROMOTION.processor_attempt_from_locator(checkpoint)
            head_sha = self.observation_head
            run_by_id[run_id] = {
                "id": int(run_id), "run_attempt": int(attempt),
                "name": PROMOTION.PROCESSOR_WORKFLOW_NAME,
                "path": PROMOTION.PROCESSOR_WORKFLOW_PATH,
                "repository": {"full_name": "StatPan/datapan-registry"},
                "head_repository": {"full_name": "StatPan/datapan-registry"},
                "head_branch": "main", "head_sha": head_sha,
                "event": "schedule", "status": "completed", "conclusion": "success",
            }
            raw_archive = archives[str(locator["artifact_id"])]
            metadata_by_id[str(locator["artifact_id"])] = {
                "id": int(locator["artifact_id"]), "name": locator["name"],
                "expired": False, "expires_at": locator["expires_at"],
                "size_in_bytes": len(raw_archive),
                "workflow_run": {"id": int(run_id), "head_sha": head_sha, "head_branch": "main"},
            }

        policy = json.loads((ROOT / "policy/upstream-catalogue-health.json").read_text(encoding="utf-8"))
        current_c = journal["records"][c["readback"]["journal_record_index"]]
        ack = next(row for row in current_c["acknowledgements"] if row.get("status") == "merged")
        c_run_id = int(ack["run_id"])
        c_run_attempt = int(ack["run_attempt"])
        c_workflow_id = 912345
        c_completed_at = (self.now - dt.timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
        c_run = {
            "id": c_run_id, "run_attempt": c_run_attempt,
            "workflow_id": c_workflow_id,
            "path": policy["promotion_state"]["promotion_workflow_path"],
            "event": "workflow_run", "head_branch": "main",
            "head_sha": ack["source_sha"], "status": "completed", "conclusion": "success",
            "completed_at": c_completed_at,
            "repository": {"full_name": "StatPan/datapan-registry"},
            "head_repository": {"full_name": "StatPan/datapan-registry"},
        }
        c_job = {
            "id": 912346, "run_id": c_run_id, "run_attempt": c_run_attempt,
            "head_sha": ack["source_sha"], "status": "completed", "conclusion": "success",
            "completed_at": c_completed_at,
        }

        def fake_health_subprocess(argv, *args, **kwargs):
            command = tuple(str(part) for part in argv)
            if command[:3] == ("git", "merge-base", "--is-ancestor"):
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if command == ("git", "ls-remote", "--heads", "origin", "refs/heads/main"):
                return subprocess.CompletedProcess(
                    argv, 0, stdout=f"{prepared_main_sha}\trefs/heads/main\n", stderr="",
                )
            if command[:2] == ("gh", "api"):
                endpoint = command[2]
                if endpoint.endswith("/actions/workflows/canonical-update-promotion.yml"):
                    value: Any = {
                        "id": c_workflow_id,
                        "path": policy["promotion_state"]["promotion_workflow_path"],
                    }
                elif endpoint == f"repos/StatPan/datapan-registry/actions/runs/{c_run_id}/attempts/{c_run_attempt}":
                    value = c_run
                elif endpoint.startswith(f"repos/StatPan/datapan-registry/actions/runs/{c_run_id}/attempts/{c_run_attempt}/jobs?"):
                    value = {"total_count": 1, "jobs": [c_job]}
                else:
                    raise AssertionError(f"unexpected test GitHub API endpoint: {endpoint}")
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(value), stderr="")
            raise AssertionError(f"unexpected subprocess in preparation fixture: {command!r}")

        def fake_runner_command(argv, cwd, **_kwargs):
            command = tuple(str(part) for part in argv)
            if command == ("git", "rev-parse", "HEAD"):
                stdout = prepared_main_sha
            elif command == ("git", "ls-remote", "--heads", "origin", "refs/heads/main"):
                stdout = f"{prepared_main_sha}\trefs/heads/main\n"
            elif command == ("git", "show", f"{prepared_main_sha}:manifest.json"):
                stdout = manifest_bytes.decode("utf-8")
            elif command == ("git", "show", f"{prepared_main_sha}:{DERIVATION.SAFE_PATH}"):
                stdout = pointer.decode("ascii")
            else:
                raise AssertionError(f"unexpected runner Git command in preparation fixture: {command!r}")
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

        def fake_preparation_git(root: pathlib.Path, *argv: str) -> str:
            if tuple(argv) == ("rev-parse", "HEAD") and root == source_root:
                return source_checkout_head or self.observation_head
            if tuple(argv) == ("rev-parse", "HEAD") and root == main_root:
                return prepared_main_sha
            if tuple(argv) == ("show", f"{self.observation_head}:policy/source-refresh.json"):
                return (source_root / "policy/source-refresh.json").read_text(encoding="utf-8")
            if tuple(argv) == ("show", f"{self.observation_head}:data/provider-index.json"):
                return (source_root / "data/provider-index.json").read_text(encoding="utf-8")
            raise AssertionError(f"unexpected preparation Git command: {root} {argv!r}")

        def fake_preparation_git_bytes(root: pathlib.Path, *argv: str) -> bytes:
            if tuple(argv) == ("show", f"{self.observation_head}:policy/source-refresh.json"):
                return (source_root / "policy/source-refresh.json").read_bytes()
            if tuple(argv) == ("show", f"{self.observation_head}:data/provider-index.json"):
                return (source_root / "data/provider-index.json").read_bytes()
            raise AssertionError(f"unexpected preparation Git byte command: {root} {argv!r}")

        module_by_filename = {
            "run-canonical-update-promotion.py": PROMOTION,
            "upstream_catalogue_handoff.py": HANDOFF,
            "check-upstream-catalogue-health.py": load_script(
                "same_observation_health_for_plan", ROOT / "scripts/check-upstream-catalogue-health.py",
            ),
            "upstream_catalogue_derivation.py": DERIVATION,
            "process-upstream-catalogue-candidate.py": PROCESSOR,
        }
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        original_index = index_path.read_bytes()
        original_index_value = PROCESSOR.load_json(index_path)
        generations_dir = self.helper.state_dir / "sources/data_go_kr/generations"
        original_generation_paths = sorted(
            path.relative_to(generations_dir).as_posix()
            for path in generations_dir.rglob("*") if path.is_file()
        )
        original_detail_calls = list(self.detail_calls)
        original_admission_rows = HANDOFF.validate_ledger(
            original_index_value["collector_handoff"],
        )["admitted_observations"]
        original_admission = next(
            row for row in original_admission_rows
            if row["producer_run_id"] == self.observation_run
            and row["run_attempt"] == self.admission_metadata["run_attempt"]
        )
        args = argparse.Namespace(
            main_root=main_root, source_root=source_root, state_dir=self.helper.state_dir,
            target_generation_id=target["generation_id"], repository="StatPan/datapan-registry",
            default_branch="main", collector_admission=self.helper.root / f"admitted-a-{label}.json",
            collector_archive=self.archive_path,
            producer_run_url=f"https://github.com/StatPan/datapan-registry/actions/runs/{self.observation_run}",
            producer_run_id=self.observation_run,
            producer_run_attempt=self.admission_metadata["run_attempt"],
            producer_head_sha=self.admission_metadata["head_sha"],
            producer_run_started_at=self.admission_metadata["run_started_at"],
            producer_run_completed_at=self.admission_metadata["run_completed_at"],
            producer_observe_job_started_at=self.admission_metadata["observe_job_started_at"],
            producer_observe_job_completed_at=self.admission_metadata["observe_job_completed_at"],
            producer_artifact_id=self.admission_metadata["artifact_id"],
            producer_artifact_name=self.admission_metadata["artifact_name"],
            producer_artifact_expires_at=self.admission_metadata["artifact_expires_at"],
            producer_artifact_created_at=self.admission_metadata["artifact_created_at"],
            producer_artifact_digest_sha256=self.admission_metadata["artifact_digest_sha256"],
            producer_artifact_size_bytes=self.admission_metadata["artifact_size_bytes"],
            producer_event=self.admission_metadata["event"],
            candidate=self.helper.candidate_path, refresh_evidence=self.helper.evidence_path,
            diff=self.helper.diff_path,
            resume_bundle=self.output_by_generation.get(target["generation_id"], self.helper.root),
            output_dir=output_root,
        )
        for field, value in (authenticated_overrides or {}).items():
            if not hasattr(args, field):
                raise AssertionError(f"unknown authenticated producer field: {field}")
            setattr(args, field, value)
        args.github_output = output_root / "github-output"
        preparation_argv = [
            str(PREPARATION.__file__),
            "--main-root", str(args.main_root), "--source-root", str(args.source_root),
            "--state-dir", str(args.state_dir), "--target-generation-id", str(args.target_generation_id),
            "--repository", args.repository, "--default-branch", args.default_branch,
            "--collector-admission", str(args.collector_admission),
            "--collector-archive", str(args.collector_archive),
            "--producer-run-url", args.producer_run_url,
            "--producer-run-id", args.producer_run_id,
            "--producer-run-attempt", str(args.producer_run_attempt),
            "--producer-head-sha", args.producer_head_sha,
            "--producer-run-started-at", args.producer_run_started_at,
            "--producer-run-completed-at", args.producer_run_completed_at,
            "--producer-observe-job-started-at", args.producer_observe_job_started_at,
            "--producer-observe-job-completed-at", args.producer_observe_job_completed_at,
            "--producer-artifact-id", args.producer_artifact_id,
            "--producer-artifact-name", args.producer_artifact_name,
            "--producer-artifact-expires-at", args.producer_artifact_expires_at,
            "--producer-artifact-created-at", args.producer_artifact_created_at,
            "--producer-artifact-digest-sha256", args.producer_artifact_digest_sha256,
            "--producer-artifact-size-bytes", str(args.producer_artifact_size_bytes),
            "--producer-event", args.producer_event,
            "--candidate", str(args.candidate), "--refresh-evidence", str(args.refresh_evidence),
            "--diff", str(args.diff), "--resume-bundle", str(args.resume_bundle),
            "--output-dir", str(args.output_dir), "--github-output", str(args.github_output),
        ]
        for field in omitted_authenticated_fields or set():
            position = preparation_argv.index(field)
            del preparation_argv[position:position + 2]
        if admission_value_override is None:
            args.collector_admission.write_bytes(self.admission_path.read_bytes())
        else:
            args.collector_admission.write_text(json.dumps(admission_value_override, sort_keys=True), encoding="utf-8")
        normalized_pr_readback = {
            "number": current_c["pr"]["number"], "url": current_c["pr"].get("url"),
            "state": pr_cli_state, "repository": "StatPan/datapan-registry",
            "headRepository": "StatPan/datapan-registry",
            "headRefName": current_c["ownership"]["branch"],
            "headRefOid": "f" * 40 if mutate_pr_readback else current_c["ownership"]["expected_head_sha"],
            "baseRefName": "main", "baseRefOid": prepared_main_sha,
            "mergeCommit": {"oid": current_c["pr"]["merge_commit_sha"]},
            "merged": pr_rest_merged, "body": current_c["ownership"]["body"],
        }
        cli_pr, rest_pr = primary_pr_transport(
            normalized_pr_readback,
            cli_state=pr_cli_state,
            rest_merged=pr_rest_merged,
            include_rest_merged=include_pr_rest_merged,
        )
        pr_cli_reads: list[int] = []
        pr_rest_reads: list[str] = []

        def pr_cli_transport(_root: pathlib.Path, *argv: str) -> dict[str, Any]:
            if argv[:2] != ("pr", "view"):
                raise AssertionError(f"unexpected PR CLI transport request: {argv!r}")
            pr_cli_reads.append(int(argv[2]))
            return copy.deepcopy(cli_pr)

        def pr_rest_transport(_root: pathlib.Path, endpoint: str, *argv: str) -> dict[str, Any]:
            expected = f"repos/StatPan/datapan-registry/pulls/{current_c['pr']['number']}"
            if endpoint != expected or argv != ("--method", "GET"):
                raise AssertionError(f"unexpected PR REST transport request: {(endpoint, *argv)!r}")
            pr_rest_reads.append(endpoint)
            return copy.deepcopy(rest_pr)

        journal_snapshot = (None, None) if journal_unavailable else (journal, c["readback"]["journal_ref_sha"])
        current_identity_patch = (
            mock.patch.object(PROMOTION, "authenticated_current_canonical_registry", return_value=current_identity_override)
            if current_identity_override is not None
            else mock.patch.object(PROMOTION, "authenticated_current_canonical_registry", wraps=PROMOTION.authenticated_current_canonical_registry)
        )
        canonical_context_calls: list[tuple[Any, ...]] = []
        original_canonical_context = PROMOTION.authenticated_current_canonical_context
        processor_bundle_head_calls: list[tuple[str, str]] = []
        original_validate_processor_bundle = PROMOTION.validate_processor_bundle

        def record_canonical_context(*context_args: Any, **context_kwargs: Any) -> Any:
            canonical_context_calls.append(context_args)
            return original_canonical_context(*context_args, **context_kwargs)

        def record_processor_bundle_head(*bundle_args: Any, **bundle_kwargs: Any) -> Any:
            checkpoint = bundle_args[0]
            run_id, _attempt, _name = PROMOTION.processor_attempt_from_locator(checkpoint)
            expected_head = str(run_by_id[run_id]["head_sha"])
            supplied_head = bundle_kwargs.get("producer_head_sha")
            self.assertEqual(supplied_head, expected_head)
            processor_bundle_head_calls.append((run_id, supplied_head))
            return original_validate_processor_bundle(*bundle_args, **bundle_kwargs)

        with (
            mock.patch.object(PREPARATION, "load_module", side_effect=lambda path, _name: module_by_filename[path.name]),
            mock.patch.object(PREPARATION, "run_git", side_effect=fake_preparation_git),
            mock.patch.object(PREPARATION, "run_git_bytes", side_effect=fake_preparation_git_bytes),
            mock.patch.object(PREPARATION, "dt", mock.Mock(
                datetime=mock.Mock(now=mock.Mock(return_value=self.now)),
                timezone=dt.timezone,
            )),
            mock.patch.object(PROMOTION, "load_promotion_journal_snapshot", return_value=journal_snapshot),
            current_identity_patch,
            mock.patch.object(PROMOTION, "authenticated_current_canonical_context", side_effect=record_canonical_context),
            mock.patch.object(PROMOTION, "validate_processor_bundle", side_effect=record_processor_bundle_head),
            mock.patch.object(PROMOTION, "command", side_effect=fake_runner_command),
            mock.patch.object(PROMOTION, "processor_run_api", side_effect=lambda _root, _repo, run_id, _attempt: run_by_id[run_id]),
            mock.patch.object(PROMOTION, "processor_artifact_api", side_effect=lambda _root, _repo, _run_id, artifact_id: metadata_by_id.get(artifact_id)),
            mock.patch.object(
                PROMOTION, "gh_rest_bytes",
                side_effect=lambda _root, endpoint: archives[endpoint.split("/actions/artifacts/", 1)[1].split("/", 1)[0]],
            ),
            mock.patch.object(PROMOTION, "gh_json", side_effect=pr_cli_transport),
            mock.patch.object(PROMOTION, "gh_rest_json", side_effect=pr_rest_transport),
            mock.patch("subprocess.run", side_effect=fake_health_subprocess),
        ):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(sys, "argv", preparation_argv),
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            ):
                result_code = PREPARATION.main()
            if pr_cli_reads or pr_rest_reads:
                self.assertEqual(pr_cli_reads, [current_c["pr"]["number"]])
                self.assertEqual(
                    pr_rest_reads,
                    [f"repos/StatPan/datapan-registry/pulls/{current_c['pr']['number']}"],
                )
            if result_code != 0:
                detail = json.loads(stderr.getvalue())
                self.assertEqual(
                    index_path.read_bytes(), original_index,
                )
                self.assertEqual(
                    sorted(
                        path.relative_to(generations_dir).as_posix()
                        for path in generations_dir.rglob("*") if path.is_file()
                    ),
                    original_generation_paths,
                )
                self.assertEqual(self.detail_calls, original_detail_calls)
                current_rows = HANDOFF.validate_ledger(
                    PROCESSOR.load_json(index_path)["collector_handoff"],
                )["admitted_observations"]
                current_admission = next(
                    row for row in current_rows
                    if row["producer_run_id"] == self.observation_run
                    and row["run_attempt"] == self.admission_metadata["run_attempt"]
                )
                self.assertEqual(current_admission, original_admission)
                self.assertFalse(output_root.exists())
                self.assertFalse(args.github_output.exists())
                raise ValueError(str(detail.get("reason") or "derivation_cli_failed"))
            plan = read_json(output_root / "preparation-result.json")
            outputs = dict(line.split("=", 1) for line in args.github_output.read_text(encoding="utf-8").splitlines())
            self.assertEqual(outputs["derivation_enabled"], str(plan.get("eligible") is True).lower())
            if plan.get("eligible") is True:
                self.assertEqual(len(canonical_context_calls), 1)
                self.assertTrue(processor_bundle_head_calls)
                self.assertEqual(outputs["derivation_path"], plan["derivation_path"])
                self.assertEqual(outputs["generation_id"], plan["generation_id"])
        self.assertEqual(index_path.read_bytes(), original_index)
        self.assertEqual(
            sorted(
                path.relative_to(generations_dir).as_posix()
                for path in generations_dir.rglob("*") if path.is_file()
            ),
            original_generation_paths,
        )
        self.assertEqual(self.detail_calls, original_detail_calls)
        current_rows = HANDOFF.validate_ledger(
            PROCESSOR.load_json(index_path)["collector_handoff"],
        )["admitted_observations"]
        current_admission = next(
            row for row in current_rows
            if row["producer_run_id"] == self.observation_run
            and row["run_attempt"] == self.admission_metadata["run_attempt"]
        )
        self.assertEqual(current_admission, original_admission)
        self.assertEqual(current_admission["admitted_at"], original_admission["admitted_at"])
        self.assertEqual(current_admission["generation_id"], original_admission["generation_id"])
        return plan

    def _validate_c_derivation(
        self, checkpoint: dict[str, Any], journal: dict[str, Any], c: dict[str, Any], *,
        wrong_attempt: bool = False,
        current_head_sha: str | None = None,
        canonical_identity: Mapping[str, Any] | None = None,
        pr_cli_state: str = "MERGED",
        pr_rest_merged: Any = True,
        include_pr_rest_merged: bool = True,
    ) -> None:
        """Exercise the production C-side lineage validator with local API/Git adapters."""
        bundle_dir = self.output_by_generation[checkpoint["generation_id"]]
        bundle = PROMOTION.validate_processor_bundle(
            checkpoint, bundle_dir,
            read_json(ROOT / "schemas/datapan.catalogue-composition-receipt.v1.schema.json"),
            PROMOTION.load_canonical_update_pr(ROOT), root=ROOT,
        )
        envelope = checkpoint["generation_inputs"]["same_observation_derivation"]
        baseline = envelope["composition_baseline"]
        row = journal["records"][envelope["canonical_parent_readback"]["journal_record_index"]]
        ack = next(value for value in row["acknowledgements"] if value.get("status") == "merged")
        run_id, attempt = str(ack["run_id"]), int(ack["run_attempt"])
        policy = read_json(ROOT / "policy/upstream-catalogue-health.json")
        workflow_path = policy["promotion_state"]["promotion_workflow_path"]
        workflow_id = 912345
        completed = (self.now - dt.timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
        run_attempt_value = attempt + 1 if wrong_attempt else attempt
        run = {
            "id": int(run_id), "run_attempt": run_attempt_value, "workflow_id": workflow_id,
            "path": workflow_path, "event": "workflow_run", "head_branch": "main",
            "head_sha": ack["source_sha"], "status": "completed", "conclusion": "success",
            "run_started_at": (self.now - dt.timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
            "completed_at": completed,
            "repository": {"full_name": "StatPan/datapan-registry"},
            "head_repository": {"full_name": "StatPan/datapan-registry"},
        }
        job = {
            "id": 912346, "run_id": int(run_id), "run_attempt": attempt,
            "head_sha": ack["source_sha"], "status": "completed", "conclusion": "success",
            "completed_at": completed,
        }
        body = row["ownership"]["body"]
        pr_readback = {
            "number": row["pr"]["number"], "url": row["pr"].get("url"), "state": pr_cli_state,
            "repository": "StatPan/datapan-registry", "headRepository": "StatPan/datapan-registry",
            "headRefName": row["ownership"]["branch"],
            "headRefOid": row["ownership"]["expected_head_sha"], "baseRefName": "main",
            "baseRefOid": current_head_sha or baseline["main_sha"],
            "mergeCommit": {"oid": row["pr"]["merge_commit_sha"]}, "merged": True,
            "body": body,
        }
        cli_pr, rest_pr = primary_pr_transport(
            pr_readback,
            cli_state=pr_cli_state,
            rest_merged=pr_rest_merged,
            include_rest_merged=include_pr_rest_merged,
        )
        cli_reads: list[int] = []
        rest_reads: list[str] = []

        def pr_cli_transport(_root: pathlib.Path, *argv: str) -> dict[str, Any]:
            if argv[:2] != ("pr", "view"):
                raise AssertionError(f"unexpected C PR CLI transport request: {argv!r}")
            cli_reads.append(int(argv[2]))
            return copy.deepcopy(cli_pr)

        def pr_rest_transport(_root: pathlib.Path, endpoint: str, *argv: str) -> dict[str, Any]:
            expected = f"repos/StatPan/datapan-registry/pulls/{row['pr']['number']}"
            if endpoint != expected or argv != ("--method", "GET"):
                raise AssertionError(f"unexpected C PR REST transport request: {(endpoint, *argv)!r}")
            rest_reads.append(endpoint)
            return copy.deepcopy(rest_pr)

        def fake_command(argv, cwd, *, allowed_returncodes=frozenset({0}), env=None):
            del cwd, env
            command = tuple(str(part) for part in argv)
            if command[:2] == ("git", "show") and len(command) == 3:
                revision, relative = command[2].split(":", 1)
                if relative == "manifest.json":
                    data = self.current_manifests[revision].decode("utf-8")
                elif relative == DERIVATION.SAFE_PATH:
                    data = (
                        "version https://git-lfs.github.com/spec/v1\n"
                        f"oid sha256:{baseline['registry_sha256']}\n"
                        f"size {baseline['registry_bytes']}\n"
                    )
                else:
                    raise AssertionError(f"unexpected C git show path: {relative}")
                return subprocess.CompletedProcess(argv, 0, stdout=data, stderr="")
            if command[:3] == ("git", "merge-base", "--is-ancestor"):
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            raise AssertionError(f"unexpected C git command: {command!r}; allowed={allowed_returncodes}")

        def fake_subprocess(argv, *args, **kwargs):
            del args, kwargs
            command = tuple(str(part) for part in argv)
            if command[:2] != ("gh", "api") or len(command) < 3:
                raise AssertionError(f"unexpected external C subprocess: {command!r}")
            endpoint = command[2]
            if endpoint == f"repos/StatPan/datapan-registry/actions/workflows/{pathlib.PurePosixPath(workflow_path).name}":
                value: Any = {"id": workflow_id, "path": workflow_path}
            elif endpoint == f"repos/StatPan/datapan-registry/actions/runs/{run_id}/attempts/{attempt}":
                value = run
            elif endpoint.startswith(f"repos/StatPan/datapan-registry/actions/runs/{run_id}/attempts/{attempt}/jobs?"):
                value = {"total_count": 1, "jobs": [job]}
            else:
                raise AssertionError(f"unexpected exact C trust endpoint: {endpoint}")
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(value), stderr="")

        with (
            mock.patch.object(PROMOTION, "command", side_effect=fake_command),
            mock.patch.object(PROMOTION, "gh_json", side_effect=pr_cli_transport),
            mock.patch.object(PROMOTION, "gh_rest_json", side_effect=pr_rest_transport),
            mock.patch("subprocess.run", side_effect=fake_subprocess),
        ):
            validated = False
            try:
                PROMOTION.validate_same_observation_derivation_for_c(
                    self.helper.root, self.helper.state_dir, checkpoint, bundle, journal, c["readback"]["journal_ref_sha"],
                    current_head_sha=current_head_sha or baseline["main_sha"],
                    canonical_identity=dict(canonical_identity or baseline),
                )
                validated = True
            finally:
                if validated or cli_reads or rest_reads:
                    self.assertEqual(cli_reads, [row["pr"]["number"]])
                    self.assertEqual(rest_reads, [f"repos/StatPan/datapan-registry/pulls/{row['pr']['number']}"])

    def _select_actual_derived_candidate(
        self, checkpoint: dict[str, Any], journal: dict[str, Any], c: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, list[dict[str, str]], list[dict[str, Any]], list[int]]:
        """Run the actual C candidate selector with only external GETs stubbed."""
        locator = checkpoint["output_artifact"]
        run_id, attempt, artifact_name = PROMOTION.processor_attempt_from_locator(checkpoint)
        run = {
            "id": int(run_id), "run_attempt": int(attempt),
            "name": PROMOTION.PROCESSOR_WORKFLOW_NAME,
            "path": PROMOTION.PROCESSOR_WORKFLOW_PATH,
            "repository": {"full_name": "StatPan/datapan-registry"},
            "head_repository": {"full_name": "StatPan/datapan-registry"},
            "head_branch": "main", "head_sha": self.observation_head,
            "event": "schedule", "status": "completed", "conclusion": "success",
        }
        artifact = {
            "id": int(locator["artifact_id"]), "name": artifact_name,
            "expired": False, "expires_at": locator["expires_at"],
            "size_in_bytes": 101,
            "workflow_run": {
                "id": int(run_id), "head_sha": self.observation_head, "head_branch": "main",
            },
        }
        row = journal["records"][0]
        pr_readback = {
            "number": row["pr"]["number"], "url": row["pr"].get("url"), "state": "MERGED",
            "repository": "StatPan/datapan-registry", "headRepository": "StatPan/datapan-registry",
            "headRefName": row["ownership"]["branch"],
            "headRefOid": row["ownership"]["expected_head_sha"], "baseRefName": "main",
            "baseRefOid": c["baseline"]["main_sha"],
            "mergeCommit": {"oid": row["pr"]["merge_commit_sha"]}, "merged": True,
            "body": row["ownership"]["body"],
        }
        cli_pr, rest_pr = primary_pr_transport(pr_readback)
        pr_reads: list[int] = []
        rest_reads: list[str] = []

        def pr_cli_transport(_root: pathlib.Path, *argv: str) -> dict[str, Any]:
            if argv[:2] != ("pr", "view"):
                raise AssertionError(f"unexpected selector PR CLI transport request: {argv!r}")
            pr_reads.append(int(argv[2]))
            return copy.deepcopy(cli_pr)

        def pr_rest_transport(_root: pathlib.Path, endpoint: str, *argv: str) -> dict[str, Any]:
            expected = f"repos/StatPan/datapan-registry/pulls/{row['pr']['number']}"
            if endpoint != expected or argv != ("--method", "GET"):
                raise AssertionError(f"unexpected selector PR REST transport request: {(endpoint, *argv)!r}")
            rest_reads.append(endpoint)
            return copy.deepcopy(rest_pr)

        composition_schema = read_json(ROOT / "schemas/datapan.catalogue-composition-receipt.v1.schema.json")
        composition_helper = PROMOTION.load_canonical_update_pr(ROOT)
        already_canonical: list[dict[str, Any]] = []
        with (
            self._derivation_git(
                snapshot=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
                derivation=checkpoint["generation_inputs"].get("same_observation_derivation"),
                current_main_sha=c["baseline"]["main_sha"],
            ),
            mock.patch.object(PROMOTION, "processor_run_api", return_value=run),
            mock.patch.object(PROMOTION, "processor_artifact_api", return_value=artifact),
            mock.patch.object(PROMOTION, "download_processor_artifact", return_value=self.output_by_generation[checkpoint["generation_id"]]),
            mock.patch.object(PROMOTION, "verify_processor_input_compatibility", return_value=None),
            mock.patch.object(PROMOTION, "authenticated_current_canonical_registry", return_value=c["baseline"]),
            mock.patch.object(PROMOTION, "authenticated_current_canonical_context", return_value={
                "identity": c["baseline"], "rows": json.loads(c["payload"]),
            }),
            mock.patch.object(PROMOTION, "gh_json", side_effect=pr_cli_transport),
            mock.patch.object(PROMOTION, "gh_rest_json", side_effect=pr_rest_transport),
        ):
            selected, blocked = PROMOTION.select_first_eligible_processor_bundle(
                ROOT, "StatPan/datapan-registry", [checkpoint], [], journal,
                c["readback"]["journal_ref_sha"], self.helper.state_dir,
                default_branch="main", current_head_sha=c["baseline"]["main_sha"],
                composition_schema=composition_schema, composition_helper=composition_helper,
                already_canonical=already_canonical,
            )
        if pr_reads or rest_reads:
            self.assertEqual(rest_reads, [f"repos/StatPan/datapan-registry/pulls/{row['pr']['number']}"])
        return selected, blocked, already_canonical, pr_reads

    def _health_receipt_for_derived_candidate(
        self, checkpoint: dict[str, Any], journal: dict[str, Any], c: dict[str, Any],
    ) -> dict[str, Any]:
        """Run Health's real checkpoint reader/evaluator on a sealed derived B."""
        health = HEALTH_TESTS.HEALTH
        bundle_dir = self.output_by_generation[checkpoint["generation_id"]]
        payload = (bundle_dir / "composed-candidate.registry.json").read_bytes()
        registry_sha = hashlib.sha256(payload).hexdigest()
        current_payload = c["payload"]
        locator = checkpoint["output_artifact"]
        run_id, attempt, _name = PROMOTION.processor_attempt_from_locator(checkpoint)
        screen = {
            "generation_id": checkpoint["generation_id"],
            "run_id": run_id,
            "attempt": attempt,
            "artifact_id": locator["artifact_id"],
            "run": {"id": run_id, "run_attempt": attempt},
            "bundle": {
                "status": checkpoint["status"],
                "registry_path": DERIVATION.SAFE_PATH,
                "registry_bytes": len(payload),
                "registry_sha256": registry_sha,
                "composition_outputs_dir": str(bundle_dir),
            },
        }
        # The full archived output was already accepted by the actual C
        # selector in the caller test. Health receives the exact verified
        # screen summary and independently checks the sealed checkpoint and
        # composed bytes against current main identity.
        main_identity = {
            "registry_path": DERIVATION.SAFE_PATH,
            "registry_bytes": len(current_payload),
            "registry_sha256": hashlib.sha256(current_payload).hexdigest(),
        }
        original = checkpoint["generation_inputs"]["same_observation_derivation"]["original_observation"]
        collector_run = HEALTH_TESTS.collector_run(
            run_id=original["producer_run_id"],
            created_at=(self.now - dt.timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
            run_started_at=(self.now - dt.timedelta(seconds=29)).isoformat().replace("+00:00", "Z"),
            head_sha=original["producer_head_sha"],
        )
        collector_run["updated_at"] = (self.now + dt.timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
        artifacts = {
            original["producer_run_id"]: [{
                "id": int(original["producer_artifact_id"]),
                "name": original["producer_artifact_name"],
                "expired": False,
            }],
        }
        readback = checkpoint["generation_inputs"]["same_observation_derivation"]["canonical_parent_readback"]
        ack_attempt = HEALTH_TESTS.promotion_attempt_evidence(
            readback["merge_ack_run_id"], readback["merge_ack_observed_at"], HEALTH_TESTS.PROMOTION_PATH,
        )
        ack_attempt["run"]["head_sha"] = readback["merge_ack_source_sha"]
        ack_attempt["jobs"][0]["head_sha"] = readback["merge_ack_source_sha"]
        promotion_runs = {
            f"{readback['merge_ack_run_id']}/{readback['merge_ack_run_attempt']}": ack_attempt,
        }
        prior_last_good = {
            "status": "read-back-confirmed", "source_id": "data_go_kr", "generation_id": "0" * 64,
            "publication_revision": "9" * 40, "publication_pointer_revision": "8" * 40,
            "artifact_identity": {
                "path": DERIVATION.SAFE_PATH, "bytes": 123, "sha256": "d" * 64,
            },
            "verified": True, "publication_run_jobs_completed_at": "2026-09-29T00:00:00Z",
            "publication_run_completion_basis": "max_completed_at_all_jobs_exact_run_attempt",
            "publication_run_id": 90, "publication_run_attempt": 1,
        }
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            health, "manifest_registry_identity", return_value=main_identity,
        ):
            test_case = HEALTH_TESTS.UpstreamCatalogueHealthTest()
            report = test_case.run_health(
                pathlib.Path(directory), cp=[checkpoint], runs=[collector_run],
                artifacts_by_run=artifacts, ack=journal, as_of=self.now + dt.timedelta(minutes=2),
                main_revision=checkpoint["generation_inputs"]["same_observation_derivation"]["composition_baseline"]["main_sha"],
                manifest_sha256=checkpoint["generation_inputs"]["same_observation_derivation"]["composition_baseline"]["manifest_sha256"],
                last_good={"data_go_kr": prior_last_good}, promotion_runs=promotion_runs,
                processor_candidate_screen=lambda _checkpoint: copy.deepcopy(screen),
            )
        self.expected_health_last_good = prior_last_good
        health.validate_schema(report, ROOT / "schemas/datapan.upstream-catalogue-health.v1.schema.json", "derived Health receipt")
        return report

    def test_two_claim_process_cycles_union_same_a_parents_without_refreshing_a_or_retry_state(self) -> None:
        # Two ordinary B executions model separate processor revisions on the
        # same admitted A. Each consumes one physical request and preserves the
        # same observation clock. C0 records B0 as the canonical producer.
        b0 = self._run_claim_and_worker(1)
        first_revision = PROCESSOR.generator_revision()
        with mock.patch.object(PROCESSOR, "generator_revision", return_value="b" * 64):
            b1 = self._run_claim_and_worker(2, resume=self.output_by_generation[b0["generation_id"]] / "upstream-catalogue-enrichment-evidence.json")
        self.assertNotEqual(first_revision, b1["generation_inputs"]["generator_revision"])
        # Ordinary processor epochs retain the first authenticated A row even
        # when a later worker has a different generation identity. This is the
        # non-derived counterpart to the B3 descendant checks below.
        b1_index = PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")
        b1_admissions = HANDOFF.validate_ledger(b1_index["collector_handoff"])["admitted_observations"]
        self.assertEqual(len(b1_admissions), 1)
        b0_admission = b1_admissions[0]
        self.assertEqual(b0_admission["generation_id"], b0["generation_id"])
        self.assertNotEqual(b0_admission["generation_id"], b1["generation_id"])
        self.assertEqual(set(b1["generation_inputs"]), PROCESSOR._GENERATION_IDENTITY_INPUT_KEYS)
        self.assertEqual(PROCESSOR._object_sha256(b1["generation_inputs"]), b1["generation_id"])
        self.assertEqual(PROCESSOR._replay_admission(b1, b1_index), b0_admission)
        incoming_b1 = copy.deepcopy(b0_admission)
        incoming_b1["generation_id"] = b1["generation_id"]
        incoming_b1["admitted_at"] = "2026-10-12T00:00:00Z"
        self.assertTrue(PROCESSOR._replay_incoming_admission_matches(
            b0_admission, incoming_b1, current_generation_id=b1["generation_id"],
        ))
        wrong_incoming_generation = copy.deepcopy(incoming_b1)
        wrong_incoming_generation["generation_id"] = "f" * 64
        self.assertFalse(PROCESSOR._replay_incoming_admission_matches(
            b0_admission, wrong_incoming_generation, current_generation_id=b1["generation_id"],
        ))
        changed_incoming_a = copy.deepcopy(incoming_b1)
        changed_incoming_a["artifact_digest_sha256"] = "f" * 64
        self.assertFalse(PROCESSOR._replay_incoming_admission_matches(
            b0_admission, changed_incoming_a, current_generation_id=b1["generation_id"],
        ))
        journal1, c1 = self._synthetic_c_journal(b0, 1)
        stale_selected, stale_blocked, stale_existing, stale_pr_reads = self._select_actual_derived_candidate(
            b1, journal1, c1,
        )
        self.assertIsNone(stale_selected)
        self.assertEqual(stale_blocked, [{
            "generation_id": b1["generation_id"],
            "reason": "processor_baseline_stale_for_current_canonical",
        }])
        self.assertEqual(stale_existing, [])
        self.assertEqual(stale_pr_reads, [])
        duplicate_journal = copy.deepcopy(journal1)
        duplicate_journal["records"].append(copy.deepcopy(duplicate_journal["records"][0]))
        with self.assertRaisesRegex(ValueError, "same_observation_canonical_lineage_ambiguous"):
            self._prepare_authenticated_plan(
                b1, duplicate_journal, c1, label="ambiguous-c-lineage",
            )
        with self.assertRaisesRegex(ValueError, "canonical_parent_PR_live_readback_mismatch"):
            self._prepare_authenticated_plan(
                b1, journal1, c1, label="mismatched-c-pr-readback", mutate_pr_readback=True,
            )
        native_merge_failures = (
            ("cli-closed", "CLOSED", True, True),
            ("cli-open", "OPEN", True, True),
            ("rest-not-merged", "MERGED", False, True),
            ("rest-merged-missing", "MERGED", True, False),
        )
        for label, cli_state, rest_merged, include_rest_merged in native_merge_failures:
            with self.subTest(preparation_native_merge_failure=label):
                with self.assertRaisesRegex(ValueError, "canonical_parent_PR_live_readback_mismatch"):
                    self._prepare_authenticated_plan(
                        b1, journal1, c1, label=f"native-{label}-c-pr-readback",
                        pr_cli_state=cli_state,
                        pr_rest_merged=rest_merged,
                        include_pr_rest_merged=include_rest_merged,
                    )
        plan1 = self._prepare_authenticated_plan(b1, journal1, c1, label="first-recursive-intake")
        self.assertTrue(plan1["eligible"], plan1)
        env1 = read_json(pathlib.Path(plan1["derivation_path"]))

        # The claim and worker both run the production process path. Only the
        # remote main/journal/PR API boundary is replaced by the independently
        # validated frozen C reference; no detail/provider call is mocked away.
        b2 = self._run_claim_and_worker(
            3, derivation=env1, composition_baseline=pathlib.Path(plan1["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b1["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal1, journal_ref_sha=c1["readback"]["journal_ref_sha"],
        )
        self._validate_c_derivation(b2, journal1, c1)
        # The ordinary C selector must admit this fully screened same-A B
        # against the exact merged canonical producer, even though B's
        # original immutable A baseline still differs from today's registry.
        selected_b2, blocked_b2, existing_b2, pr_reads_b2 = self._select_actual_derived_candidate(
            b2, journal1, c1,
        )
        self.assertEqual(blocked_b2, [])
        self.assertEqual(existing_b2, [])
        self.assertIsNotNone(selected_b2)
        self.assertEqual(selected_b2["generation_id"], b2["generation_id"])
        self.assertEqual(pr_reads_b2, [journal1["records"][0]["pr"]["number"]])
        for label, cli_state, rest_merged, include_rest_merged in native_merge_failures:
            with self.subTest(c_validation_native_merge_failure=label):
                with self.assertRaisesRegex(PROMOTION.PromotionError, "strict C validation"):
                    self._validate_c_derivation(
                        b2, journal1, c1,
                        pr_cli_state=cli_state,
                        pr_rest_merged=rest_merged,
                        include_pr_rest_merged=include_rest_merged,
                    )
        with self.assertRaisesRegex(PROMOTION.PromotionError, "strict C validation"):
            self._validate_c_derivation(b2, journal1, c1, wrong_attempt=True)
        journal2, c2 = self._synthetic_c_journal(b2, 2)
        journal_after_b2 = copy.deepcopy(journal1)
        journal_after_b2["records"].extend(copy.deepcopy(journal2["records"]))
        c2["readback"] = DERIVATION.canonical_parent_readback_reference(
            journal_after_b2,
            journal_ref_sha=c2["readback"]["journal_ref_sha"],
            record_index=1,
        )
        # Once the exact derived B is already the canonical C row, the normal
        # selector must classify it as an existing canonical candidate. A
        # replay may not create another owned PR or append a duplicate ACK.
        replay_selected, replay_blocked, replay_already_canonical, replay_pr_reads = (
            self._select_actual_derived_candidate(b2, journal_after_b2, c2)
        )
        self.assertIsNone(replay_selected)
        self.assertEqual(replay_blocked, [])
        self.assertEqual(len(replay_already_canonical), 1)
        self.assertEqual(replay_already_canonical[0]["generation_id"], b2["generation_id"])
        self.assertEqual(replay_pr_reads, [])
        processor_run_id, processor_attempt, _processor_artifact_name = PROMOTION.processor_attempt_from_locator(b2)
        noop_args = type("CandidatePreparationArgs", (), {
            "workflow_run_id": processor_run_id,
            "workflow_run_attempt": processor_attempt,
            "workflow_run_head_sha": self.observation_head,
            "bundle_dir": self.output_by_generation[b2["generation_id"]],
            "state_root": self.helper.state_dir,
            "processor_artifact_id": b2["output_artifact"]["artifact_id"],
            "source_refresh_predecessor": None,
            "source_refresh_target_main_sha": None,
            "_authenticated_canonical_context": {
                "identity": c2["baseline"], "rows": json.loads(c2["payload"]),
            },
        })()

        def no_extra_candidate_git_command(argv, _root, **_kwargs):
            command = tuple(str(part) for part in argv)
            if command == ("git", "rev-parse", "HEAD"):
                return subprocess.CompletedProcess(argv, 0, f"{c2['baseline']['main_sha']}\n", "")
            raise AssertionError(f"already-canonical derived replay attempted preparation command: {command!r}")

        candidate_output = io.StringIO()
        with (
            mock.patch.dict(PROMOTION.os.environ, {"GITHUB_REPOSITORY": "StatPan/datapan-registry"}),
            mock.patch.object(PROMOTION, "locate_processor_checkpoint", return_value=(
                self.helper.state_dir / "sources/data_go_kr/generations" / f"{b2['generation_id']}.json", b2,
            )),
            mock.patch.object(PROMOTION, "verify_processor_input_compatibility"),
            mock.patch.object(PROMOTION, "authenticated_current_canonical_registry", return_value=c2["baseline"]),
            mock.patch.object(PROMOTION, "command", side_effect=no_extra_candidate_git_command),
            mock.patch.object(PROMOTION, "load_promotion_journal_snapshot") as journal_read,
            contextlib.redirect_stdout(candidate_output),
        ):
            PROMOTION.execute_candidate_preparation(noop_args, self.helper.root)
        candidate_result = json.loads(candidate_output.getvalue())
        self.assertEqual(candidate_result["status"], "already-canonical-payload")
        self.assertFalse(candidate_result["candidate_available"])
        journal_read.assert_not_called()
        self.assertIs(DERIVATION.validate_readback_against_journal(
            env1, journal1, journal_ref_sha=c1["readback"]["journal_ref_sha"],
        ), journal1["records"][0])
        self.assertEqual(c2["readback"]["registry_sha256"], b2["output_artifact"].get("registry_sha256", c2["readback"]["registry_sha256"]))

        # Recurse from exact B1 contribution history and the newly merged B2 C
        # baseline. The fourth synthetic LINK must be processed once; the first
        # three operations survive the real composer without deletion.
        self.assertEqual(b2["status"], "ready")
        self.assertGreater(b2["outcome"]["detail_retry_count"], 0)
        plan2 = self._prepare_authenticated_plan(b2, journal_after_b2, c2, label="second-recursive-intake")
        self.assertTrue(plan2["eligible"], plan2)
        self.assertEqual(plan2["reason"], "same_observation_canonical_derivation_authenticated")
        self.assertFalse(plan2.get("active_generation_resume", False))
        self.assertNotEqual(plan2["generation_id"], b2["generation_id"])
        env2 = read_json(pathlib.Path(plan2["derivation_path"]))
        self.assertEqual(
            env2["resume_parent_processor"]["generation_id"],
            env2["canonical_parent_processor"]["generation_id"],
        )
        self.assertEqual(env2["canonical_parent_processor"]["generation_id"], b2["generation_id"])
        self.assertEqual(
            env2["canonical_parent_readback"]["canonical_producer_generation_id"],
            b2["generation_id"],
        )
        self.assertEqual(
            env2["composition_baseline"]["registry_sha256"],
            c2["baseline"]["registry_sha256"],
        )
        b3 = self._run_claim_and_worker(
            4, derivation=env2, composition_baseline=pathlib.Path(plan2["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[env2["resume_parent_processor"]["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b2["generation_id"]],
            journal=journal_after_b2, journal_ref_sha=c2["readback"]["journal_ref_sha"],
        )
        # The second real B composition is independently accepted by the
        # strict C lineage reader against its own exact merged/read-back row.
        self._validate_c_derivation(b3, journal_after_b2, c2)
        self.assertEqual(b3["status"], "ready")
        # B1 was the distinct resume parent in B2's first derivative, then a
        # later exact same-A descendant B3 shadowed it. The historical resume
        # exception is per-envelope; it must not be subtracted from the union
        # and revived as an independent active slot.
        with mock.patch.object(PROCESSOR, "DEFAULT_MAX_ACTIVE_GENERATIONS", 1):
            retained = PROCESSOR.plan_generation_retention(
                PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json"),
                self.helper.state_dir / "sources/data_go_kr/generations",
                b3,
            )
        self.assertIn(b1["generation_id"], retained)
        self.assertIn(b2["generation_id"], retained)
        self.assertIn(b3["generation_id"], retained)
        output = json.loads((self.output_by_generation[b3["generation_id"]] / "composed-candidate.registry.json").read_text(encoding="utf-8"))
        self.assertEqual(
            {row["id"] for row in output}, {"1", "2", "3", "4"},
            json.dumps({
                "ids": [row["id"] for row in output],
                "b1_enrichment": [row["api_key"]["id"] for row in json.loads((self.output_by_generation[b1["generation_id"]] / "upstream-catalogue-enrichment-evidence.json").read_text())["records"]],
                "b2_enrichment": [row["api_key"]["id"] for row in json.loads((self.output_by_generation[b2["generation_id"]] / "upstream-catalogue-enrichment-evidence.json").read_text())["records"]],
                "b3_enrichment": [row["api_key"]["id"] for row in json.loads((self.output_by_generation[b3["generation_id"]] / "upstream-catalogue-enrichment-evidence.json").read_text())["records"]],
                "b3_outcomes": json.loads((self.output_by_generation[b3["generation_id"]] / "upstream-catalogue-enrichment-evidence.json").read_text())["worker_outcomes"],
            }, sort_keys=True),
        )
        final_by_id = {row["id"]: row for row in output}
        for parent in (b0, b1, b2):
            parent_rows = json.loads(
                (self.output_by_generation[parent["generation_id"]] / "composed-candidate.registry.json").read_text(encoding="utf-8"),
            )
            for prior in parent_rows:
                final = final_by_id[prior["id"]]
                self.assertTrue(
                    all(operation in final["operations"] for operation in prior.get("operations", [])),
                    f"derived composition omitted an authenticated parent operation for {prior['id']}",
                )
        self.assertEqual(len(self.detail_calls), 4)
        self.assertEqual(len(self.claim_runs), 4)
        for checkpoint in (b0, b1, b2, b3):
            self.assertEqual(checkpoint["observation_count"], 1)
            self.assertEqual(checkpoint["observed_at"], self.now_text)
            self.assertEqual(checkpoint["last_observation"]["observed_at"], self.now_text)
        index = PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")
        ledger = HANDOFF.validate_ledger(index["collector_handoff"])
        self.assertEqual(len(ledger["admitted_observations"]), 1)
        self.assertEqual(index["detail_queue_cursor"], b3["detail_queue_cursor"])
        self.assertGreaterEqual(index["detail_queue_cursor"], 0)
        self.assertLess(index["detail_queue_cursor"], len(output))
        self.assertEqual(sum(cp["attempts_consumed"] for cp in (b0, b1, b2, b3)), 4)
        attempted_ids = [
            str(row["id"])
            for cp in (b0, b1, b2, b3)
            for row in cp["detail_records"]
            if row.get("status") == "enriched"
        ]
        self.assertCountEqual(attempted_ids, ["1", "2", "3", "4"])
        self.assertEqual(index["detail_retry_state"], {})
        # Every generated artifact is verified by the same bundle validator C
        # consumes, including exact eight-file inventory and checkpoint copy.
        runner = load_script("same_observation_bundle_validator", ROOT / "scripts/run-canonical-update-promotion.py")
        composition_schema = read_json(ROOT / "schemas/datapan.catalogue-composition-receipt.v1.schema.json")
        composition_helper = load_script("same_observation_composition_helper", ROOT / "scripts/canonical_update_pr.py")
        for checkpoint in (b0, b1, b2, b3):
            verified = runner.validate_processor_bundle(
                checkpoint, self.output_by_generation[checkpoint["generation_id"]], composition_schema, composition_helper,
                root=ROOT,
            )
            self.assertEqual(verified["status"], "ready")
            self.assertEqual(
                verified["registry_sha256"],
                hashlib.sha256((self.output_by_generation[checkpoint["generation_id"]] / "composed-candidate.registry.json").read_bytes()).hexdigest(),
            )

        # Parent raw bytes are independently required, not inferred from the
        # envelope's digest metadata. A missing archived member fails closed.
        missing_bundle = self.helper.root / "missing-parent-member"
        shutil.copytree(self.output_by_generation[b0["generation_id"]], missing_bundle)
        (missing_bundle / "semantic-diff.json").unlink()
        with self.assertRaisesRegex(DERIVATION.DerivationError, "parent_bundle_member_set_invalid"):
            DERIVATION.validate_processor_parent_bundle(self._parent_ref(b0), b0, missing_bundle)

        # Every direct and recursive B ancestor remains protected from the
        # generation-file GC. A similarly sealed but unrelated old checkpoint
        # is still eligible for pruning when the cap is full.
        generation_dir = self.helper.state_dir / "sources/data_go_kr/generations"
        protected = PROCESSOR.protected_lineage_generations(generation_dir)
        self.assertTrue({b0["generation_id"], b1["generation_id"], b2["generation_id"]}.issubset(protected))
        orphan = copy.deepcopy(b0)
        orphan_id = "e" * 64
        orphan["generation_id"] = orphan_id
        orphan["status"] = "no-change"
        orphan["outcome"]["detail_retry_count"] = 0
        orphan["lease"] = None
        orphan["request_reservation"] = None
        PROCESSOR.seal_checkpoint(orphan)
        orphan_path = generation_dir / f"{orphan_id}.json"
        orphan_path.write_text(json.dumps(orphan, sort_keys=True), encoding="utf-8")
        current_checkpoint_path = generation_dir / f"{b3['generation_id']}.json"
        PROCESSOR.prune_generation_files(generation_dir, current_checkpoint_path, max_generations=4)
        self.assertTrue(all((generation_dir / f"{generation}.json").is_file() for generation in (
            b0["generation_id"], b1["generation_id"], b2["generation_id"], b3["generation_id"],
        )))
        self.assertFalse(orphan_path.exists())

        # Exact redelivery is idempotent: it must not repeat detail requests,
        # spend retry budget, move the cursor, or rebind the output artifact.
        replay_args = self._args(5)
        replay_envelope_path = self.helper.root / "derivation-replay.json"
        replay_envelope_path.write_bytes(DERIVATION.canonical_json(env2) + b"\n")
        replay_baseline_path = self.helper.root / "composition-baseline-replay.json"
        replay_baseline_path.write_bytes(pathlib.Path(plan2["composition_baseline_path"]).read_bytes())
        replay_journal_path = self.helper.root / "journal-replay.json"
        replay_journal_path.write_text(json.dumps(journal_after_b2, sort_keys=True), encoding="utf-8")
        replay_args.same_observation_derivation = replay_envelope_path
        replay_args.composition_baseline = replay_baseline_path
        replay_args.current_main_root = self.helper.root
        replay_args.derivation_journal = replay_journal_path
        replay_args.derivation_journal_ref_sha = c2["readback"]["journal_ref_sha"]
        replay_args.resume_parent_bundle_dir = self.output_by_generation[env2["resume_parent_processor"]["generation_id"]]
        replay_args.canonical_parent_bundle_dir = self.output_by_generation[b2["generation_id"]]
        replay_args.resume_enrichment_evidence = replay_args.resume_parent_bundle_dir / "upstream-catalogue-enrichment-evidence.json"
        replay_args.canonical_update_pr_helper = ROOT / "scripts/canonical_update_pr.py"
        replay_args.canonical_update_journal_schema = ROOT / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json"
        replay_checkpoint_path = generation_dir / f"{b3['generation_id']}.json"
        before_checkpoint = PROCESSOR.load_json(replay_checkpoint_path)
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        before_index = PROCESSOR.load_json(index_path)
        durable_admission = PROCESSOR._replay_admission(before_checkpoint, before_index)
        durable_rows = HANDOFF.validate_ledger(before_index["collector_handoff"])["admitted_observations"]
        self.assertEqual(len(durable_rows), 1)
        self.assertEqual(durable_admission, durable_rows[0])
        self.assertEqual(durable_admission["generation_id"], b0["generation_id"])
        self.assertNotEqual(durable_admission["generation_id"], b3["generation_id"])
        self.assertIn(
            durable_admission["generation_id"],
            before_checkpoint["generation_inputs"]["same_observation_derivation"]["ancestor_generation_ids"],
        )
        self.assertEqual(PROCESSOR._object_sha256(before_checkpoint["generation_inputs"]), b3["generation_id"])

        # A second valid attempt sharing run/evidence/artifact is ambiguous;
        # replay must not pick a latest row or filter by current generation.
        duplicate_index = copy.deepcopy(before_index)
        duplicate = copy.deepcopy(durable_admission)
        duplicate["run_attempt"] += 1
        duplicate["admission_id"] = HANDOFF.admission_id(
            duplicate["producer_run_id"], duplicate["run_attempt"],
            duplicate["refresh_evidence_sha256"],
        )
        duplicate_index["collector_handoff"]["admitted_observations"].append(duplicate)
        with self.assertRaisesRegex(ValueError, "replay_original_admission_not_unique"):
            PROCESSOR._replay_admission(before_checkpoint, duplicate_index)

        missing_index = copy.deepcopy(before_index)
        missing_index["collector_handoff"]["admitted_observations"] = []
        with self.assertRaisesRegex(ValueError, "replay_original_admission_not_unique"):
            PROCESSOR._replay_admission(before_checkpoint, missing_index)

        foreign_index = copy.deepcopy(before_index)
        foreign = foreign_index["collector_handoff"]["admitted_observations"][0]
        foreign["refresh_evidence_sha256"] = "f" * 64
        foreign["admission_id"] = HANDOFF.admission_id(
            foreign["producer_run_id"], foreign["run_attempt"],
            foreign["refresh_evidence_sha256"],
        )
        with self.assertRaisesRegex(ValueError, "replay_original_admission_not_unique"):
            PROCESSOR._replay_admission(before_checkpoint, foreign_index)

        for field in ("head_sha", "run_attempt", "artifact_digest_sha256"):
            with self.subTest(replay_durable_original_a_field=field):
                changed_index = copy.deepcopy(before_index)
                changed = changed_index["collector_handoff"]["admitted_observations"][0]
                if field == "head_sha":
                    changed[field] = "f" * 40 if changed[field] != "f" * 40 else "e" * 40
                elif field == "run_attempt":
                    changed[field] += 1
                    changed["admission_id"] = HANDOFF.admission_id(
                        changed["producer_run_id"], changed[field], changed["refresh_evidence_sha256"],
                    )
                else:
                    changed[field] = "f" * 64 if changed[field] != "f" * 64 else "e" * 64
                with self.assertRaisesRegex(ValueError, "replay_derived_admission_binding_mismatch"):
                    PROCESSOR._replay_admission(before_checkpoint, changed_index)

        missing_derivation = copy.deepcopy(before_checkpoint)
        missing_derivation["generation_inputs"].pop("same_observation_derivation")
        PROCESSOR.seal_checkpoint(missing_derivation)
        # Removing the envelope leaves the authentic B3 generation ID bound
        # to its original ordinary identity fields; it cannot be reclassified
        # as an ordinary epoch without changing that ID.
        with self.assertRaisesRegex(ValueError, "replay_ordinary_generation_identity_mismatch"):
            PROCESSOR._replay_admission(missing_derivation, before_index)
        malformed_derivation = copy.deepcopy(before_checkpoint)
        malformed_derivation["generation_inputs"]["same_observation_derivation"] = {"schema_version": "bad"}
        PROCESSOR.seal_checkpoint(malformed_derivation)
        with self.assertRaisesRegex(ValueError, "replay_derived_generation_invalid"):
            PROCESSOR._replay_admission(malformed_derivation, before_index)
        wrong_generation_inputs = copy.deepcopy(before_checkpoint)
        wrong_generation_inputs["generation_inputs"]["generator_revision"] = "f" * 64
        PROCESSOR.seal_checkpoint(wrong_generation_inputs)
        with self.assertRaisesRegex(ValueError, "replay_derived_generation_identity_mismatch"):
            PROCESSOR._replay_admission(wrong_generation_inputs, before_index)
        outside_ancestry_index = copy.deepcopy(before_index)
        outside_ancestry = outside_ancestry_index["collector_handoff"]["admitted_observations"][0]
        outside_generation_id = "0" * 64
        ancestors = before_checkpoint["generation_inputs"]["same_observation_derivation"]["ancestor_generation_ids"]
        while outside_generation_id in ancestors or outside_generation_id == b3["generation_id"]:
            outside_generation_id = hashlib.sha256(outside_generation_id.encode("ascii")).hexdigest()
        outside_ancestry["generation_id"] = outside_generation_id
        with self.assertRaisesRegex(ValueError, "replay_original_generation_not_ancestor"):
            PROCESSOR._replay_admission(before_checkpoint, outside_ancestry_index)

        # This pure comparison is downstream of _replay_admission above. The
        # actual replay below still authenticates the incoming row and archive.
        incoming_admission = copy.deepcopy(durable_admission)
        incoming_admission["generation_id"] = b3["generation_id"]
        incoming_admission["admitted_at"] = (
            HANDOFF.parse_time(durable_admission["admitted_at"]) + dt.timedelta(seconds=1)
        ).isoformat().replace("+00:00", "Z")
        incoming_admission = HANDOFF.validate_admission_row(incoming_admission)
        self.assertTrue(PROCESSOR._replay_incoming_admission_matches(
            durable_admission, incoming_admission, current_generation_id=b3["generation_id"],
        ))
        same_generation_incoming = copy.deepcopy(durable_admission)
        same_generation_incoming["admitted_at"] = (
            HANDOFF.parse_time(durable_admission["admitted_at"]) + dt.timedelta(seconds=1)
        ).isoformat().replace("+00:00", "Z")
        self.assertTrue(PROCESSOR._replay_incoming_admission_matches(
            durable_admission,
            HANDOFF.validate_admission_row(same_generation_incoming),
            current_generation_id=durable_admission["generation_id"],
        ))
        for field in set(durable_admission) - {"admitted_at", "generation_id"}:
            with self.subTest(replay_incoming_immutable_field=field):
                changed_incoming = dict(incoming_admission)
                changed_incoming[field] = object()
                self.assertFalse(PROCESSOR._replay_incoming_admission_matches(
                    durable_admission, changed_incoming, current_generation_id=b3["generation_id"],
                ))
        wrong_incoming_generation = dict(incoming_admission)
        wrong_incoming_generation["generation_id"] = durable_admission["generation_id"]
        self.assertFalse(PROCESSOR._replay_incoming_admission_matches(
            durable_admission, wrong_incoming_generation,
            current_generation_id=b3["generation_id"],
        ))
        before_calls = len(self.detail_calls)

        # Give the exact replay a real, local State revision to bind. This
        # repository contains only the selected State subtree; no source,
        # registry, or artifact tree is copied or staged.
        state_root = self.helper.state_dir
        state_subtree = state_root / "sources/data_go_kr"
        self.assertTrue(state_subtree.is_dir())

        def snapshot_state_bytes() -> dict[str, bytes]:
            files = sorted(state_subtree.rglob("*"))
            self.assertTrue(all(not path.is_symlink() for path in files))
            return {
                path.relative_to(state_root).as_posix(): path.read_bytes()
                for path in files if path.is_file()
            }

        before_state_bytes = snapshot_state_bytes()
        self.assertIn("sources/data_go_kr/index.json", before_state_bytes)
        self.assertLessEqual(sum(map(len, before_state_bytes.values())), 4 * 1024 * 1024)
        self.assertFalse((state_root / ".git").exists())

        subprocess.run(["git", "init", "--quiet", str(state_root)], check=True, capture_output=True)

        def state_git(*argv: str) -> bytes:
            completed = subprocess.run(
                ["git", *argv], cwd=state_root, check=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            return completed.stdout

        state_git("config", "user.name", "Datapan same-observation test")
        state_git("config", "user.email", "datapan-same-observation-test@example.invalid")
        state_git("add", "--", "sources/data_go_kr")
        tracked_state_paths = [
            value.decode("utf-8") for value in state_git("ls-files", "-z").split(b"\0") if value
        ]
        self.assertEqual(tracked_state_paths, sorted(before_state_bytes))
        state_git("commit", "--quiet", "-m", "capture same-observation replay State")
        replay_state_head_sha = state_git("rev-parse", "HEAD").decode("ascii").strip()
        self.assertRegex(replay_state_head_sha, r"^[a-f0-9]{40}$")
        self.assertEqual(state_git("status", "--porcelain"), b"")
        for relative_path, expected_bytes in before_state_bytes.items():
            self.assertEqual(state_git("show", f"HEAD:{relative_path}"), expected_bytes)
        self.assertEqual(snapshot_state_bytes(), before_state_bytes)

        # The live replay guard rejects a missing State revision before any
        # State write, receipt context, or provider call. Keep this negative on
        # a deep-copied namespace so the positive replay below remains exact.
        missing_head_args = copy.deepcopy(replay_args)
        delattr(missing_head_args, "replay_state_head_sha")
        with self._derivation_git(
            snapshot=journal_after_b2, journal_ref_sha=c2["readback"]["journal_ref_sha"], derivation=env2,
        ):
            with self.assertRaisesRegex(ValueError, "replay_authenticated_context_unavailable"):
                PROCESSOR.process(
                    missing_head_args, fetcher=self._fetch, sleeper=lambda _delay: None, clock=lambda: self.now,
                )
        self.assertEqual(snapshot_state_bytes(), before_state_bytes)
        self.assertEqual(len(self.detail_calls), before_calls)
        self.assertFalse(getattr(missing_head_args, "exact_delivery_replay", False))
        self.assertIsNone(getattr(missing_head_args, "exact_delivery_replay_context", None))
        self.assertIsNone(getattr(missing_head_args, "replay_persistence_receipt", None))

        # A malformed revision reaches the separate strict SHA guard and has
        # the same no-mutation/no-receipt behavior.
        malformed_head_args = copy.deepcopy(replay_args)
        malformed_head_args.replay_state_head_sha = "not-a-state-head"
        with self._derivation_git(
            snapshot=journal_after_b2, journal_ref_sha=c2["readback"]["journal_ref_sha"], derivation=env2,
        ):
            with self.assertRaisesRegex(ValueError, "replay_state_head_sha_invalid"):
                PROCESSOR.process(
                    malformed_head_args, fetcher=self._fetch, sleeper=lambda _delay: None, clock=lambda: self.now,
                )
        self.assertEqual(snapshot_state_bytes(), before_state_bytes)
        self.assertEqual(len(self.detail_calls), before_calls)
        self.assertFalse(getattr(malformed_head_args, "exact_delivery_replay", False))
        self.assertIsNone(getattr(malformed_head_args, "exact_delivery_replay_context", None))

        replay_args.replay_state_head_sha = replay_state_head_sha
        with self._derivation_git(snapshot=journal_after_b2, journal_ref_sha=c2["readback"]["journal_ref_sha"], derivation=env2):
            replay_code, replayed = PROCESSOR.process(
                replay_args, fetcher=self._fetch, sleeper=lambda _delay: None, clock=lambda: self.now,
            )
        after_index = PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")
        after_checkpoint = PROCESSOR.load_json(replay_checkpoint_path)
        self.assertEqual(replay_code, 0)
        self.assertEqual(replayed["generation_id"], b3["generation_id"])
        self.assertEqual(replayed["output_artifact"]["artifact_id"], before_checkpoint["output_artifact"]["artifact_id"])
        self.assertEqual(replayed["observation_count"], before_checkpoint["observation_count"])
        self.assertEqual(replayed["attempts_consumed"], before_checkpoint["attempts_consumed"])
        self.assertEqual(replayed["observed_at"], before_checkpoint["observed_at"])
        self.assertEqual(replayed["last_observation"], before_checkpoint["last_observation"])
        self.assertEqual(replayed["input_artifacts"], before_checkpoint["input_artifacts"])
        self.assertEqual(replayed["output_artifact"], before_checkpoint["output_artifact"])
        self.assertEqual(replayed["output_digests"], before_checkpoint["output_digests"])
        before_immutable_checkpoint = copy.deepcopy(before_checkpoint)
        after_immutable_checkpoint = copy.deepcopy(after_checkpoint)
        for value in (before_immutable_checkpoint, after_immutable_checkpoint):
            value.pop("last_heartbeat_at")
            value.pop("checkpoint_sha256")
        self.assertEqual(after_immutable_checkpoint, before_immutable_checkpoint)
        self.assertEqual(after_index["detail_queue_cursor"], before_index["detail_queue_cursor"])
        self.assertEqual(after_index["detail_retry_state"], before_index["detail_retry_state"])
        self.assertEqual(after_index["collector_handoff"], before_index["collector_handoff"])
        self.assertEqual(len(self.detail_calls), before_calls)
        self.assertTrue(getattr(replay_args, "exact_delivery_replay", False))
        replay_context = getattr(replay_args, "exact_delivery_replay_context", None)
        self.assertIsInstance(replay_context, dict)
        self.assertEqual(replay_context["state_head_sha"], replay_state_head_sha)
        replay_result = PROCESSOR.processing_result(
            replayed,
            exact_delivery_replay=True,
            producer_run_id=replay_args.producer_run_id,
            processor_run_id=replay_args.processor_run_id or replay_args.producer_run_id,
            processor_artifact_run_id=(
                replay_args.processor_artifact_run_id
                or replay_args.processor_run_id
                or replay_args.producer_run_id
            ),
        )
        replay_receipt = PROCESSOR.build_replay_persistence_receipt(
            result=replay_result, **replay_context,
        )
        self.assertEqual(
            PROCESSOR.verify_replay_persistence_receipt(
                replay_receipt, result=replay_result, **replay_context,
            ),
            replay_receipt,
        )
        self.assertEqual(replay_receipt["state_head_sha"], replay_state_head_sha)
        self.assertEqual(replay_receipt["generation_id"], b3["generation_id"])
        self.assertEqual(
            replay_receipt["collector_admission_sha256"],
            PROCESSOR._object_sha256(durable_admission),
        )

        # The production receipt builder must reject a forged current ordinary
        # identity when the authentic prior checkpoint is B3. Keep the real
        # prior checkpoint, current State index, result, and State HEAD; only
        # the proposed current checkpoint is changed and resealed.
        forged_current = copy.deepcopy(after_checkpoint)
        forged_current["generation_inputs"].pop("same_observation_derivation")
        forged_ordinary_id = PROCESSOR._object_sha256(forged_current["generation_inputs"])
        self.assertNotEqual(forged_ordinary_id, b3["generation_id"])
        forged_current["generation_id"] = forged_ordinary_id
        PROCESSOR.seal_checkpoint(forged_current)
        state_before_builder_rejection = snapshot_state_bytes()
        details_before_builder_rejection = len(self.detail_calls)
        with self.assertRaisesRegex(ValueError, "replay_terminal_checkpoint_identity_mismatch"):
            PROCESSOR.build_replay_persistence_receipt(
                prior_checkpoint=after_checkpoint,
                current_checkpoint=forged_current,
                prior_index=after_index,
                current_index=after_index,
                result=replay_result,
                state_head_sha=replay_state_head_sha,
            )
        self.assertEqual(snapshot_state_bytes(), state_before_builder_rejection)
        self.assertEqual(len(self.detail_calls), details_before_builder_rejection)

        # B1 is ready but still has queued detail work. Preserve its exact
        # State and bundle, then finish an isolated copy through real bounded
        # claim/worker cycles before testing idle replay. The seed fetcher is
        # the deterministic local fixture fetcher; the subsequent CLI replay
        # still uses the fail-fast no-provider boundary.
        self.assertEqual(b1["status"], "ready")
        self.assertEqual(b1["outcome"]["detail_retry_count"], 2)
        b1_generation_id = b1["generation_id"]
        b1_state_bytes = dict(self.state_snapshots[b1_generation_id])
        b1_bundle = self.output_by_generation[b1_generation_id]

        def bundle_fingerprint(bundle_root: pathlib.Path) -> tuple[tuple[str, int, str], ...]:
            return tuple(
                (
                    path.relative_to(bundle_root).as_posix(), path.stat().st_size,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
                for path in sorted(bundle_root.rglob("*")) if path.is_file()
            )

        preserved_generation_ids = {
            b0["generation_id"], b1_generation_id, b3["generation_id"],
        }
        preserved_state_snapshots = {
            generation_id: dict(self.state_snapshots[generation_id])
            for generation_id in preserved_generation_ids
        }
        preserved_bundle_fingerprints = {
            generation_id: bundle_fingerprint(self.output_by_generation[generation_id])
            for generation_id in preserved_generation_ids
        }
        b1_bundle_fingerprint = preserved_bundle_fingerprints[b1_generation_id]

        seed_root = self.helper.root / "ordinary-b1-terminal-seed"
        seed_state_dir = seed_root / "state"
        seed_output_dir = seed_root / "output"
        seed_root.mkdir()
        for relative_path, content in b1_state_bytes.items():
            destination = seed_state_dir / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
        seed_bundle = seed_root / "bundle-b1"
        shutil.copytree(b1_bundle, seed_bundle)
        self.assertEqual(self._state_tree_bytes(seed_state_dir), b1_state_bytes)
        self.assertEqual(
            tuple(
                (
                    path.relative_to(seed_bundle).as_posix(), path.stat().st_size,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
                for path in sorted(seed_bundle.rglob("*")) if path.is_file()
            ),
            b1_bundle_fingerprint,
        )

        # Reuse the existing processor claim/worker helper, but give this
        # seed separate State, output, bundle, and accounting directories.
        # Its immutable A inputs and recorded clock remain those of this test.
        seed_runner = copy.copy(self)
        seed_runner.helper = copy.copy(self.helper)
        seed_runner.helper.root = seed_root
        seed_runner.helper.state_dir = seed_state_dir
        seed_runner.helper.output_dir = seed_output_dir
        seed_runner.output_by_generation = {}
        seed_runner.checkpoints = {}
        seed_runner.state_snapshots = {}
        seed_runner.current_manifests = {}
        seed_runner.claim_runs = []
        seed_runner.detail_calls = []
        seed_runner.operation_endpoint_overrides = copy.deepcopy(self.operation_endpoint_overrides)

        original_state_tree = self._state_tree_bytes(self.helper.state_dir)
        seed_requests_before = len(seed_runner.detail_calls)
        seed_attempts_before = b1["attempts_consumed"]
        resume_bundle = seed_bundle
        terminal_seed = None
        terminal_seed_attempt = None
        for attempt in range(7, 11):
            terminal_seed = seed_runner._run_claim_and_worker(
                attempt,
                resume=resume_bundle / "upstream-catalogue-enrichment-evidence.json",
                generator_revision=b1["generation_inputs"]["generator_revision"],
                expected_worker_status=("ready", "no-change"),
            )
            self.assertEqual(terminal_seed["generation_id"], b1_generation_id)
            self.assertEqual(terminal_seed["observed_at"], b1["observed_at"])
            self.assertEqual(terminal_seed["observation_count"], b1["observation_count"])
            self.assertEqual(terminal_seed["last_observation"], b1["last_observation"])
            self.assertEqual(
                terminal_seed["output_artifact"]["artifact_id"],
                str(99000000020 + attempt),
            )
            resume_bundle = seed_runner.output_by_generation[b1_generation_id]
            if (
                terminal_seed["status"] in {"ready", "no-change"}
                and terminal_seed["outcome"]["detail_retry_count"] == 0
            ):
                terminal_seed_attempt = attempt
                break
        self.assertIsNotNone(terminal_seed)
        self.assertIsNotNone(terminal_seed_attempt)
        assert terminal_seed is not None and terminal_seed_attempt is not None
        seed_callbacks = seed_runner.detail_calls[seed_requests_before:]
        seed_attempts = terminal_seed["attempts_consumed"] - seed_attempts_before
        self.assertGreater(len(seed_callbacks), 0)
        self.assertLessEqual(len(seed_callbacks), 4)
        self.assertLessEqual(len(seed_runner.claim_runs), 4)
        self.assertEqual(seed_attempts, len(seed_callbacks))
        self.assertEqual(terminal_seed["outcome"]["detail_retry_count"], 0)

        terminal_seed_index = PROCESSOR.load_json(
            seed_state_dir / "sources/data_go_kr/index.json",
        )
        terminal_seed_admissions = HANDOFF.validate_ledger(
            terminal_seed_index["collector_handoff"],
        )["admitted_observations"]
        self.assertEqual(terminal_seed_admissions, [b0_admission])
        retained_seed_generations = {
            row.get("generation_id") for row in terminal_seed_index["generations"]
            if isinstance(row, dict)
        }
        self.assertIn(b0["generation_id"], retained_seed_generations)
        self.assertIn(b1_generation_id, retained_seed_generations)
        terminal_seed_state = seed_runner.state_snapshots[b1_generation_id]
        self.assertEqual(self._state_tree_bytes(seed_state_dir), terminal_seed_state)

        # The bounded seed must not rewrite the original B0/B1/B3 observations,
        # snapshots, bundles, or State tree. The new terminal State tip is the
        # only input to the subsequent local Git Claim/CAS/bundle replay.
        self.assertEqual(
            {generation_id: self.state_snapshots[generation_id]
             for generation_id in preserved_generation_ids},
            preserved_state_snapshots,
        )
        self.assertEqual(self._state_tree_bytes(self.helper.state_dir), original_state_tree)
        self.assertEqual(
            {generation_id: bundle_fingerprint(self.output_by_generation[generation_id])
             for generation_id in preserved_generation_ids},
            preserved_bundle_fingerprints,
        )

        # The replay receives the newly sealed terminal checkpoint and its
        # bound artifact locator. Seed requests above are accounted separately;
        # this exact CLI/Claim/CAS/bundle path must make zero provider calls.
        terminal_seed_cli_args = seed_runner._args(
            terminal_seed_attempt + 1,
            generator_revision=b1["generation_inputs"]["generator_revision"],
        )
        terminal_seed_cli_args.expected_generation_id = b1_generation_id
        replay_seed_calls_before = len(seed_runner.detail_calls)
        seed_runner._assert_connected_workflow_replay(
            "ordinary-b1-terminal-seed", template=terminal_seed_cli_args,
            state_bytes=terminal_seed_state,
            generation_id=b1_generation_id,
            generator_revision=b1["generation_inputs"]["generator_revision"],
        )
        self.assertEqual(len(seed_runner.detail_calls), replay_seed_calls_before)

        b3_cli_args = copy.deepcopy(replay_args)
        b3_cli_args.expected_generation_id = b3["generation_id"]
        b3_derivation = (journal_after_b2, c2["readback"]["journal_ref_sha"], env2)

        def mutate_index(label: str, mutation: Any) -> Any:
            def apply(state: dict[str, bytes]) -> None:
                path = "sources/data_go_kr/index.json"
                index = json.loads(state[path])
                mutation(index)
                state[path] = json.dumps(
                    index, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8") + b"\n"
            apply.__name__ = f"mutate_{label}"
            return apply

        def remove_admission(index: dict[str, Any]) -> None:
            index["collector_handoff"]["admitted_observations"] = []

        def alter_admission_head(index: dict[str, Any]) -> None:
            index["collector_handoff"]["admitted_observations"][0]["head_sha"] = "d" * 40

        def duplicate_admission(index: dict[str, Any]) -> None:
            rows = index["collector_handoff"]["admitted_observations"]
            duplicate = copy.deepcopy(rows[0])
            duplicate["run_attempt"] += 1
            duplicate["admission_id"] = HANDOFF.admission_id(
                duplicate["producer_run_id"], duplicate["run_attempt"],
                duplicate["refresh_evidence_sha256"],
            )
            rows.append(duplicate)

        def invalidate_b3_checkpoint(state: dict[str, bytes]) -> None:
            path = f"sources/data_go_kr/generations/{b3['generation_id']}.json"
            value = json.loads(state[path])
            value["last_heartbeat_at"] = "2026-10-12T00:00:00Z"
            state[path] = json.dumps(value, sort_keys=True).encode("utf-8") + b"\n"

        def corrupt_archive(args: argparse.Namespace, flow_root: pathlib.Path) -> None:
            original = pathlib.Path(args.collector_archive).read_bytes()
            self.assertGreater(len(original), 0)
            corrupted = bytearray(original)
            corrupted[0] ^= 1
            bad_path = flow_root / "corrupted-collector-archive.zip"
            bad_path.write_bytes(corrupted)
            args.collector_archive = bad_path

        b3_refusal_cases = (
            ("derived-b3-wrong-producer", None,
             lambda args, _root: setattr(args, "producer_head_sha", "d" * 40)),
            ("derived-b3-corrupt-archive", None, corrupt_archive),
            ("derived-b3-missing-ledger-row", mutate_index("missing_admission", remove_admission), None),
            ("derived-b3-foreign-ledger-head", mutate_index("foreign_admission_head", alter_admission_head), None),
            ("derived-b3-duplicate-ledger-row", mutate_index("duplicate_admission", duplicate_admission), None),
            ("derived-b3-checkpoint-seal", invalidate_b3_checkpoint, None),
        )
        for label, mutate_state, mutate_args in b3_refusal_cases:
            with self.subTest(connected_b3_cli_refusal=label):
                self._expect_connected_cli_refusal(
                    label, template=b3_cli_args,
                    state_bytes=self.state_snapshots[b3["generation_id"]],
                    generation_id=b3["generation_id"],
                    generator_revision=b3["generation_inputs"]["generator_revision"],
                    derivation=b3_derivation, mutate_state=mutate_state,
                    mutate_args=mutate_args,
                )

        self._assert_connected_workflow_replay(
            "derived-b3", template=b3_cli_args,
            state_bytes=self.state_snapshots[b3["generation_id"]],
            generation_id=b3["generation_id"],
            generator_revision=b3["generation_inputs"]["generator_revision"],
            derivation=b3_derivation,
        )
        self._assert_connected_b3_ordinary_identity_mismatch_refusal(
            "derived-b3-ordinary-identity-mismatch", template=b3_cli_args,
            state_bytes=self.state_snapshots[b3["generation_id"]], b0=b0, b3=b3,
            generator_revision=b3["generation_inputs"]["generator_revision"],
            derivation=b3_derivation,
        )
        self.assertEqual(
            {generation_id: self.state_snapshots[generation_id]
             for generation_id in preserved_generation_ids},
            preserved_state_snapshots,
        )
        for generation_id in (b0["generation_id"], b3["generation_id"]):
            self.assertEqual(
                bundle_fingerprint(self.output_by_generation[generation_id]),
                preserved_bundle_fingerprints[generation_id],
            )
        self._assert_old_git_tree_rejects_reclassified_checkpoint(
            state_bytes=self.state_snapshots[b3["generation_id"]],
            checkpoint=b3, generator_revision=b3["generation_inputs"]["generator_revision"],
        )

        # A pure same-observation recomposition can have no newly eligible
        # detail requests. It must still compose accumulated parent evidence,
        # while leaving the current-index retry cursor exactly untouched.
        # C still points at B0, while B3 carries later same-A contributions.
        pure_plan = self._prepare_authenticated_plan(
            b3, journal1, c1, label="pure-no-request-recomposition",
        )
        self.assertTrue(pure_plan["eligible"], pure_plan)
        pure_envelope = read_json(pathlib.Path(pure_plan["derivation_path"]))
        self.assertEqual(pure_envelope["resume_parent_processor"]["generation_id"], b3["generation_id"])
        self.assertEqual(pure_envelope["canonical_parent_processor"]["generation_id"], b0["generation_id"])
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        before_pure_index = PROCESSOR.load_json(index_path)
        before_pure_index["detail_queue_cursor"] = 248
        index_path.write_text(json.dumps(before_pure_index, sort_keys=True), encoding="utf-8")
        before_pure_calls = len(self.detail_calls)
        b4 = self._run_claim_and_worker(
            5, derivation=pure_envelope,
            composition_baseline=pathlib.Path(pure_plan["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b3["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal1, journal_ref_sha=c1["readback"]["journal_ref_sha"],
        )
        after_pure_index = PROCESSOR.load_json(index_path)
        self.assertEqual(len(self.detail_calls), before_pure_calls)
        self.assertEqual(b4["attempts_consumed"], 0)
        self.assertEqual(b4["attempts_by_id"], {})
        self.assertEqual(after_pure_index["detail_queue_cursor"], 248)
        self.assertEqual(after_pure_index["detail_retry_state"], before_pure_index["detail_retry_state"])
        self.assertEqual(b4["observation_count"], b3["observation_count"])
        self.assertEqual(b4["observed_at"], b3["observed_at"])
        self._validate_c_derivation(b4, journal1, c1)

        # An old protected parent outside the recent index window is retained,
        # while enough unrelated generations are evicted to fit the cap.
        protected_ids = PROCESSOR.protected_lineage_generations(generation_dir)
        current_rows = {
            row["generation_id"]: row for row in after_pure_index["generations"]
            if isinstance(row, Mapping) and isinstance(row.get("generation_id"), str)
        }
        protected_rows = [current_rows[item] for item in protected_ids if item in current_rows]
        self.assertEqual({row["generation_id"] for row in protected_rows}, protected_ids)
        unrelated = []
        for number in range(70):
            unrelated_id = hashlib.sha256(f"unrelated-{number}".encode()).hexdigest()
            unrelated_checkpoint = copy.deepcopy(orphan)
            unrelated_checkpoint["generation_id"] = unrelated_id
            PROCESSOR.seal_checkpoint(unrelated_checkpoint)
            (generation_dir / f"{unrelated_id}.json").write_text(
                json.dumps(unrelated_checkpoint, sort_keys=True), encoding="utf-8",
            )
            unrelated.append({
                "generation_id": unrelated_id,
                "status": "no-change", "checkpoint": f"{unrelated_id}.json",
                "updated_at": self.now_text,
                "candidate_sha256": unrelated_checkpoint["generation_inputs"]["candidate_sha256"],
            })
        expanded = dict(after_pure_index)
        expanded["generations"] = protected_rows + unrelated
        index_path.write_text(json.dumps(expanded, sort_keys=True), encoding="utf-8")
        PROCESSOR.append_generation_index(
            index_path, generation_dir / f"{b4['generation_id']}.json", b4,
        )
        retained_index = PROCESSOR.load_json(index_path)
        retained_ids = {row["generation_id"] for row in retained_index["generations"]}
        self.assertEqual(len(retained_ids), PROCESSOR.DEFAULT_MAX_GENERATIONS)
        self.assertTrue(protected_ids.issubset(retained_ids))
        self.assertIn(unrelated[-1]["generation_id"], retained_ids)
        self.assertNotIn(unrelated[0]["generation_id"], retained_ids)

        # A new independent A still gets its own active slot after the later
        # B3 descendant has shadowed B1, the distinct resume parent of B2.
        # This catches implementations that subtract historical resume
        # exceptions only after unioning every derivation's ancestors.
        self.now += dt.timedelta(minutes=1)
        self.now_text = self.now.isoformat().replace("+00:00", "Z")
        self.observation_run = "99000000005"
        self.observation_artifact = "99000000006"
        self.observation_head = "c" * 40
        self._write_synthetic_observation(["9001", "9002", "9003", "9004"])
        self.admission_path, self.archive_path = self._write_admission()
        independent = self._run_claim_and_worker(
            6, max_attempts=1, max_queue=1, retries_per_detail=2,
        )
        self.assertIsNone(independent["generation_inputs"].get("same_observation_derivation"))
        self.assertGreater(independent["outcome"]["detail_retry_count"], 0)
        with mock.patch.object(PROCESSOR, "DEFAULT_MAX_ACTIVE_GENERATIONS", 1):
            retained = PROCESSOR.plan_generation_retention(
                PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json"),
                self.helper.state_dir / "sources/data_go_kr/generations",
                independent,
            )
        self.assertIn(b1["generation_id"], retained)
        self.assertIn(independent["generation_id"], retained)

    def test_single_current_b_can_fill_both_roles_and_continue_without_revision_change(self) -> None:
        b0 = self._run_claim_and_worker(1)
        self.assertGreater(b0["outcome"]["detail_unattempted_count"], 0)
        journal, c = self._synthetic_c_journal(b0, 1)
        plan = self._prepare_authenticated_plan(
            b0, journal, c, label="same-checkpoint-both-parent-roles",
        )
        self.assertTrue(plan["eligible"], plan)
        envelope = read_json(pathlib.Path(plan["derivation_path"]))
        self.assertEqual(
            envelope["resume_parent_processor"]["generation_id"],
            envelope["canonical_parent_processor"]["generation_id"],
        )
        b1 = self._run_claim_and_worker(
            2, derivation=envelope,
            composition_baseline=pathlib.Path(plan["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
        )
        self.assertNotEqual(b1["generation_id"], b0["generation_id"])
        self.assertEqual(
            b1["generation_inputs"]["generator_revision"],
            b0["generation_inputs"]["generator_revision"],
        )
        self.assertEqual(b1["observation_count"], b0["observation_count"])
        self.assertEqual(b1["observed_at"], b0["observed_at"])
        self._validate_c_derivation(b1, journal, c)
        journal_before = DERIVATION.canonical_json(journal)
        # The normal C candidate selector screens the derivative through the
        # exact archived B artifact, compatibility path and strict C lineage
        # validator. Replaying selection stays deterministic and performs no
        # journal/owned-PR writes.
        for _attempt in range(2):
            selected, blocked, already_canonical, pr_reads = self._select_actual_derived_candidate(
                b1, journal, c,
            )
            self.assertIsNotNone(selected, {"blocked": blocked, "already_canonical": already_canonical})
            self.assertEqual(selected["generation_id"], b1["generation_id"])
            self.assertEqual(blocked, [])
            self.assertEqual(already_canonical, [])
            self.assertEqual(pr_reads, [journal["records"][0]["pr"]["number"]])
        self.assertEqual(DERIVATION.canonical_json(journal), journal_before)

        # Health must read the real sealed derivative checkpoint without
        # turning the same-A continuation into a second source observation or
        # claiming publication/read-back for its already-canonical payload.
        receipt = self._health_receipt_for_derived_candidate(b1, journal, c)
        source = receipt["sources"][0]
        self.assertEqual(receipt["summary"]["live_fresh_observation_count"], 1)
        self.assertEqual(source["observation"]["producer_run_id"], self.observation_run)
        self.assertEqual(source["observation"]["observed_at"], self.now_text)
        self.assertIsNone(source["canonical"]["already_canonical_candidate"])
        self.assertEqual(source["canonical"]["last_good"], self.expected_health_last_good)
        self.assertIsNone(source["canonical"]["publication"])

    def test_interrupted_derived_worker_keeps_precharged_reservation_and_a_clock(self) -> None:
        b0 = self._run_claim_and_worker(1)
        journal, c = self._synthetic_c_journal(b0, 1)
        plan = self._prepare_authenticated_plan(b0, journal, c, label="interrupted-derived-worker")
        self.assertTrue(plan["eligible"], plan)
        envelope = read_json(pathlib.Path(plan["derivation_path"]))

        args = self._args(2, max_attempts=3, max_queue=1, retries_per_detail=2)
        envelope_path = self.helper.root / "interrupted-derivation.json"
        envelope_path.write_bytes(DERIVATION.canonical_json(envelope) + b"\n")
        baseline_path = self.helper.root / "interrupted-composition-baseline.json"
        baseline_path.write_bytes(pathlib.Path(plan["composition_baseline_path"]).read_bytes())
        journal_path = self.helper.root / "interrupted-journal.json"
        journal_path.write_text(json.dumps(journal, sort_keys=True), encoding="utf-8")
        args.same_observation_derivation = envelope_path
        args.composition_baseline = baseline_path
        args.current_main_root = self.helper.root
        args.derivation_journal = journal_path
        args.derivation_journal_ref_sha = c["readback"]["journal_ref_sha"]
        args.resume_parent_bundle_dir = self.output_by_generation[b0["generation_id"]]
        args.canonical_parent_bundle_dir = self.output_by_generation[b0["generation_id"]]
        args.resume_enrichment_evidence = args.resume_parent_bundle_dir / "upstream-catalogue-enrichment-evidence.json"
        args.canonical_update_pr_helper = ROOT / "scripts/canonical_update_pr.py"
        args.canonical_update_journal_schema = ROOT / "schemas/datapan.canonical-update-promotion-journal.v1.schema.json"
        processor_run = str(args.processor_run_id)
        fixed_clock = lambda: self.now

        class WorkerInterrupted(BaseException):
            pass

        fetched: list[str] = []

        def interrupt_after_page_slot(url: str, _timeout: float) -> Any:
            fetched.append(url)
            raise WorkerInterrupted("test interruption after durable charge")

        with (
            mock.patch.object(PROCESSOR, "generator_revision", wraps=PROCESSOR.generator_revision),
            mock.patch.object(PROCESSOR, "extractor_revision", wraps=PROCESSOR.extractor_revision),
            self._derivation_git(
                snapshot=journal, journal_ref_sha=c["readback"]["journal_ref_sha"], derivation=envelope,
            ),
        ):
            args.claim_only = True
            claim_code, claim = PROCESSOR.process(
                args, fetcher=self._fetch, sleeper=lambda _delay: None, clock=fixed_clock,
            )
            self.assertEqual(claim_code, 0, json.dumps(claim, sort_keys=True))
            self.assertEqual(claim["status"], "enriching")
            self.assertEqual(claim["observation_count"], 1)
            self.assertEqual(claim["observed_at"], b0["observed_at"])
            self.assertEqual(claim["request_reservation"]["reserved_attempts"], 3)
            self.assertEqual(claim["request_reservation"]["attempts_made"], 0)
            self.assertEqual(claim["attempts_consumed"], 3)
            self.assertEqual(sum(claim["attempts_by_id"].values()), 3)

            args.claim_only = False
            args.require_durable_reservation = True
            with self.assertRaises(WorkerInterrupted):
                PROCESSOR.process(
                    args, fetcher=interrupt_after_page_slot, sleeper=lambda _delay: None, clock=fixed_clock,
                )

        self.assertEqual(len(fetched), 1)
        generation_path = self.helper.state_dir / "sources/data_go_kr/generations" / f"{claim['generation_id']}.json"
        interrupted = PROCESSOR.verify_checkpoint(
            PROCESSOR.load_json(generation_path),
            read_json(ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"),
        )
        self.assertEqual(interrupted["status"], "enriching")
        self.assertEqual(interrupted["observation_count"], 1)
        self.assertEqual(interrupted["observed_at"], b0["observed_at"])
        self.assertEqual(interrupted["request_reservation"]["owner_run_id"], processor_run)
        self.assertEqual(interrupted["request_reservation"]["reserved_attempts"], 3)
        self.assertEqual(interrupted["request_reservation"]["attempts_made"], 1)
        self.assertEqual(interrupted["attempts_consumed"], 3)
        self.assertEqual(sum(interrupted["attempts_by_id"].values()), 3)
        self.assertIsNone(interrupted["output_artifact"]["artifact_id"])
        self.assertIsNone(interrupted["output_artifact"]["bundle_manifest_sha256"])
        current_index = PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")
        self.assertEqual(current_index["detail_queue_cursor"], claim["detail_queue_cursor"])
        reserved_row = claim["request_reservation"]["records"][0]
        self.assertEqual(
            current_index["detail_retry_state"][reserved_row["id"]]["attempts"],
            reserved_row["attempts_reserved"],
        )
        self.assertEqual(
            current_index["detail_retry_state"][reserved_row["id"]]["source_sha256"],
            reserved_row["source_sha256"],
        )

    def test_derivation_parent_cache_rejects_stale_source_or_guide_binding(self) -> None:
        parent = self._run_claim_and_worker(1)
        evidence_path = self.output_by_generation[parent["generation_id"]] / "upstream-catalogue-enrichment-evidence.json"
        candidate_rows = copy.deepcopy(PROCESSOR.load_registry(self.helper.candidate_path))
        candidate_by_id = PROCESSOR.unique_rows(candidate_rows, "test candidate")
        first_identity = next(iter(candidate_by_id))
        raw = candidate_by_id[first_identity]["source"]["raw"]
        raw["guide_url"] = "https://www.data.go.kr/guide/changed-after-parent.pdf"
        registered_hosts = PROCESSOR.DETAIL_HELPERS.registered_hosts(
            PROCESSOR.load_json(self.helper.provider_index_path),
        )
        validation_args = {
            "path": evidence_path,
            "checkpoint": parent,
            "state_dir": self.helper.state_dir,
            "source_id": "data_go_kr",
            "checkpoint_schema": read_json(ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"),
            "provider_index_sha256": parent["generation_inputs"]["adapter_revision"],
            "candidate_by_id": candidate_by_id,
            "registered_hosts": registered_hosts,
            "now": self.now,
            "allow_parent_extractor_revision": True,
            "expected_owner_generation_id": parent["generation_id"],
        }
        # Normal refreshes retain the established cache-invalidation behavior;
        # same-A parent union must fail closed instead of silently omitting a
        # previously merged operation with a stale guide contract.
        self.assertEqual(PROCESSOR.validated_resume_records(**validation_args), {})
        with self.assertRaisesRegex(ValueError, "resume_enrichment_source_or_guide_identity_mismatch"):
            PROCESSOR.validated_resume_records(
                **validation_args, reject_stale_source_or_guide_contract=True,
            )

    def test_main_movement_after_intake_fails_before_claim_or_request(self) -> None:
        b0 = self._run_claim_and_worker(1)
        journal, c = self._synthetic_c_journal(b0, 1)
        plan = self._prepare_authenticated_plan(b0, journal, c, label="main-movement-after-intake")
        self.assertTrue(plan["eligible"], plan)
        envelope = read_json(pathlib.Path(plan["derivation_path"]))

        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        index_before = index_path.read_bytes()
        generation_dir = self.helper.state_dir / "sources/data_go_kr/generations"
        generation_files_before = {path.name for path in generation_dir.glob("*.json")}
        requests_before = len(self.detail_calls)
        # The current main moved after intake authenticated the exact plan.
        # The local plan remains sealed, but claim must stop before mutation.
        self._run_claim_and_worker(
            2, derivation=envelope,
            composition_baseline=pathlib.Path(plan["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
            current_main_sha="f" * 40, expected_claim_error="derivation_current_main_head_mismatch",
        )
        self.assertEqual(index_path.read_bytes(), index_before)
        self.assertEqual({path.name for path in generation_dir.glob("*.json")}, generation_files_before)
        self.assertEqual(len(self.detail_calls), requests_before)

    def test_conflicting_same_a_parent_operation_contribution_quarantines_before_io(self) -> None:
        b0 = self._run_claim_and_worker(1)
        journal, c = self._synthetic_c_journal(b0, 1)
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        index = PROCESSOR.load_json(index_path)
        index["detail_queue_cursor"] = 0
        index_path.write_text(json.dumps(index, sort_keys=True), encoding="utf-8")

        # A processor/extractor revision refreshes one API's operation route
        # under the same immutable A. Both outputs are valid parent archives,
        # but they disagree about one source/guide-bound contribution.
        self.operation_endpoint_overrides["1"] = "https://openapi.airport.co.kr/alternate/1"
        b1 = self._run_claim_and_worker(
            2,
            resume=self.output_by_generation[b0["generation_id"]] / "upstream-catalogue-enrichment-evidence.json",
            generator_revision="b" * 64,
            extractor_revision_value="e" * 64,
        )
        b0_evidence = read_json(self.output_by_generation[b0["generation_id"]] / "upstream-catalogue-enrichment-evidence.json")
        b1_evidence = read_json(self.output_by_generation[b1["generation_id"]] / "upstream-catalogue-enrichment-evidence.json")
        b0_record = next(row for row in b0_evidence["records"] if row["api_key"]["id"] == "1")
        b1_record = next(row for row in b1_evidence["records"] if row["api_key"]["id"] == "1")
        self.assertEqual(b0_record["source_sha256"], b1_record["source_sha256"])
        self.assertEqual(b0_record["guide_sha256"], b1_record["guide_sha256"])
        self.assertNotEqual(b0_record["operations_sha256"], b1_record["operations_sha256"])

        plan = self._prepare_authenticated_plan(b1, journal, c, label="conflicting-parent-operation")
        self.assertTrue(plan["eligible"], plan)
        envelope = read_json(pathlib.Path(plan["derivation_path"]))
        requests_before = len(self.detail_calls)
        # Contribution conflicts are discovered in the actual claim path
        # before a reservation is created. Expose the stable internal reason
        # in this isolated test, while production continues to persist only
        # the bounded exception class.
        with mock.patch.object(PROCESSOR, "safe_error_class", side_effect=lambda error: str(error)):
            b2 = self._run_claim_and_worker(
                3, derivation=envelope,
                composition_baseline=pathlib.Path(plan["composition_baseline_path"]),
                resume_parent_bundle=self.output_by_generation[b1["generation_id"]],
                canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
                journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
                expected_claim_code=3, expected_claim_status="quarantined",
            )
        self.assertEqual(len(self.detail_calls), requests_before)
        self.assertEqual(b2["observation_count"], b1["observation_count"])
        self.assertEqual(b2["observed_at"], b1["observed_at"])
        self.assertEqual(b2["outcome"]["reason"], "derivation_parent_enrichment_contribution_conflict")
        self.assertEqual(b2["attempts_consumed"], 0)

    def test_same_observation_candidate_cannot_delete_a_merged_operation_without_evidence(self) -> None:
        b0 = self._run_claim_and_worker(1)
        baseline_path = self.output_by_generation[b0["generation_id"]] / "composed-candidate.registry.json"
        baseline_bytes = baseline_path.read_bytes()
        baseline_rows = json.loads(baseline_bytes)
        baseline_row = next(row for row in baseline_rows if row["id"] == "1")
        self.assertTrue(baseline_row["operations"])

        # A same-A source snapshot that simply omits an operation is not
        # authoritative deletion evidence. Run the real composer with that
        # candidate and the exact prior canonical bytes; the old operation
        # must remain in the result while the omission stays visible.
        candidate_rows = copy.deepcopy(baseline_rows)
        candidate_row = next(row for row in candidate_rows if row["id"] == "1")
        candidate_row["operations"] = []
        candidate_bytes = COMPOSER.canonical_json_bytes(candidate_rows)
        provider_index_bytes = (ROOT / "data/provider-index.json").read_bytes()
        result = COMPOSER.compose_registries(
            baseline_rows,
            candidate_rows,
            PROCESSOR.load_json(ROOT / "data/provider-index.json"),
            baseline_sha256=hashlib.sha256(baseline_bytes).hexdigest(),
            candidate_sha256=hashlib.sha256(candidate_bytes).hexdigest(),
            provider_index_sha256=hashlib.sha256(provider_index_bytes).hexdigest(),
        )

        composed_row = next(row for row in result["composed_registry"] if row["id"] == "1")
        decision = next(row for row in result["semantic_diff"]["api_decisions"] if row["api_key"]["id"] == "1")
        self.assertEqual(composed_row["operations"], baseline_row["operations"])
        self.assertEqual(decision["disposition"], "unchanged")
        self.assertIn("retained_enrichment_not_refreshed", decision["tags"])
        self.assertEqual(len(self.detail_calls), 1)

    def test_c_accepts_source_only_main_advance_with_same_authenticated_canonical_bytes(self) -> None:
        b0 = self._run_claim_and_worker(1)
        journal, c = self._synthetic_c_journal(b0, 1)
        # Intake itself sees a source-only main advance after C's original
        # merge. Its new manifest still names exactly the same canonical
        # registry bytes and pointer.
        prepared_main_sha = "d" * 40
        prepared_manifest_value = json.loads(self.current_manifests[c["baseline"]["main_sha"]])
        prepared_manifest_value["test_only_source_commit"] = "source-only-before-intake"
        prepared_manifest = DERIVATION.canonical_json(prepared_manifest_value)
        self.current_manifests[prepared_main_sha] = prepared_manifest
        plan = self._prepare_authenticated_plan(
            b0, journal, c, label="source-only-main-advance",
            current_main_sha=prepared_main_sha, current_manifest_bytes=prepared_manifest,
        )
        self.assertTrue(plan["eligible"], plan)
        envelope = read_json(pathlib.Path(plan["derivation_path"]))
        b1 = self._run_claim_and_worker(
            2, derivation=envelope,
            composition_baseline=pathlib.Path(plan["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
        )

        # Model a second source-only main commit after B claim: its manifest
        # digest changes again while canonical bytes remain identical.
        source_only_sha = "c" * 40
        previous_manifest = json.loads(prepared_manifest)
        previous_manifest["test_only_source_commit"] = "source-only-after-claim"
        source_only_manifest = DERIVATION.canonical_json(previous_manifest)
        self.current_manifests[source_only_sha] = source_only_manifest
        checkout = self.helper.root / "authenticated-source-only-main"
        checkout.mkdir()
        (checkout / "manifest.json").write_bytes(source_only_manifest)
        current_canonical = checkout / ".datapan/current-canonical" / c["baseline"]["registry_path"]
        current_canonical.parent.mkdir(parents=True)
        current_canonical.write_bytes(c["payload"])
        pointer = (
            "version https://git-lfs.github.com/spec/v1\n"
            f"oid sha256:{c['baseline']['registry_sha256']}\n"
            f"size {c['baseline']['registry_bytes']}\n"
        )

        def source_only_command(argv, root, **_kwargs):
            del root
            command = tuple(str(part) for part in argv)
            if command == ("git", "rev-parse", "HEAD"):
                stdout = source_only_sha
            elif command == ("git", "ls-remote", "--heads", "origin", "refs/heads/main"):
                stdout = f"{source_only_sha}\trefs/heads/main\n"
            elif command == ("git", "show", f"{source_only_sha}:manifest.json"):
                stdout = source_only_manifest.decode("utf-8")
            elif command == ("git", "show", f"{source_only_sha}:{c['baseline']['registry_path']}"):
                stdout = pointer
            else:
                raise AssertionError(f"unexpected source-only identity command: {command!r}")
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

        with mock.patch.object(PROMOTION, "command", side_effect=source_only_command):
            current_identity = PROMOTION.authenticated_current_canonical_registry(checkout, source_only_sha)
        self.assertEqual(current_identity["main_sha"], source_only_sha)
        self.assertNotEqual(
            current_identity["manifest_sha256"],
            b1["generation_inputs"]["same_observation_derivation"]["composition_baseline"]["manifest_sha256"],
        )
        self.assertEqual(current_identity["registry_sha256"], c["baseline"]["registry_sha256"])
        self.assertEqual(current_identity["registry_bytes"], c["baseline"]["registry_bytes"])
        b1_envelope = b1["generation_inputs"]["same_observation_derivation"]
        self.assertEqual(
            b1_envelope["composition_baseline"]["registry_sha256"], current_identity["registry_sha256"],
        )
        self.assertEqual(
            b1_envelope["composition_baseline"]["registry_bytes"], current_identity["registry_bytes"],
        )
        self.assertEqual(
            b1_envelope["composition_baseline"]["registry_path"], current_identity["registry_path"],
        )
        bundle = PROMOTION.validate_processor_bundle(
            b1, self.output_by_generation[b1["generation_id"]],
            read_json(ROOT / "schemas/datapan.catalogue-composition-receipt.v1.schema.json"),
            PROMOTION.load_canonical_update_pr(ROOT), root=ROOT,
        )
        original = b1_envelope["original_observation"]
        baseline = b1_envelope["composition_baseline"]
        self.assertEqual(b1["source_id"], original["source_id"])
        self.assertEqual(b1["source_scope"], original["source_scope"])
        self.assertEqual(b1["generation_inputs"]["baseline_sha256"], original["original_baseline_sha256"])
        self.assertEqual(b1["generation_inputs"]["candidate_sha256"], original["candidate_sha256"])
        self.assertEqual(b1["generation_inputs"]["policy_sha256"], original["source_policy_sha256"])
        self.assertEqual(b1["generation_inputs"]["adapter_revision"], original["provider_index_sha256"])
        self.assertEqual(bundle["original_baseline_sha256"], original["original_baseline_sha256"])
        self.assertEqual(bundle["baseline_sha256"], baseline["registry_sha256"])
        self.assertEqual(
            (baseline["registry_path"], baseline["registry_bytes"], baseline["registry_sha256"]),
            (current_identity["registry_path"], current_identity["registry_bytes"], current_identity["registry_sha256"]),
        )
        self._validate_c_derivation(
            b1, journal, c, current_head_sha=source_only_sha,
            canonical_identity=current_identity,
        )

        # A current source manifest and materialization may both be internally
        # consistent yet still describe different canonical bytes. C must not
        # treat that as a harmless source-only advance.
        changed_sha = "e" * 40
        changed_payload = c["payload"] + b"\n"
        changed_manifest_value = copy.deepcopy(previous_manifest)
        changed_manifest_value["artifacts"][0].update({
            "bytes": len(changed_payload), "sha256": hashlib.sha256(changed_payload).hexdigest(),
        })
        changed_manifest = DERIVATION.canonical_json(changed_manifest_value)
        self.current_manifests[changed_sha] = changed_manifest
        changed_checkout = self.helper.root / "authenticated-changed-canonical-main"
        changed_checkout.mkdir()
        (changed_checkout / "manifest.json").write_bytes(changed_manifest)
        changed_current = changed_checkout / ".datapan/current-canonical" / c["baseline"]["registry_path"]
        changed_current.parent.mkdir(parents=True)
        changed_current.write_bytes(changed_payload)
        changed_pointer = (
            "version https://git-lfs.github.com/spec/v1\n"
            f"oid sha256:{hashlib.sha256(changed_payload).hexdigest()}\n"
            f"size {len(changed_payload)}\n"
        )

        def changed_command(argv, root, **_kwargs):
            del root
            command = tuple(str(part) for part in argv)
            if command == ("git", "rev-parse", "HEAD"):
                stdout = changed_sha
            elif command == ("git", "ls-remote", "--heads", "origin", "refs/heads/main"):
                stdout = f"{changed_sha}\trefs/heads/main\n"
            elif command == ("git", "show", f"{changed_sha}:manifest.json"):
                stdout = changed_manifest.decode("utf-8")
            elif command == ("git", "show", f"{changed_sha}:{c['baseline']['registry_path']}"):
                stdout = changed_pointer
            else:
                raise AssertionError(f"unexpected changed identity command: {command!r}")
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

        with mock.patch.object(PROMOTION, "command", side_effect=changed_command):
            changed_identity = PROMOTION.authenticated_current_canonical_registry(changed_checkout, changed_sha)
        with self.assertRaisesRegex(PROMOTION.PromotionError, "same-observation lineage failed strict C validation"):
            self._validate_c_derivation(
                b1, journal, c, current_head_sha=changed_sha,
                canonical_identity=changed_identity,
            )

    def test_native_248_attempt_distribution_bounds_derived_claim_and_worker(self) -> None:
        native_checkpoint = read_json(FIXTURES / "native-b-9938.json")
        native_attempts = native_checkpoint["attempts_by_id"]
        self.assertEqual(len(native_attempts), 248)
        self.assertEqual(sum(native_attempts.values()), 264)
        self.assertEqual({count: list(native_attempts.values()).count(count) for count in set(native_attempts.values())}, {1: 240, 3: 8})

        # Reuse the native 248 identity/count distribution with clearly
        # synthetic catalogue bytes. No provider data is represented here.
        identities = sorted(native_attempts)
        self._write_synthetic_observation(identities)
        self.admission_path, self.archive_path = self._write_admission()
        b0 = self._run_claim_and_worker(1, max_attempts=24, max_queue=48)
        self.assertEqual(b0["request_reservation"]["attempts_made"], 8)
        journal, c = self._synthetic_c_journal(b0, 1)
        plan = self._prepare_authenticated_plan(
            b0, journal, c, label="native-248-derived-accounting",
        )
        self.assertTrue(plan["eligible"], plan)
        envelope = read_json(pathlib.Path(plan["derivation_path"]))

        # Inject the retained native retry-accounting distribution into the
        # current source index. This is the authoritative current index for
        # the derived claim; the parent checkpoint's older counters cannot
        # reset or refill it.
        candidate_rows = PROCESSOR.load_registry(self.helper.candidate_path)
        candidate_by_id = {PROCESSOR.record_id(row): row for row in candidate_rows}
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        index = PROCESSOR.load_json(index_path)
        index["detail_queue_cursor"] = 248
        index["detail_retry_state"] = {
            identity: {
                "source_sha256": PROCESSOR.source_fingerprint(candidate_by_id[identity]),
                "guide_sha256": PROCESSOR.guide_fingerprint(candidate_by_id[identity]),
                "attempts": count, "last_attempt_at": self.now_text,
            }
            for identity, count in native_attempts.items()
        }
        index_path.write_text(json.dumps(index, sort_keys=True), encoding="utf-8")

        successful_parent_ids = {
            row["api_key"]["id"] for row in json.loads(
                (self.output_by_generation[b0["generation_id"]] / "upstream-catalogue-enrichment-evidence.json").read_text()
            )["records"]
        }
        queued_ids = sorted(set(identities) - successful_parent_ids)
        rotated = queued_ids[248 % len(queued_ids):] + queued_ids[:248 % len(queued_ids)]
        expected_reservations: dict[str, int] = {}
        inspected = []
        budget_left = 24
        eligible_inspected = 0
        for identity in rotated:
            inspected.append(identity)
            allocation = min(3 - native_attempts[identity], budget_left)
            if allocation > 0:
                eligible_inspected += 1
                expected_reservations[identity] = allocation
                budget_left -= allocation
            if budget_left == 0 or eligible_inspected >= 48:
                break
        self.assertEqual(sum(expected_reservations.values()), 24)

        request_calls: list[str] = []
        per_identity_calls: dict[str, int] = {}

        def fail_once_then_succeed(url: str, timeout: float) -> Any:
            identity = url.split("/data/", 1)[1].split("/", 1)[0]
            request_calls.append(identity)
            per_identity_calls[identity] = per_identity_calls.get(identity, 0) + 1
            if per_identity_calls[identity] == 1:
                raise TimeoutError("test-only first physical request failure")
            return self._fetch(url, timeout)

        before_detail_calls = len(self.detail_calls)
        b1 = self._run_claim_and_worker(
            2, derivation=envelope,
            composition_baseline=pathlib.Path(plan["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
            max_attempts=24, max_queue=48, retries_per_detail=2,
            fetcher=fail_once_then_succeed,
        )
        actual_reservations = {
            row["id"]: row["attempts_reserved"]
            for row in b1["request_reservation"]["records"]
        }
        self.assertEqual(actual_reservations, expected_reservations)
        self.assertEqual(b1["attempts_consumed"], 24)
        self.assertEqual(b1["request_reservation"]["attempts_made"], 24)
        self.assertEqual(len(request_calls), 24)
        self.assertEqual(set(request_calls), set(expected_reservations))
        self.assertTrue(all(per_identity_calls[item] == 2 for item in expected_reservations))
        exhausted = {identity for identity, count in native_attempts.items() if count == 3}
        self.assertTrue(exhausted.isdisjoint(actual_reservations))
        self.assertTrue(all(b1["attempts_by_id"].get(identity, 0) <= 3 for identity in identities))
        self.assertEqual(
            b1["detail_queue_cursor"],
            (248 + len(inspected)) % len(queued_ids),
        )
        self.assertEqual(len(self.detail_calls) - before_detail_calls, 12)
        self._validate_c_derivation(b1, journal, c)

    def test_production_slice_scans_past_exhausted_48_prefix_without_starving_eligible_row(self) -> None:
        identities = [str(value) for value in range(1, 80)]
        self._write_synthetic_observation(identities)
        self.admission_path, self.archive_path = self._write_admission()
        b0 = self._run_claim_and_worker(1, max_attempts=1, max_queue=1, retries_per_detail=2)
        journal, c = self._synthetic_c_journal(b0, 9)
        plan = self._prepare_authenticated_plan(b0, journal, c, label="exhausted-prefix-48")
        self.assertTrue(plan["eligible"], plan)
        envelope = read_json(pathlib.Path(plan["derivation_path"]))

        candidate_by_id = {
            PROCESSOR.record_id(row): row for row in PROCESSOR.load_registry(self.helper.candidate_path)
        }
        parent_ids = {
            row["api_key"]["id"] for row in json.loads(
                (self.output_by_generation[b0["generation_id"]] / "upstream-catalogue-enrichment-evidence.json").read_text()
            )["records"]
        }
        queue_ids = sorted(set(identities) - parent_ids)
        self.assertGreaterEqual(len(queue_ids), 49)
        exhausted_prefix = queue_ids[:48]
        expected_identity = queue_ids[48]
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        index = PROCESSOR.load_json(index_path)
        index["detail_queue_cursor"] = 0
        index["detail_retry_state"] = {
            identity: {
                "source_sha256": PROCESSOR.source_fingerprint(candidate_by_id[identity]),
                "guide_sha256": PROCESSOR.guide_fingerprint(candidate_by_id[identity]),
                "attempts": 3,
                "last_attempt_at": self.now_text,
            }
            for identity in exhausted_prefix
        }
        index_path.write_text(json.dumps(index, sort_keys=True), encoding="utf-8")

        calls: list[str] = []
        reservation_at_call: list[dict[str, Any]] = []

        def count_selected(url: str, timeout: float) -> Any:
            calls.append(url.split("/data/", 1)[1].split("/", 1)[0])
            active = PROCESSOR.load_json(
                self.helper.state_dir / "sources/data_go_kr/generations" / f"{plan['generation_id']}.json",
            )
            reservation_at_call.append(copy.deepcopy(active["request_reservation"]))
            raise TimeoutError("bounded fixture timeout")

        b1 = self._run_claim_and_worker(
            2, derivation=envelope,
            expected_generation_id=plan["generation_id"],
            composition_baseline=pathlib.Path(plan["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
            max_attempts=3, max_queue=48, retries_per_detail=2,
            fetcher=count_selected,
            expected_worker_code=2, expected_worker_status="retry",
        )
        self.assertEqual(b1["request_reservation"]["attempt_budget"], 3)
        self.assertEqual(reservation_at_call[0]["reserved_attempts"], 3)
        self.assertEqual(reservation_at_call[0]["attempts_made"], 1)
        self.assertEqual(b1["request_reservation"]["reserved_attempts"], 3)
        self.assertEqual(b1["request_reservation"]["attempts_made"], 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual([row["id"] for row in b1["request_reservation"]["records"]], [expected_identity])
        self.assertEqual(set(calls), {expected_identity})
        self.assertEqual(b1["detail_queue_cursor"], 49 % len(queue_ids))
        self.assertTrue(all(b1["attempts_by_id"][identity] == 3 for identity in exhausted_prefix))
        self.assertEqual(b1["attempts_by_id"][expected_identity], 3)

    def test_active_derived_generation_rehydrates_exact_plan_and_resumes_fenced_claim(self) -> None:
        identities = [str(value) for value in range(1, 33)]
        self._write_synthetic_observation(identities)
        self.admission_path, self.archive_path = self._write_admission()
        b0 = self._run_claim_and_worker(1)
        journal, c = self._synthetic_c_journal(b0, 10)
        initial_plan = self._prepare_authenticated_plan(b0, journal, c, label="active-derived-initial")
        self.assertTrue(initial_plan["eligible"], initial_plan)
        original_envelope = read_json(pathlib.Path(initial_plan["derivation_path"]))

        interrupted_claim = self._run_claim_and_worker(
            2, derivation=original_envelope,
            expected_generation_id=initial_plan["generation_id"],
            composition_baseline=pathlib.Path(initial_plan["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
            max_attempts=3, max_queue=1, retries_per_detail=2,
            claim_only_return=True,
        )
        self.assertEqual(interrupted_claim["status"], "enriching")
        self.assertEqual(interrupted_claim["generation_id"], initial_plan["generation_id"])
        self.assertEqual(interrupted_claim["request_reservation"]["reserved_attempts"], 3)
        self.assertEqual(interrupted_claim["request_reservation"]["attempts_made"], 0)
        self.assertEqual(interrupted_claim["observation_count"], 1)
        self.assertEqual(interrupted_claim["observed_at"], b0["observed_at"])

        checkpoint_path = self.helper.state_dir / "sources/data_go_kr/generations" / f"{interrupted_claim['generation_id']}.json"
        active_on_disk = PROCESSOR.verify_checkpoint(
            PROCESSOR.load_json(checkpoint_path),
            read_json(ROOT / "schemas/datapan.upstream-catalogue-checkpoint.v1.schema.json"),
        )
        # Model elapsed lease time without touching durable retry accounting.
        active_on_disk["lease"]["expires_at"] = PROCESSOR.timestamp(
            self.now - dt.timedelta(seconds=1),
        )
        PROCESSOR.atomic_write_json(checkpoint_path, PROCESSOR.seal_checkpoint(active_on_disk))
        before_retry_state = copy.deepcopy(
            PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")["detail_retry_state"],
        )

        resumed_plan = self._prepare_authenticated_plan(
            active_on_disk, journal, c, label="active-derived-resume",
        )
        self.assertTrue(resumed_plan["eligible"], resumed_plan)
        self.assertTrue(resumed_plan["active_generation_resume"])
        self.assertEqual(resumed_plan["generation_id"], interrupted_claim["generation_id"])
        resumed_envelope = read_json(pathlib.Path(resumed_plan["derivation_path"]))
        self.assertEqual(DERIVATION.canonical_json(resumed_envelope), DERIVATION.canonical_json(original_envelope))
        self.assertEqual(pathlib.Path(resumed_plan["composition_baseline_path"]).read_bytes(), pathlib.Path(initial_plan["composition_baseline_path"]).read_bytes())

        calls: list[str] = []

        def record_resumed_call(url: str, timeout: float) -> Any:
            calls.append(url.split("/data/", 1)[1].split("/", 1)[0])
            return self._fetch(url, timeout)

        resumed = self._run_claim_and_worker(
            3, derivation=resumed_envelope,
            expected_generation_id=interrupted_claim["generation_id"],
            composition_baseline=pathlib.Path(resumed_plan["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
            max_attempts=3, max_queue=48, retries_per_detail=2,
            fetcher=record_resumed_call,
        )
        self.assertEqual(resumed["generation_id"], interrupted_claim["generation_id"])
        self.assertGreater(resumed["fencing_token"], interrupted_claim["fencing_token"])
        self.assertEqual(resumed["observation_count"], 1)
        self.assertEqual(resumed["observed_at"], b0["observed_at"])
        self.assertEqual(resumed["attempts_consumed"], 4)
        self.assertEqual(resumed["attempts_by_id"], PROCESSOR.load_json(checkpoint_path)["attempts_by_id"])
        self.assertTrue(all(
            resumed["attempts_by_id"].get(identity, 0) == count
            for identity, count in interrupted_claim["attempts_by_id"].items()
        ))
        self.assertTrue(all(
            PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")["detail_retry_state"].get(identity, {}).get("attempts") == row["attempts"]
            for identity, row in before_retry_state.items()
            if identity in PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")["detail_retry_state"]
        ))
        self.assertEqual(
            resumed["generation_inputs"]["same_observation_derivation"],
            original_envelope,
        )
        self.assertEqual(len(calls), 1)

    def test_active_derived_prerequisite_loss_fails_before_legacy_claim_or_state_change(self) -> None:
        b0 = self._run_claim_and_worker(1)
        journal, c = self._synthetic_c_journal(b0, 20)
        initial = self._prepare_authenticated_plan(b0, journal, c, label="active-prerequisite-seed")
        self.assertTrue(initial["eligible"], initial)
        envelope = read_json(pathlib.Path(initial["derivation_path"]))
        b1 = self._run_claim_and_worker(
            2, derivation=envelope, expected_generation_id=initial["generation_id"],
            composition_baseline=pathlib.Path(initial["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
        )
        self.assertIsNotNone(b1["generation_inputs"].get("same_observation_derivation"))
        self.assertEqual(b1["status"], "ready")
        self.assertGreater(b1["outcome"]["detail_retry_count"], 0)

        state_index = self.helper.state_dir / "sources/data_go_kr/index.json"
        checkpoint_path = self.helper.state_dir / "sources/data_go_kr/generations" / f"{b1['generation_id']}.json"
        before_index = state_index.read_bytes()
        before_checkpoint = checkpoint_path.read_bytes()
        calls_before = (len(self.claim_runs), len(self.detail_calls))

        unrelated_identity = dict(c["baseline"])
        unrelated_identity.update({
            "manifest_sha256": "f" * 64,
            "registry_sha256": "e" * 64,
            "registry_bytes": c["baseline"]["registry_bytes"] + 1,
        })
        unrelated_journal = copy.deepcopy(journal)
        unrelated_journal["records"][0]["status"] = "pending-review"

        blocked_cases = (
            ("journal-unavailable", journal, {"journal_unavailable": True}, "canonical_journal_unavailable"),
            ("canonical-row-missing", unrelated_journal, {}, "no_same_observation_merged_canonical_lineage"),
            ("unrelated-current-canonical", journal, {"current_identity_override": unrelated_identity}, "authenticated current-canonical bytes changed after manifest verification"),
        )
        for label, current_journal, options, reason in blocked_cases:
            expected_reason = (
                reason if label == "unrelated-current-canonical"
                else f"active_derivation_prerequisite_unavailable:{reason}"
            )
            with self.subTest(case=label), self.assertRaisesRegex(
                ValueError, expected_reason,
            ):
                self._prepare_authenticated_plan(
                    b1, current_journal, c, label=f"active-prerequisite-{label}", **options,
                )
            self.assertEqual(state_index.read_bytes(), before_index)
            self.assertEqual(checkpoint_path.read_bytes(), before_checkpoint)
            self.assertEqual((len(self.claim_runs), len(self.detail_calls)), calls_before)
            output_dir = self.helper.root / f"prepared-output-active-prerequisite-{label}"
            self.assertFalse(output_dir.exists())

    def test_ninth_same_observation_continuation_keeps_shadowed_parents_out_of_active_slots(self) -> None:
        # One fresh A and unchanged processor/extractor code produce eight
        # derived generations. Each parent remains ready with retry work, but
        # the authenticated derivation lineage makes those old outputs
        # shadowed by the next same-A candidate in the canonical selector.
        self._write_synthetic_observation([str(value) for value in range(1, 16)])
        self.admission_path, self.archive_path = self._write_admission()
        current = self._run_claim_and_worker(1, max_attempts=1, max_queue=1, retries_per_detail=2)
        generator_revision = current["generation_inputs"]["generator_revision"]
        extractor_revision = current["generation_inputs"]["extractor_revision"]
        journal, c = self._synthetic_c_journal(current, 100)
        canonical = current
        generated = [current]

        for continuation in range(1, 9):
            plan = self._prepare_authenticated_plan(
                current, journal, c, label=f"ninth-continuation-{continuation}-prepare",
            )
            self.assertTrue(plan["eligible"], plan)
            derivation = read_json(pathlib.Path(plan["derivation_path"]))
            next_checkpoint = self._run_claim_and_worker(
                continuation + 1,
                derivation=derivation,
                expected_generation_id=plan["generation_id"],
                composition_baseline=pathlib.Path(plan["composition_baseline_path"]),
                resume_parent_bundle=self.output_by_generation[current["generation_id"]],
                canonical_parent_bundle=self.output_by_generation[canonical["generation_id"]],
                journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
                max_attempts=1, max_queue=1, retries_per_detail=2,
            )
            self.assertEqual(next_checkpoint["generation_id"], plan["generation_id"])
            self.assertEqual(next_checkpoint["status"], "ready")
            self.assertGreater(next_checkpoint["outcome"]["detail_retry_count"], 0)
            self.assertEqual(next_checkpoint["generation_inputs"]["generator_revision"], generator_revision)
            self.assertEqual(next_checkpoint["generation_inputs"]["extractor_revision"], extractor_revision)
            self.assertEqual(next_checkpoint["observation_count"], 1)
            self.assertEqual(next_checkpoint["observed_at"], self.now_text)
            generated.append(next_checkpoint)

            # Add a normal authenticated subsequent C row while retaining the
            # prior history. The current readback index/ref is the only row
            # that can authorize the next composition baseline.
            next_journal, next_c = self._synthetic_c_journal(next_checkpoint, 100 + continuation)
            journal["records"].extend(copy.deepcopy(next_journal["records"]))
            journal["updated_at"] = self.now_text
            next_c["readback"] = DERIVATION.canonical_parent_readback_reference(
                journal,
                journal_ref_sha=next_c["readback"]["journal_ref_sha"],
                record_index=len(journal["records"]) - 1,
            )
            current = next_checkpoint
            canonical = next_checkpoint
            c = next_c

        self.assertEqual(len(generated), 9)
        self.assertEqual(len(self.claim_runs), 9)
        self.assertEqual(len(self.detail_calls), 9)
        self.assertEqual({checkpoint["observation_count"] for checkpoint in generated}, {1})
        self.assertEqual({checkpoint["observed_at"] for checkpoint in generated}, {self.now_text})
        protected = PROCESSOR.protected_lineage_generations(
            self.helper.state_dir / "sources/data_go_kr/generations",
        )
        self.assertTrue({checkpoint["generation_id"] for checkpoint in generated[:-1]}.issubset(protected))

        # An independent new A has no derivation envelope, but the authenticated
        # old lineage still makes its eight shadowed ancestors non-selectable.
        # Keep the current old-A retry candidate active alongside the new-A
        # claim, and retain every historical parent file for audit/replay.
        prior_generation_ids = {checkpoint["generation_id"] for checkpoint in generated}
        self.now += dt.timedelta(minutes=1)
        self.now_text = self.now.isoformat().replace("+00:00", "Z")
        self.observation_run = "99000000003"
        self.observation_artifact = "99000000004"
        self.observation_head = "b" * 40
        self._write_synthetic_observation(["9001", "9002", "9003", "9004"])
        self.admission_path, self.archive_path = self._write_admission()
        independent = self._run_claim_and_worker(
            10, max_attempts=1, max_queue=1, retries_per_detail=2,
        )
        self.assertIsNone(independent["generation_inputs"].get("same_observation_derivation"))
        self.assertEqual(independent["status"], "ready")
        self.assertGreater(independent["outcome"]["detail_retry_count"], 0)
        self.assertEqual(independent["last_observation"]["producer_run_id"], self.observation_run)
        index = PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")
        generation_dir = self.helper.state_dir / "sources/data_go_kr/generations"
        self.assertTrue(prior_generation_ids.issubset({row["generation_id"] for row in index["generations"]}))
        self.assertTrue(all((generation_dir / f"{generation_id}.json").is_file() for generation_id in prior_generation_ids))
        with mock.patch.object(PROCESSOR, "DEFAULT_MAX_ACTIVE_GENERATIONS", 2):
            retained = PROCESSOR.plan_generation_retention(index, generation_dir, independent)
        self.assertTrue(prior_generation_ids.issubset(retained))
        self.assertIn(independent["generation_id"], retained)

    def test_distinct_selectable_resume_parent_keeps_its_active_work_slot(self) -> None:
        b0 = self._run_claim_and_worker(1)
        journal, c = self._synthetic_c_journal(b0, 110)
        initial = self._prepare_authenticated_plan(b0, journal, c, label="distinct-resume-seed")
        self.assertTrue(initial["eligible"], initial)
        b1 = self._run_claim_and_worker(
            2, derivation=read_json(pathlib.Path(initial["derivation_path"])),
            expected_generation_id=initial["generation_id"],
            composition_baseline=pathlib.Path(initial["composition_baseline_path"]),
            resume_parent_bundle=self.output_by_generation[b0["generation_id"]],
            canonical_parent_bundle=self.output_by_generation[b0["generation_id"]],
            journal=journal, journal_ref_sha=c["readback"]["journal_ref_sha"],
        )
        self.assertEqual(b1["status"], "ready")
        self.assertGreater(b1["outcome"]["detail_retry_count"], 0)

        # The current canonical producer B0 can be shadowed, but the distinct
        # selected B1 resume parent is still a selectable ready candidate.
        # Construct its exact two-role proof from the real sealed checkpoints
        # and parent bundles, then exercise the real retention planner with a
        # one-slot cap: B1 plus the prospective continuation must be rejected.
        original = self._admitted_original(b1)
        resume_parent = self._parent_ref(b1)
        canonical_parent = self._parent_ref(b0)
        resume_ancestors = DERIVATION.validate_processor_parent_graph(
            [b1["generation_id"]],
            load_checkpoint=lambda generation: self.checkpoints[generation],
            admission_for=lambda _checkpoint: HANDOFF.validate_ledger(
                PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")["collector_handoff"],
            )["admitted_observations"][0],
            original_observation=original,
        ) - {b1["generation_id"]}
        canonical_ancestors = DERIVATION.validate_processor_parent_graph(
            [b0["generation_id"]],
            load_checkpoint=lambda generation: self.checkpoints[generation],
            admission_for=lambda _checkpoint: HANDOFF.validate_ledger(
                PROCESSOR.load_json(self.helper.state_dir / "sources/data_go_kr/index.json")["collector_handoff"],
            )["admitted_observations"][0],
            original_observation=original,
        ) - {b0["generation_id"]}
        envelope = DERIVATION.build_derivation_envelope(
            original_observation=original,
            resume_parent_processor=resume_parent,
            canonical_parent_processor=canonical_parent,
            canonical_parent_readback=c["readback"],
            composition_baseline=c["baseline"],
            derivation_processor_revision_sha256=PROCESSOR.derivation_processor_revision(),
            resume_parent_ancestors=sorted(resume_ancestors),
            canonical_parent_ancestors=sorted(canonical_ancestors),
        )
        prospective_id, prospective_inputs = PROCESSOR.generation_identity(
            original["source_id"], original["source_scope"], original["original_baseline_sha256"],
            original["candidate_sha256"], None, original["source_policy_sha256"],
            original["provider_index_sha256"], same_observation_derivation=envelope,
        )
        prospective = copy.deepcopy(b1)
        prospective.update({
            "generation_id": prospective_id,
            "generation_inputs": prospective_inputs,
            "status": "queued",
            "lease": None,
            "request_reservation": None,
        })
        PROCESSOR.seal_checkpoint(prospective)
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        index = PROCESSOR.load_json(index_path)
        generation_dir = self.helper.state_dir / "sources/data_go_kr/generations"
        with mock.patch.object(PROCESSOR, "DEFAULT_MAX_ACTIVE_GENERATIONS", 1):
            with self.assertRaisesRegex(ValueError, "active_generation_queue_full"):
                PROCESSOR.plan_generation_retention(index, generation_dir, prospective)

        # If both roles are the already merged B0, B1 itself is the only
        # selectable active slot and fits the same cap. This pins the
        # distinction to exact parent roles rather than retained-lineage size.
        with mock.patch.object(PROCESSOR, "DEFAULT_MAX_ACTIVE_GENERATIONS", 1):
            retained = PROCESSOR.plan_generation_retention(index, generation_dir, b1)
        self.assertIn(b0["generation_id"], retained)
        self.assertIn(b1["generation_id"], retained)

    def test_expired_parent_artifact_blocks_authenticated_plan_without_claim_mutation(self) -> None:
        original_now = self.now
        original_now_text = self.now_text
        self.output_expiry = (self.now + dt.timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
        b0 = self._run_claim_and_worker(1)
        b1 = self._run_claim_and_worker(
            2, resume=self.output_by_generation[b0["generation_id"]] / "upstream-catalogue-enrichment-evidence.json",
            generator_revision="b" * 64,
        )
        journal, c = self._synthetic_c_journal(b0, 1)
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        before_index = index_path.read_bytes()

        # The API/readback evidence itself is still recent and authentic. Only
        # the exact B parent archive locator has crossed its original expiry.
        self.now = original_now + dt.timedelta(minutes=2)
        self.now_text = self.now.isoformat().replace("+00:00", "Z")
        with self.assertRaisesRegex(ValueError, "derivation_parent_artifact_expired"):
            self._prepare_authenticated_plan(b1, journal, c, label="expired-parent")
        self.assertEqual(index_path.read_bytes(), before_index)
        self.assertEqual(len(self.claim_runs), 2)
        self.assertEqual(len(self.detail_calls), 2)

    def test_preparation_rejects_durable_row_or_wrong_api_identity_before_claim(self) -> None:
        target = self._run_claim_and_worker(1)
        journal, c = self._synthetic_c_journal(target, 1)
        index_path = self.helper.state_dir / "sources/data_go_kr/index.json"
        admitted_rows = HANDOFF.validate_ledger(
            PROCESSOR.load_json(index_path)["collector_handoff"],
        )["admitted_observations"]
        durable_row = next(row for row in admitted_rows if row["producer_run_id"] == self.observation_run)
        calls_before = (len(self.claim_runs), len(self.detail_calls))

        with self.assertRaisesRegex(ValueError, "collector_handoff_admission_metadata_shape_invalid"):
            self._prepare_authenticated_plan(
                target, journal, c, label="reject-durable-row-as-envelope",
                admission_value_override=durable_row,
            )
        self.assertEqual((len(self.claim_runs), len(self.detail_calls)), calls_before)

        with self.assertRaisesRegex(ValueError, "collector_handoff_admission_identity_mismatch"):
            self._prepare_authenticated_plan(
                target, journal, c, label="reject-api-artifact-id-mismatch",
                authenticated_overrides={"producer_artifact_id": "99000000999"},
            )
        self.assertEqual((len(self.claim_runs), len(self.detail_calls)), calls_before)

        with self.assertRaisesRegex(ValueError, "derivation_collector_admission_authenticated_metadata_missing"):
            self._prepare_authenticated_plan(
                target, journal, c, label="reject-missing-selected-attempt",
                omitted_authenticated_fields={"--producer-run-attempt"},
            )
        self.assertEqual((len(self.claim_runs), len(self.detail_calls)), calls_before)

        with self.assertRaisesRegex(ValueError, "derivation_source_checkout_does_not_match_producer_head"):
            self._prepare_authenticated_plan(
                target, journal, c, label="reject-source-checkout-mismatch",
                source_checkout_head="b" * 40,
            )
        self.assertEqual((len(self.claim_runs), len(self.detail_calls)), calls_before)

        index = PROCESSOR.load_json(index_path)
        selected_row = next(
            row for row in index["collector_handoff"]["admitted_observations"]
            if row["producer_run_id"] == self.observation_run
        )
        selected_row["candidate_sha256"] = "f" * 64
        index_path.write_text(json.dumps(index, sort_keys=True), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "derivation_current_admission_durable_row_mismatch"):
            self._prepare_authenticated_plan(
                target, journal, c, label="reject-selected-durable-row-substitution",
            )
        self.assertEqual((len(self.claim_runs), len(self.detail_calls)), calls_before)


if __name__ == "__main__":
    unittest.main()
